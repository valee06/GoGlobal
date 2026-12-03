"""Read AI configuration without network requests or automatic .env loading."""

import os
import re

from .yandex import Config, YandexAdapter


def load_config(environ=None):
    source = os.environ if environ is None else environ
    enabled = source.get("AI_ENABLED", "0")
    if enabled not in {"0", "1"}:
        raise ValueError("invalid_ai_enabled")

    try:
        timeout = float(source.get("AI_TIMEOUT_SECONDS", "15"))
        max_tokens = int(source.get("AI_MAX_OUTPUT_TOKENS", "300"))
    except (TypeError, ValueError):
        raise ValueError("invalid_ai_numeric_setting") from None

    api_key = source.get("YANDEX_API_KEY", "")
    model_uri = source.get("YANDEX_MODEL_URI", "")
    if not isinstance(api_key, str) or not isinstance(model_uri, str):
        raise ValueError("invalid_ai_credentials")

    if enabled == "1":
        if not api_key or any(ord(char) < 33 or ord(char) > 126 for char in api_key):
            raise ValueError("missing_or_invalid_yandex_api_key")
        if not re.fullmatch(
            r"gpt://[A-Za-z0-9_-]+/[A-Za-z0-9_./-]+", model_uri
        ):
            raise ValueError("missing_or_invalid_yandex_model_uri")

    return Config(
        api_key=api_key,
        model_uri=model_uri,
        enabled=enabled == "1",
        timeout=timeout,
        max_tokens=max_tokens,
    )


def build_adapter(environ=None, *, transport=None):
    config = load_config(environ)
    if transport is None:
        return YandexAdapter(config)
    return YandexAdapter(config, transport=transport)
