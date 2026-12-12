import re


_DEADLINE_QUESTION = re.compile(
    r"(?:(?:до какого числа|когда) (?:нужно |надо )?(?:выполнить|сдать) задачу"
    r"|(?:какой |когда )?(?:срок|дедлайн) (?:по задаче|у задачи|задачи)"
    r"|(?:what is the deadline for task|when is task))"
    r"(?=\s|\?|$)\s*(.*)",
    re.IGNORECASE,
)


def deadline_task_title(question):
    """Return the task title from a deadline question, or None for other questions."""
    match = _DEADLINE_QUESTION.fullmatch(" ".join(question.split()))
    if match is None:
        return None
    return match[1].rstrip("?").strip().strip('«»“”"\'').strip().casefold()
