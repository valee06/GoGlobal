import re


_DEADLINE_QUESTION = re.compile(
    r"(?:(?:до какого числа|когда) (?:нужно |надо )?(?:выполнить|сдать) задачу"
    r"|(?:какой |когда )?(?:срок|дедлайн) (?:по задаче|у задачи|задачи)"
    r"|(?:what is the deadline for task|when is task)"
    r"|(?:до какого числа|к какому числу)(?: лично мне| мне)?(?: нужно| надо)?"
    r"(?= (?:подготовить|отправить|подать)\s)"
    r"|(?:какой у меня|когда у меня) (?:срок|дедлайн)(?=\?|$))"
    r"(?=\s|\?|$)\s*(.*)",
    re.IGNORECASE,
)


def deadline_task_title(question):
    """Return the task title from a deadline question, or None for other questions."""
    match = _DEADLINE_QUESTION.fullmatch(" ".join(question.split()))
    if match is None:
        return None
    return match[1].rstrip("?").strip().strip('«»„“”‟‹›‘’‚"\'').strip().casefold()


def deadline_title_matches(query, title):
    """Match the full title or a supported short preparation request."""
    title = " ".join(title.split()).casefold()
    if not query:
        return False
    if title == query:
        return True
    action, _, subject = query.partition(" ")
    imperative = {"подготовить": "подготовьте", "отправить": "отправьте", "подать": "подайте"}.get(action)
    if not imperative or not subject:
        return False
    short_title = f"{imperative} {subject}"
    return title == short_title or title.startswith(short_title + " ")
