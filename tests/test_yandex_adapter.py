import copy
import unittest
from unittest.mock import Mock, patch

from ai.yandex import Config, ProviderError, YandexAdapter, http_transport


def response():
    return {
        "alternatives": [{
            "status": "ALTERNATIVE_STATUS_FINAL",
            "message": {"role": "assistant", "text": "ANSWER\nОтвет по инструкции."},
        }],
        "usage": {"inputTextTokens": "20", "completionTokens": "5", "totalTokens": "25"},
    }


class YandexAdapterTests(unittest.TestCase):
    def setUp(self):
        self.config = Config(api_key="test-secret", model_uri="gpt://test-folder/yandexgpt", enabled=True)
        self.transport = Mock(return_value=response())
        self.adapter = YandexAdapter(self.config, transport=self.transport)

    def generate(self, **kwargs):
        return self.adapter.generate(**({"question": "Какие документы нужны?", "context": "Учебная инструкция."} | kwargs))

    def test_request_and_usage(self):
        result = self.generate()
        self.assertEqual(result.reason, "ok")
        self.assertEqual(result.text, "Ответ по инструкции.")
        self.assertEqual(result.usage.total_tokens, 25)
        payload = self.transport.call_args.args[0]
        self.assertEqual(payload["completionOptions"]["maxTokens"], "300")
        self.assertFalse(payload["completionOptions"]["stream"])
        self.assertEqual(self.transport.call_args.kwargs["timeout"], 15)
        self.assertNotIn("test-secret", str(payload))

    def test_disabled_never_calls_transport(self):
        adapter = YandexAdapter(Config(), transport=self.transport)
        self.assertEqual(adapter.generate(question="Вопрос", context="Текст").reason, "disabled")
        self.transport.assert_not_called()

    def test_untagged_refusal_with_citation_is_not_an_answer(self):
        self.transport.return_value["alternatives"][0]["message"]["text"] = "В материалах нет информации [2]."
        result = self.generate()
        self.assertEqual(result.reason, "invalid_response")
        self.assertEqual(result.usage.total_tokens, 25)

    def test_missing_credentials_never_calls_transport(self):
        adapter = YandexAdapter(Config(enabled=True), transport=self.transport)
        self.assertEqual(adapter.generate(question="Вопрос", context="Текст").reason, "not_configured")
        self.transport.assert_not_called()

    def test_input_limits(self):
        for kwargs, expected in [
            ({"question": " "}, "invalid_question"),
            ({"question": "x" * 2001}, "invalid_question"),
            ({"context": " "}, "no_context"),
            ({"context": "x" * 20001}, "context_too_large"),
        ]:
            with self.subTest(expected=expected):
                self.assertEqual(self.generate(**kwargs).reason, expected)
        self.transport.assert_not_called()

    def test_http_errors_without_retries(self):
        for status, expected in [(401, "authentication_failed"), (403, "access_denied"),
                                 (429, "quota_or_rate_limit"), (503, "provider_unavailable"),
                                 (400, "request_rejected")]:
            with self.subTest(status=status):
                self.transport.reset_mock()
                self.transport.side_effect = ProviderError(status)
                self.assertEqual(self.generate().reason, expected)
                self.transport.assert_called_once()

    def test_timeout_without_private_details_or_retry(self):
        self.transport.side_effect = TimeoutError("secret@example.invalid test-secret")
        result = self.generate()
        self.assertEqual(result.reason, "timeout")
        self.assertNotIn("secret", repr(result))
        self.transport.assert_called_once()

    def test_network_and_json_errors(self):
        for error, expected in [(ConnectionError("private"), "network_error"),
                                (ValueError("private"), "invalid_response")]:
            self.transport.side_effect = error
            self.assertEqual(self.generate().reason, expected)

    def test_malformed_responses(self):
        for data in [None, [], {}, {"result": None}, {"alternatives": []}]:
            self.transport.return_value = data
            self.assertEqual(self.generate().reason, "invalid_response")

    def test_invalid_usage(self):
        for value in [True, -1, "invalid", 1.5]:
            data = response()
            data["usage"]["inputTextTokens"] = value
            self.transport.return_value = data
            self.assertEqual(self.generate().reason, "invalid_response")

    def test_incomplete_answers_not_exposed_but_usage_retained(self):
        for status, expected in [("TRUNCATED_FINAL", "answer_truncated"),
                                 ("CONTENT_FILTER", "content_filtered"),
                                 ("PARTIAL", "answer_incomplete")]:
            data = response()
            data["alternatives"][0]["status"] = "ALTERNATIVE_STATUS_" + status
            self.transport.return_value = data
            result = self.generate()
            self.assertEqual(result.reason, expected)
            self.assertEqual(result.text, "")
            self.assertEqual(result.usage.total_tokens, 25)

    def test_legacy_envelope_and_safe_representations(self):
        self.transport.return_value = {"result": copy.deepcopy(response())}
        result = self.generate()
        self.assertEqual(result.reason, "ok")
        self.assertNotIn("test-secret", repr(self.config))
        self.assertNotIn("Ответ по инструкции", repr(result))

    @patch("ai.yandex.build_opener")
    def test_real_transport_request_without_network(self, build):
        stream = build.return_value.open.return_value.__enter__.return_value
        stream.read.return_value = b'{}'
        self.assertEqual(http_transport({"modelUri": "test"}, api_key="fake", timeout=3), {})
        request = build.return_value.open.call_args.args[0]
        self.assertTrue(request.full_url.startswith("https://ai.api.cloud.yandex.net/"))
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Api-Key fake")
        self.assertEqual(build.return_value.open.call_args.kwargs["timeout"], 3)


if __name__ == "__main__":
    unittest.main()
