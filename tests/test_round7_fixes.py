"""第七轮审计回归用例。

覆盖：
* 上游先返回 2xx 响应头、再在正文读取中断开时，最后一次尝试的 502/504 被丢弃，
  半截响应被当成成功响应解析，最终变成 500 或误导性错误；
* 跨站 403 在限流之前返回，拒绝路径可无限写 WARNING 日志；
* 日志转义只处理 CR/LF，ESC/VT/FF 仍能进入日志；
* ``_is_valid_http_url`` 从不读取 ``.port``，非法端口被当成可用配置；
* ``/v1`` 的 file_too_large 文案按「超过多少」分叉成中英两种。
"""

import io
import unittest
from unittest.mock import patch

import requests
from werkzeug.datastructures import FileStorage

import app as app_module


class _BrokenBodyResponse:
    """2xx 响应头，但正文读取中途断开（反代超时 / 上游重启）。"""

    status_code = 200
    headers = {}

    def __init__(self):
        self.closed = False

    def iter_content(self, chunk_size=1):
        raise requests.exceptions.ChunkedEncodingError("connection broken")

    def close(self):
        self.closed = True


class UpstreamBodyReadFailureTests(unittest.TestCase):
    def test_last_attempt_body_failure_keeps_the_connection_error(self):
        audio = FileStorage(stream=io.BytesIO(b"audio"), filename="sample.wav")
        broken = _BrokenBodyResponse()
        with (
            patch.object(app_module, "S2T_API_KEY", "s2t-key"),
            patch.object(
                app_module, "S2T_API_URL", "https://s2t.example.test/transcribe"
            ),
            patch.object(app_module, "S2T_MODEL", "s2t-model"),
            patch.object(app_module, "RETRY_ATTEMPTS", 1),
            patch.object(app_module.requests, "post", return_value=broken),
        ):
            with self.assertRaises(app_module.ServiceError) as ctx:
                app_module._request_s2t_transcription(audio)

        self.assertEqual(ctx.exception.status_code, 502)
        self.assertIn("无法连接语音转录服务", str(ctx.exception))


class LogSanitizingTests(unittest.TestCase):
    def setUp(self):
        app_module.app.config.update(TESTING=True)
        self.client = app_module.app.test_client()

    def tearDown(self):
        app_module._RATE_LIMITER.reset()

    def test_control_characters_are_escaped_for_logs(self):
        self.assertEqual(
            app_module._escape_log_text("a\x1bb\x0bc\x0cd\r\n"),
            "a\\x1bb\\x0bc\\x0cd\\r\\n",
        )

    def test_rejection_log_escapes_engine_control_characters(self):
        app_module._RATE_LIMITER.reset()
        with self.assertLogs(app_module.app.logger, level="WARNING") as logs:
            response = self.client.post(
                "/api/x%1BFAKE",
                data=b"",
                headers={"Origin": "https://evil.example"},
            )

        self.assertEqual(response.status_code, 403)
        output = "\n".join(logs.output)
        self.assertIn("\\x1b", output)
        self.assertNotIn("\x1b", output)


class CrossSiteRateLimitTests(unittest.TestCase):
    def setUp(self):
        app_module.app.config.update(TESTING=True)
        self.client = app_module.app.test_client()

    def tearDown(self):
        app_module._RATE_LIMITER.reset()
        app_module.app.config.pop("RATE_LIMIT_PER_MINUTE", None)

    def test_cross_site_rejections_consume_the_rate_limit(self):
        app_module._RATE_LIMITER.reset()
        app_module.app.config["RATE_LIMIT_PER_MINUTE"] = 1
        headers = {"Origin": "https://evil.example"}

        first = self.client.post(
            "/api/summarize", json={"text_to_summarize": "x"}, headers=headers
        )
        second = self.client.post(
            "/api/summarize", json={"text_to_summarize": "x"}, headers=headers
        )

        self.assertEqual(first.status_code, 403)
        self.assertEqual(second.status_code, 429)
        self.assertEqual(second.get_json()["error"]["type"], "rate_limit_error")


class UploadUrlValidationTests(unittest.TestCase):
    def test_out_of_range_or_non_numeric_ports_are_rejected(self):
        self.assertFalse(
            app_module._is_valid_http_url("https://api.example.com:99999/v1")
        )
        self.assertFalse(app_module._is_valid_http_url("http://api.example.com:abc/v1"))
        self.assertTrue(
            app_module._is_valid_http_url("https://api.example.com:8443/v1")
        )


class OpenAiFileTooLargeMessageTests(unittest.TestCase):
    def setUp(self):
        app_module.app.config.update(TESTING=True)
        self.client = app_module.app.test_client()
        self.headers = {"Authorization": "Bearer access"}

    def tearDown(self):
        app_module._RATE_LIMITER.reset()

    def test_per_file_and_body_limits_share_one_message(self):
        with (
            patch.object(app_module, "API_ACCESS_TOKEN", "access"),
            patch.object(app_module, "S2T_API_KEY", "s2t-key"),
            patch.object(app_module, "S2T_MODEL", "s2t-model"),
            patch.object(app_module, "MAX_UPLOAD_BYTES", 3),
        ):
            per_file = self.client.post(
                "/v1/audio/transcriptions",
                headers=self.headers,
                data={
                    "file": (io.BytesIO(b"four"), "sample.wav"),
                    "model": app_module.MODEL_CALIBRATE,
                },
                content_type="multipart/form-data",
            )
        with (
            patch.object(app_module, "API_ACCESS_TOKEN", "access"),
            patch.dict(app_module.app.config, {"MAX_CONTENT_LENGTH": 16}),
        ):
            body_limit = self.client.post(
                "/v1/audio/transcriptions",
                headers=self.headers,
                data={
                    "file": (io.BytesIO(b"audio" * 100), "sample.wav"),
                    "model": app_module.MODEL_CALIBRATE,
                },
                content_type="multipart/form-data",
            )

        self.assertEqual(per_file.status_code, 413)
        self.assertEqual(body_limit.status_code, 413)
        self.assertEqual(
            per_file.get_json()["error"]["message"],
            app_module.OPENAI_FILE_TOO_LARGE_MESSAGE,
        )
        self.assertEqual(
            body_limit.get_json()["error"]["message"],
            app_module.OPENAI_FILE_TOO_LARGE_MESSAGE,
        )
