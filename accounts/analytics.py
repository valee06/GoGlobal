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
    return {"counter": COUNTER_ID, "page": page, "role": role,
            "language": getattr(request, "ui_language", "ru"),
            "url": "https://goglobal-edu.ru/analytics/" + page.replace(":", "/") + "/",
            "events": events}
