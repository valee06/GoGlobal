import json
import os
from datetime import datetime, timezone as utc_timezone
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from ai.models import AIBudget, AIRequest
from ai.yandex import ENDPOINT
from exchange.models import (
    ChecklistItem,
    ExchangeParticipation,
    ExchangeRoute,
    Instruction,
    InstructionStatus,
    PersonalTask,
    Stage,
    University,
)


@patch.dict(os.environ, {
    "AI_ENABLED": "1",
    "YANDEX_API_KEY": "local-test-key",
    "YANDEX_MODEL_URI": "gpt://test-folder/yandexgpt",
    "AI_TIMEOUT_SECONDS": "15",
    "AI_MAX_OUTPUT_TOKENS": "300",
})
class AIIntegrationTests(TransactionTestCase):
    def setUp(self):
        AIBudget.objects.create(max_requests=5)
        users = get_user_model()
        student = users.objects.create_user(
            email="ai-student@example.invalid", full_name="Учебный студент",
            role=users.Role.STUDENT, is_approved=True, email_verified=True,
        )
        self.curator = users.objects.create_user(
            email="ai-curator@example.invalid", role=users.Role.CURATOR,
        )
        self.route = ExchangeRoute.objects.create(
            name="Учебный маршрут",
            from_university=University.objects.create(
                name="Вуз 1", city="Город 1", country="Страна 1", timezone="Europe/Paris",
            ),
            to_university=University.objects.create(name="Вуз 2", city="Город 2", country="Страна 2"),
        )
        self.participation = ExchangeParticipation.objects.create(
            student=student, curator=self.curator, route=self.route,
        )
        self.ask_url = reverse("ai:ask", args=[self.participation.pk])
        self.help_url = reverse("exchange:help_page", args=[self.participation.pk])
        self.client.force_login(student)

    def publish_instruction(self):
        return Instruction.objects.create(
            route=self.route, created_by=self.curator,
            title="Учебная инструкция", body="Обращайтесь в учебное бюро.",
            source="https://example.invalid/instruction",
            verified_at=timezone.now(), status=InstructionStatus.PUBLISHED,
        )

    def ask(self, question="К кому обратиться?"):
        return self.client.post(self.ask_url, {"question": question})

    def create_task(self, title, *, due_at=None, stage=Stage.PREPARATION, order=1):
        item = ChecklistItem.objects.create(
            route=self.route, stage=stage, title=title, display_order=order,
        )
        return PersonalTask.objects.create(
            participation=self.participation, item=item,
            assigned_by=self.curator, due_at=due_at,
        )

    @patch("ai.yandex.build_opener")
    def test_published_instruction_reaches_provider_and_is_cited(self, opener):
        instruction = self.publish_instruction()
        mock_response = opener.return_value.open.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps({"result": {
            "alternatives": [{
                "status": "ALTERNATIVE_STATUS_FINAL",
                "message": {"role": "assistant", "text": f"ANSWER\nВ учебное бюро. [{instruction.pk}]"},
            }],
            "usage": {"inputTextTokens": "20", "completionTokens": "5", "totalTokens": "25"},
        }}).encode()

        response = self.ask()

        self.assertContains(response, "В учебное бюро.")
        self.assertContains(response, instruction.source)
        self.assertEqual(response.context["answer_sources"][0]["id"], instruction.pk)
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, ENDPOINT)
        self.assertEqual(request.get_header("Authorization"), "Api-Key local-test-key")
        payload = json.loads(request.data)
        self.assertEqual(payload["modelUri"], "gpt://test-folder/yandexgpt")
        user_message = json.loads(payload["messages"][-1]["text"])
        self.assertIn(instruction.body, user_message["materials"])
        self.assertEqual(AIRequest.objects.get().reason_code, "ok")

    @patch("ai.yandex.build_opener")
    def test_platform_guide_is_available_without_route_instructions(self, opener):
        mock_response = opener.return_value.open.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps({"result": {
            "alternatives": [{
                "status": "ALTERNATIVE_STATUS_FINAL",
                "message": {"role": "assistant", "text": "ANSWER\nУчитываются подтверждённые задачи. [0]"},
            }],
            "usage": {"inputTextTokens": "20", "completionTokens": "5", "totalTokens": "25"},
        }}).encode()

        response = self.ask("Я сдал задачу, почему процент тот же?")

        self.assertContains(response, "Учитываются подтверждённые задачи.")
        self.assertNotContains(response, "[0]")
        self.assertEqual(response.context["answer_sources"], [])
        self.assertNotContains(response, "Источники, указанные в ответе")
        self.assertNotContains(response, "Справка GoGlobal")
        self.assertFalse(response.context["has_route_materials"])
        request = opener.return_value.open.call_args.args[0]
        payload = json.loads(request.data)
        materials = json.loads(payload["messages"][-1]["text"])["materials"]
        self.assertIn("Прогресс этапа считает подтверждённые задачи", materials)
        self.assertNotIn("список закреплённых студентов", materials)

    @patch("ai.yandex.build_opener")
    def test_question_not_covered_by_sources_shows_manual_help(self, opener):
        self.publish_instruction()
        mock_response = opener.return_value.open.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps({"result": {
            "alternatives": [{
                "status": "ALTERNATIVE_STATUS_FINAL",
                "message": {"role": "assistant", "text": "NO_SUPPORTED_ANSWER"},
            }],
            "usage": {"inputTextTokens": "20", "completionTokens": "5", "totalTokens": "25"},
        }}).encode()

        response = self.ask("В каком кабинете проходит медосмотр?")

        self.assertContains(response, "нет подтверждённого ответа")
        self.assertContains(response, self.help_url)
        self.assertNotContains(response, 'id="answer-heading"')
        self.assertEqual(AIRequest.objects.get().reason_code, "no_supported_answer")

    @patch("ai.yandex.build_opener")
    def test_timeout_shows_help(self, opener):
        self.publish_instruction()
        opener.return_value.open.side_effect = TimeoutError

        response = self.ask()

        self.assertContains(response, 'id="ai-unavailable-heading"')
        self.assertContains(response, self.help_url)
        self.assertEqual(AIRequest.objects.get().reason_code, "timeout")

    @patch("ai.yandex.build_opener")
    def test_deadline_comes_from_task_with_link_and_without_ai_charge(self, opener):
        self.publish_instruction()
        task = self.create_task(
            "D10 Item 2", due_at=datetime(2026, 12, 2, 16, 26, tzinfo=utc_timezone.utc),
        )
        self.create_task("D10 Item 20", order=2)

        response = self.ask("До какого числа нужно выполнить задачу «D10 Item 2»?")

        self.assertContains(response, "02.12.2026 17:26")
        self.assertContains(response, "Europe/Paris")
        self.assertContains(response, reverse("exchange:task_detail", args=[task.pk]))
        self.assertNotContains(response, "D10 Item 20")
        opener.assert_not_called()
        self.assertFalse(AIRequest.objects.exists())

    @patch("ai.yandex.build_opener")
    def test_deadline_question_for_task_outside_current_stage_stays_local(self, opener):
        self.publish_instruction()
        task = self.create_task("D10 Item 2", stage=Stage.STAY)

        response = self.ask("Какой срок по задаче D10 Item 2?")

        self.assertContains(response, "Не удалось найти задачу")
        self.assertNotContains(response, reverse("exchange:task_detail", args=[task.pk]))
        opener.assert_not_called()

    @patch("ai.yandex.build_opener")
    def test_english_deadline_question_for_task_with_no_due_date(self, opener):
        self.create_task("D10 Item 2")

        response = self.client.post(
            self.ask_url + "?lang=en", {"question": "What is the deadline for task D10 Item 2?"},
        )

        self.assertContains(response, "Task deadline")
        self.assertContains(response, "Not set")
        opener.assert_not_called()
