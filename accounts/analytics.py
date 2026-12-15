"""Optional, consent-gated UX analytics. Never sends anything from the server."""
import logging
import re
from django.conf import settings

logger = logging.getLogger(__name__)
COUNTER_ID = 115014563
COOKIE = "gg_analytics"
CONSENT = "accepted-v1"
SESSION_KEY = "_gg_analytics_goals"
GOALS = frozenset({"task_assign_success", "task_submit_success", "task_review_confirmed", "task_review_revision"})
AI_GOALS = frozenset({
    "ai_opened", "ai_question_sent", "ai_answer_shown", "ai_no_answer",
    "ai_error_shown", "ai_limit_reached", "ai_deadline_result",
})
AI_VALUES = {
    "language": {"ru", "en"},
    "result": {"answer", "no_answer", "error", "limit", "found", "choose", "not_found"},
    "reason": {
        "ok", "no_context", "no_supported_answer", "disabled", "not_configured",
        "configuration_error", "authentication_failed", "access_denied",
        "request_limit_reached", "quota_or_rate_limit", "timeout", "network_error",
        "provider_unavailable", "answer_without_sources", "unknown_sources", "other",
    },
    "wait_bucket": {"under_5s", "5_to_15s", "over_15s"},
}
ROLES = frozenset({"student", "curator", "buddy"})


def enabled(request):
    hosts = getattr(settings, "METRIKA_ALLOWED_HOSTS", ("goglobal-edu.ru",))
    return bool(getattr(settings, "METRIKA_ENABLED", True)) and request.get_host().split(":", 1)[0].lower() in hosts


def queue_goal(request, goal):
    """Called only after a domain operation returned successfully; best effort."""
    if goal not in GOALS:
        return
    try:
        if not enabled(request) or request.COOKIES.get(COOKIE) != CONSENT:
            return
        user = request.user
        if not user.is_authenticated or user.role not in ROLES:
            return
        pending = list(request.session.get(SESSION_KEY, []))[-9:]
        pending.append({"goal": goal, "role": user.role})
        request.session[SESSION_KEY] = pending
    except Exception:
        # Analytics must never interrupt a task operation; no request data logged.
        logger.warning("UX analytics event could not be queued")


def ai_goal(request, goal, **params):
    """Response-local events: never carry AI outcomes into another page/session."""
    if goal not in AI_GOALS:
        return
    try:
        if (not enabled(request) or request.COOKIES.get(COOKIE) != CONSENT
                or not request.user.is_authenticated
                or request.user.role not in {"student", "buddy"}):
            return
        safe = {key: value for key, value in params.items()
                if key in AI_VALUES and isinstance(value, str) and value in AI_VALUES[key]}
        safe["language"] = "en" if getattr(request, "ui_language", "ru") == "en" else "ru"
        events = getattr(request, "_ai_analytics_events", [])
        events.append({"goal": goal, "role": request.user.role, "params": safe})
        request._ai_analytics_events = events
    except Exception:
        logger.warning("UX analytics event could not be queued")


def ai_outcome(request, *, reason=None, task_count=None, elapsed=0):
    """Classify the final UI outcome, after citation validation."""
    wait = "under_5s" if elapsed < 5 else "5_to_15s" if elapsed <= 15 else "over_15s"
    if task_count is not None:
        outcome = "not_found" if task_count == 0 else "found" if task_count == 1 else "choose"
        ai_goal(request, "ai_deadline_result", result=outcome, wait_bucket=wait)
        return
    if reason == "ok":
        goal, outcome = "ai_answer_shown", "answer"
    elif reason in {"no_context", "no_supported_answer"}:
        goal, outcome = "ai_no_answer", "no_answer"
    elif reason in {"request_limit_reached", "quota_or_rate_limit"}:
        goal, outcome = "ai_limit_reached", "limit"
    else:
        goal, outcome = "ai_error_shown", "error"
    safe_reason = reason if reason in AI_VALUES["reason"] else "other"
    ai_goal(request, goal, result=outcome, reason=safe_reason, wait_bucket=wait)


def page_data(request):
    if not enabled(request):
        return None
    match = request.resolver_match
    page = match.view_name if match else "page"
    if page == "home":
        section = request.GET.get("section", "students")
        if section in {"students", "exchange", "notifications", "help", "settings"}:
            page += ":" + section
    page = re.sub(r"[^a-zA-Z0-9_:.-]", "", page)[:100] or "page"
    user = request.user
    role = user.role if user.is_authenticated and user.role in ROLES else "guest"
    pending = request.session.pop(SESSION_KEY, [])
    events = []
    if request.COOKIES.get(COOKIE) == CONSENT:
        events = [{"goal": event["goal"], "role": event["role"]} for event in pending
                  if isinstance(event, dict) and event.get("goal") in GOALS and event.get("role") in ROLES]
    if request.COOKIES.get(COOKIE) == CONSENT:
        events.extend(getattr(request, "_ai_analytics_events", []))
        request._ai_analytics_events = []
    return {"counter": COUNTER_ID, "page": page, "role": role,
            "language": getattr(request, "ui_language", "ru"),
            "url": "https://goglobal-edu.ru/analytics/" + page.replace(":", "/") + "/",
            "events": events}
