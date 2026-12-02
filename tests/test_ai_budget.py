from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from unittest.mock import Mock, patch

from django.db import DatabaseError, close_old_connections, connection, transaction
from django.test import TransactionTestCase

from ai.budget import generate_with_budget
from ai.models import AIBudget, AIRequest
from ai.yandex import Config, Result, Usage


class AIBudgetTests(TransactionTestCase):
    def setUp(self):
        self.budget = AIBudget.objects.create(max_requests=2)
        self.adapter = Mock()
        self.adapter.config = Config(enabled=True)
        self.adapter.generate.return_value = Result("ok", "Ответ", Usage(20, 5, 25))

    def generate(self):
        return generate_with_budget(
            adapter=self.adapter, question="Учебный вопрос", context="Учебный текст"
        )

    def test_usage_is_recorded_without_content(self):
        self.assertEqual(self.generate().reason, "ok")
        request = AIRequest.objects.get()
        self.assertEqual(request.total_tokens, 25)
        self.assertEqual(request.reason_code, "ok")
        self.assertEqual(request.state, "finished")
        self.assertNotIn("Учебный", str(request.__dict__))
        self.assertNotIn("Ответ", str(request.__dict__))

    def test_reservation_committed_before_provider_call(self):
        def send(**kwargs):
            self.assertFalse(connection.in_atomic_block)
            self.assertEqual(AIRequest.objects.get().state, "reserved")
            self.budget.refresh_from_db()
            self.assertEqual(self.budget.reserved_requests, 1)
            return Result("ok", "Ответ", Usage(20, 5, 25))
        self.adapter.generate.side_effect = send
        self.assertEqual(self.generate().reason, "ok")

    def test_limit_blocks_third_call(self):
        self.generate()
        self.generate()
        self.assertEqual(self.generate().reason, "request_limit_reached")
        self.assertEqual(self.adapter.generate.call_count, 2)
        self.assertEqual(AIRequest.objects.count(), 2)

    def test_missing_budget_defaults_to_zero(self):
        self.budget.delete()
        self.assertEqual(self.generate().reason, "request_limit_reached")
        self.adapter.generate.assert_not_called()

    def test_disabled_does_not_reserve_or_send(self):
        self.adapter.config = Config()
        self.assertEqual(self.generate().reason, "disabled")
        self.assertEqual(AIRequest.objects.count(), 0)
        self.adapter.generate.assert_not_called()

    def test_timeout_keeps_reservation_without_token_guess(self):
        self.adapter.generate.return_value = Result("timeout")
        self.generate()
        self.budget.refresh_from_db()
        self.assertEqual(self.budget.reserved_requests, 1)
        self.assertIsNone(AIRequest.objects.get().total_tokens)

    def test_exception_is_safe_and_does_not_refund(self):
        self.adapter.generate.side_effect = RuntimeError("private@example.invalid secret")
        self.assertEqual(self.generate().reason, "adapter_exception")
        self.assertNotIn("private", str(AIRequest.objects.get().__dict__))
        self.budget.refresh_from_db()
        self.assertEqual(self.budget.reserved_requests, 1)

    def test_invalid_reason_not_saved(self):
        self.adapter.generate.return_value = Result("private@example.invalid")
        self.assertEqual(self.generate().reason, "invalid_adapter_result")
        self.assertEqual(AIRequest.objects.get().reason_code, "invalid_adapter_result")

    def test_caller_transaction_is_rejected(self):
        with transaction.atomic():
            self.assertEqual(self.generate().reason, "transaction_not_allowed")
        self.adapter.generate.assert_not_called()

    @patch("ai.budget.AIBudget.objects.get_or_create", side_effect=DatabaseError("secret"))
    def test_database_failure_prevents_provider_call(self, ignored):
        self.assertEqual(self.generate().reason, "budget_unavailable")
        self.adapter.generate.assert_not_called()

    def test_recording_failure_keeps_slot(self):
        def send(**kwargs):
            patcher = patch("ai.budget.AIRequest.save", side_effect=DatabaseError("secret"))
            patcher.start()
            self.addCleanup(patcher.stop)
            return Result("ok", "Ответ", Usage(20, 5, 25))
        self.adapter.generate.side_effect = send
        self.assertEqual(self.generate().reason, "usage_recording_failed")
        self.budget.refresh_from_db()
        self.assertEqual(self.budget.reserved_requests, 1)
        self.assertEqual(AIRequest.objects.get().state, "reserved")

    @skipUnless(connection.vendor == "postgresql", "Concurrency requires PostgreSQL")
    def test_concurrent_calls_share_last_slot(self):
        self.budget.max_requests = 1
        self.budget.save(update_fields=["max_requests"])
        barrier = Barrier(4)

        def call():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return self.generate().reason
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(call) for _ in range(4)]
            results = [future.result(timeout=20) for future in futures]
        self.assertEqual(results.count("ok"), 1)
        self.assertEqual(results.count("request_limit_reached"), 3)
        self.adapter.generate.assert_called_once()
        self.budget.refresh_from_db()
        self.assertEqual(self.budget.reserved_requests, 1)

    def test_blank_context_does_not_reserve_or_call_provider(self):
        for context in ("", " \n\t"):
            with self.subTest(context=context):
                result = generate_with_budget(
                    adapter=self.adapter,
                    question="Как подготовиться к обмену?",
                    context=context,
                )
                self.assertEqual(result.reason, "no_context")

        self.adapter.generate.assert_not_called()
        self.assertFalse(AIRequest.objects.exists())
        self.assertEqual(
            AIBudget.objects.get(pk="prototype").reserved_requests,
            0,
        )
    def test_route_answer_uses_selected_context_and_reserves_one_request(self):
        from exchange.services import generate_route_answer

        route = object()
        question = "Какие документы нужны для обмена?"
        context = "Источник 1: для обмена нужен паспорт."

        with patch(
            "exchange.services.ai_knowledge_context", return_value=context
        ) as select_context:
            result = generate_route_answer(
                route=route,
                question=question,
                adapter=self.adapter,
            )

        select_context.assert_called_once_with(route)
        self.adapter.generate.assert_called_once_with(
            question=question,
            context=context,
        )
        self.assertEqual(result.reason, "ok")
        self.assertEqual(AIRequest.objects.count(), 1)
        self.assertEqual(
            AIBudget.objects.get(pk="prototype").reserved_requests,
            1,
        )

    def test_route_without_published_instructions_preserves_budget(self):
        from django.core.management import call_command

        from exchange.models import ExchangeRoute
        from exchange.services import generate_route_answer

        call_command(
            "loaddata", "testdata/acceptance/reminders_100.json", verbosity=0
        )
        route = ExchangeRoute.objects.get(name="D10 Synthetic Route")

        result = generate_route_answer(
            route=route,
            question="Какие документы нужны для обмена?",
            adapter=self.adapter,
        )

        self.assertEqual(result.reason, "no_context")
        self.adapter.generate.assert_not_called()
        self.assertFalse(AIRequest.objects.exists())
        self.budget.refresh_from_db()
        self.assertEqual(self.budget.reserved_requests, 0)

    def test_route_answer_uses_published_instruction_and_excludes_draft(self):
        from django.core.management import call_command
        from django.utils import timezone

        from accounts.models import User
        from exchange.models import ExchangeRoute, Instruction, InstructionStatus
        from exchange.services import generate_route_answer

        call_command(
            "loaddata", "testdata/acceptance/reminders_100.json", verbosity=0
        )
        route = ExchangeRoute.objects.get(name="D10 Synthetic Route")
        curator = User.objects.get(email="d10-curator@example.invalid")
        verified_at = timezone.now()

        published_body = "Для регистрации в тестовом вузе нужен паспорт."
        source = "https://exchange.example.invalid/registration"
        draft_body = "Черновой текст, который нельзя передавать адаптеру."

        Instruction.objects.create(
            route=route,
            title="Регистрация в тестовом вузе",
            body=published_body,
            source=source,
            verified_at=verified_at,
            status=InstructionStatus.PUBLISHED,
            created_by=curator,
        )
        Instruction.objects.create(
            route=route,
            title="Черновик регистрации",
            body=draft_body,
            source=source,
            verified_at=verified_at,
            status=InstructionStatus.DRAFT,
            created_by=curator,
        )

        question = "Что нужно для регистрации в принимающем вузе?"
        result = generate_route_answer(
            route=route,
            question=question,
            adapter=self.adapter,
        )

        self.assertEqual(result.reason, "ok")
        self.adapter.generate.assert_called_once()
        arguments = self.adapter.generate.call_args.kwargs
        self.assertEqual(arguments["question"], question)
        self.assertIn(published_body, arguments["context"])
        self.assertIn(source, arguments["context"])
        self.assertNotIn(draft_body, arguments["context"])

        request = AIRequest.objects.get()
        self.assertEqual(request.reason_code, "ok")
        self.assertEqual(request.total_tokens, 25)
        self.budget.refresh_from_db()
        self.assertEqual(self.budget.reserved_requests, 1)