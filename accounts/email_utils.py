def normalize_email_address(email: str) -> str:
    """Привести email к формату, используемому для идентификации аккаунта."""
    return email.strip().lower()
