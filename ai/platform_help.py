"""Verified GoGlobal navigation and workflow facts for the assistant."""

from accounts.models import User


PLATFORM_SOURCE_ID = 0  # Route instructions use positive database IDs.


def platform_help(user, language):
    facts = [
        "В личном кабинете есть раздел «Настройки уведомлений» (Notification preferences).",
        "Прогресс этапа считает подтверждённые задачи. Отправленная задача со статусом «На проверке» ещё не подтверждена.",
        "Срок конкретной задачи виден в списке задач и её карточке. Срок указан в часовом поясе вуза соответствующего этапа.",
    ]
    if user.role == User.Role.STUDENT:
        facts.extend([
            "Студент открывает свой список задач через «Мои задачи» (My tasks) в кабинете.",
            "В кабинете студента есть раздел «Мой buddy» (My buddy) для сведений о назначенном buddy.",
            "В кабинете студента есть раздел «К кому обратиться» (Where to get help) для поиска помощи.",
        ])
    elif user.role == User.Role.BUDDY:
        facts.append("Buddy открывает список закреплённых студентов из личного кабинета.")
    title = "GoGlobal platform guide" if language == "en" else "Справка GoGlobal"
    return f"[{PLATFORM_SOURCE_ID}] {title}\n" + "\n".join(facts)
