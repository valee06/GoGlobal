"""Reserve a persistent attempt before calling the external AI provider."""

from django.db import DatabaseError, connection, transaction
from django.db.models import F
from django.utils import timezone

from .models import AIBudget, AIRequest
from .yandex import Result, Usage


SAFE_REASONS = {
    "ok", "disabled", "not_configured", "invalid_question", "no_context",
    "context_too_large", "no_supported_answer", "authentication_failed", "access_denied",
    "quota_or_rate_limit", "provider_unavailable", "request_rejected",
    "timeout", "network_error", "invalid_response", "content_filtered",
    "answer_truncated", "answer_incomplete",
}


def _safe_result(result):
    if not isinstance(result, Result) or result.reason not in SAFE_REASONS:
        return Result("invalid_adapter_result")
    usage = result.usage
    if usage is not None:
        if (
            not isinstance(usage, Usage)
            or any(type(value) is not int or not 0 <= value < 10**12 for value in (
                usage.input_tokens, usage.output_tokens, usage.total_tokens
            ))
            or usage.total_tokens < usage.input_tokens + usage.output_tokens
        ):
            return Result("invalid_adapter_result")
    return result


def generate_with_budget(*, adapter, question, context):
    if not adapter.config.enabled:
        return Result("disabled")
    if isinstance(context, str) and not context.strip():
        return Result("no_context")
    # A caller's rollback must never undo a reservation after a paid request.
    if connection.in_atomic_block or not connection.get_autocommit():
        return Result("transaction_not_allowed")

    try:
        with transaction.atomic(durable=True):
            budget, _ = AIBudget.objects.get_or_create(name="prototype")
            reserved = AIBudget.objects.filter(
                name=budget.name,
                max_requests__gt=F("reserved_requests"),
            ).update(reserved_requests=F("reserved_requests") + 1)
            if not reserved:
                return Result("request_limit_reached")
            attempt = AIRequest.objects.create()
    except DatabaseError:
        return Result("budget_unavailable")

    # The reservation is already committed. No DB transaction spans HTTP.
    try:
        result = _safe_result(adapter.generate(question=question, context=context))
    except Exception:
        result = Result("adapter_exception")

    attempt.state = "finished"
    attempt.reason_code = result.reason
    attempt.finished_at = timezone.now()
    if result.usage is not None:
        attempt.input_tokens = result.usage.input_tokens
        attempt.output_tokens = result.usage.output_tokens
        attempt.total_tokens = result.usage.total_tokens
    try:
        attempt.save(update_fields=[
            "state", "reason_code", "finished_at",
            "input_tokens", "output_tokens", "total_tokens",
        ])
    except DatabaseError:
        return Result("usage_recording_failed")
    return result
