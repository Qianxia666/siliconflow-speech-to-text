"""第八轮审计回归用例。

覆盖：
* 上游错误详情只转义 CR/LF，ESC/VT/FF 等控制字符仍能进入日志与响应体；
* JSON 请求体按 8 字节/字符估算，代理对（emoji）实际占 12 字节，字符数等于
  ``MAX_TEXT_CHARS`` 的合法请求被 413 误杀；
* ``/v1`` 把所有 413 都换成本地「超过 N MB」文案，丢掉上游 413 的真实原因。
"""

import io
import unittest
from unittest.mock import patch

import app as app_module


class _FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = {}
        import json

        self.text = "" if payload is None else json.dumps(payload, ensure_ascii=False)
        self._body = self.text.encode("utf-8")

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload

    def iter_content(self, chunk_size=8192):
        for start in range(0, len(self._body), chunk_size):
            yield self._body[start : start + chunk_size]

    def close(self):
        pass


class UpstreamDetailEscapingTests(unittest.TestCase):
    def test_control_characters_are_escaped(self):
        detail = app_module._extract_api_error_message(
            _FakeResponse(400, {"error": {"message": "boom\nFAKE\x1b[31mRED"}})
        )

        self.assertNotIn("\x1b", detail)
        self.assertNotIn("\n", detail)
        self.assertIn("\\x1b", detail)
        self.assertIn("\\n", detail)


class JsonBodyLimitTests(unittest.TestCase):
    def setUp(self):
        self.client = app_module.app.test_client()
        self.saved = (
            app_module.MAX_TEXT_CHARS,
            app_module.RATE_LIMIT_PER_MINUTE,
            app_module.OPT_API_KEY,
            app_module.OPT_MODEL,
            app_module.SUMMARY_MODEL,
        )
        app_module.MAX_TEXT_CHARS = 20000
        app_module.RATE_LIMIT_PER_MINUTE = 0
        app_module.OPT_API_KEY = "test-opt-key"
        app_module.OPT_MODEL = "test-opt-model"
        app_module.SUMMARY_MODEL = "test-summary-model"

    def tearDown(self):
        (
            app_module.MAX_TEXT_CHARS,
            app_module.RATE_LIMIT_PER_MINUTE,
            app_module.OPT_API_KEY,
            app_module.OPT_MODEL,
            app_module.SUMMARY_MODEL,
        ) = self.saved

    def test_max_length_emoji_text_is_not_rejected_as_too_large(self):
        # 20000 个 emoji 转义后约 240 KB，旧估算（8 字节/字符 + 64 KB）只有 224 KB。
        text = "😀" * app_module.MAX_TEXT_CHARS
        with patch.object(
            app_module.requests,
            "post",
            return_value=_FakeResponse(
                200, {"choices": [{"message": {"content": "摘要"}}]}
            ),
        ):
            response = self.client.post(
                "/api/summarize", json={"text_to_summarize": text}
            )

        self.assertEqual(response.status_code, 200, response.get_json())


class OpenAiFileTooLargeMessageTests(unittest.TestCase):
    def setUp(self):
        self.client = app_module.app.test_client()
        self.saved_token = app_module.API_ACCESS_TOKEN
        app_module.API_ACCESS_TOKEN = "test-token"
        self.headers = {"Authorization": "Bearer test-token"}

    def tearDown(self):
        app_module.API_ACCESS_TOKEN = self.saved_token

    def _post(self):
        return self.client.post(
            "/v1/audio/transcriptions",
            data={
                "file": (io.BytesIO(b"audio"), "sample.wav"),
                "model": app_module.MODEL_CALIBRATE,
            },
            headers=self.headers,
            content_type="multipart/form-data",
        )

    def test_upstream_413_keeps_its_own_reason(self):
        with patch.object(
            app_module,
            "_transcribe_audio_file",
            side_effect=app_module.ServiceError("上游: 音频时长超出限制", 413),
        ):
            response = self._post()

        self.assertEqual(response.status_code, 413)
        self.assertEqual(
            response.get_json()["error"]["message"], "上游: 音频时长超出限制"
        )

    def test_local_size_limit_uses_the_shared_message(self):
        with patch.object(
            app_module,
            "_transcribe_audio_file",
            side_effect=app_module.ServiceError(
                "上传文件过大", 413, file_too_large=True
            ),
        ):
            response = self._post()

        self.assertEqual(response.status_code, 413)
        self.assertEqual(
            response.get_json()["error"]["message"],
            app_module.OPENAI_FILE_TOO_LARGE_MESSAGE,
        )


if __name__ == "__main__":
    unittest.main()
