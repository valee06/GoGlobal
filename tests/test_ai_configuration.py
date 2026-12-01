import os
import unittest
from unittest.mock import Mock, patch

from ai.configuration import build_adapter, load_config


class AIConfigurationTests(unittest.TestCase):
    def settings(self, **changes):
        return {
            "AI_ENABLED": "1",
            "YANDEX_API_KEY": "fake-secret",
            "YANDEX_MODEL_URI": "gpt://test-folder/yandexgpt",
        } | changes

    def test_defaults_disable_requests(self):
        sender = Mock()
        adapter = build_adapter({}, transport=sender)
        result = adapter.generate(question="Вопрос", context="Материал")
        self.assertEqual(result.reason, "disabled")
        sender.assert_not_called()

    def test_valid_configuration(self):
        config = load_config(self.settings(
            AI_TIMEOUT_SECONDS="7.5", AI_MAX_OUTPUT_TOKENS="250"
        ))
        self.assertTrue(config.enabled)
        self.assertEqual(config.timeout, 7.5)
        self.assertEqual(config.max_tokens, 250)
        self.assertNotIn("fake-secret", repr(config))

    def test_invalid_switch(self):
        for value in ("true", "False", "", "2"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                load_config(self.settings(AI_ENABLED=value))

    def test_enabled_requires_key(self):
        for value in ("", "key with spaces", "key\n", "ключ", "key\x00"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                load_config(self.settings(YANDEX_API_KEY=value))

    def test_enabled_requires_valid_model(self):
        for value in ("", "https://example.org", "gpt://folder", "gpt://folder/model?token=key"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                load_config(self.settings(YANDEX_MODEL_URI=value))

    def test_timeout_limits(self):
        for value in ("0", "-1", "61", "nan", "inf", "text"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                load_config(self.settings(AI_TIMEOUT_SECONDS=value))

    def test_output_limits(self):
        for value in ("0", "-1", "1001", "1.5", "text"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                load_config(self.settings(AI_MAX_OUTPUT_TOKENS=value))

    def test_error_does_not_echo_setting(self):
        with self.assertRaises(ValueError) as caught:
            load_config(self.settings(AI_TIMEOUT_SECONDS="private-secret"))
        self.assertEqual(str(caught.exception), "invalid_ai_numeric_setting")

    def test_environment_is_used_when_no_mapping_passed(self):
        with patch.dict(os.environ, self.settings(), clear=True):
            self.assertTrue(load_config().enabled)

    def test_empty_mapping_does_not_use_real_environment(self):
        with patch.dict(os.environ, self.settings(), clear=True):
            self.assertFalse(load_config({}).enabled)

    @patch("ai.yandex.http_transport")
    def test_construction_makes_no_request(self, sender):
        adapter = build_adapter(self.settings(), transport=sender)
        self.assertTrue(adapter.config.enabled)
        sender.assert_not_called()


if __name__ == "__main__":
    unittest.main()
