"""第九轮审计回归用例。

覆盖：
* ``verbose_json`` + 摘要模型时 ``text`` 已被摘要替换，``segments`` 仍是逐字稿
  分段，两者不同源却一起返回；
* 上游返回非字符串的 ``task`` / ``language`` 被原样透出，破坏 OpenAI 契约；
* 日志转义先截输入再膨胀，``MAX_UPSTREAM_ERROR_CHARS`` 不再限制输出长度。
"""

import io
import unittest
from unittest.mock import patch

import app as app_module


class VerbosePayloadTests(unittest.TestCase):
    def test_non_string_task_and_language_are_normalized(self):
        payload = app_module._build_verbose_payload(
            {"task": ["transcribe"], "language": 42, "segments": []}
        )

        self.assertEqual(payload["task"], "transcribe")
        self.assertEqual(payload["language"], "unknown")

    def test_string_metadata_is_preserved(self):
        payload = app_module._build_verbose_payload(
            {"task": "transcribe", "language": "zh", "duration": 1.5}
        )

        self.assertEqual(payload["task"], "transcribe")
        self.assertEqual(payload["language"], "zh")
        self.assertEqual(payload["duration"], 1.5)


class OpenAiVerboseSummaryTests(unittest.TestCase):
    def setUp(self):
        self.client = app_module.app.test_client()
        self.saved_token = app_module.API_ACCESS_TOKEN
        app_module.API_ACCESS_TOKEN = "test-token"
        self.headers = {"Authorization": "Bearer test-token"}

    def tearDown(self):
        app_module.API_ACCESS_TOKEN = self.saved_token

    def _post(self, model):
        return self.client.post(
            "/v1/audio/transcriptions",
            data={
                "file": (io.BytesIO(b"audio"), "sample.wav"),
                "model": model,
                "response_format": "verbose_json",
            },
            headers=self.headers,
            content_type="multipart/form-data",
        )

    def test_summary_drops_transcription_segments(self):
        metadata = {
            "task": "transcribe",
            "language": "zh",
            "segments": [{"id": 0, "text": "逐字稿"}],
        }
        with (
            patch.object(
                app_module,
                "_transcribe_audio_verbose",
                return_value=("逐字稿", metadata),
            ),
            patch.object(
                app_module,
                "_perform_text_optimization",
                return_value=("逐字稿", "ok", True),
            ),
            patch.object(
                app_module,
                "_perform_summarization",
                return_value={"status": "success", "summary": "摘要"},
            ),
        ):
            response = self._post(app_module.MODEL_SUMMARIZE)

        payload = response.get_json()
        self.assertEqual(response.status_code, 200, payload)
        self.assertEqual(payload["text"], "摘要")
        self.assertEqual(payload["segments"], [], "摘要正文不能配上逐字稿分段")
        self.assertEqual(payload["language"], "zh")

    def test_calibration_keeps_segments(self):
        metadata = {
            "task": "transcribe",
            "language": "zh",
            "segments": [{"id": 0, "text": "逐字稿"}],
        }
        with (
            patch.object(
                app_module,
                "_transcribe_audio_verbose",
                return_value=("逐字稿", metadata),
            ),
            patch.object(
                app_module,
                "_perform_text_optimization",
                return_value=("逐字稿（校准）", "ok", True),
            ),
        ):
            response = self._post(app_module.MODEL_CALIBRATE)

        payload = response.get_json()
        self.assertEqual(response.status_code, 200, payload)
        self.assertEqual(payload["text"], "逐字稿（校准）")
        self.assertEqual(payload["segments"], metadata["segments"])


class EscapedLogLimitTests(unittest.TestCase):
    def test_escaped_output_never_exceeds_the_limit(self):
        # 每个控制字符转义后是 4 个字符，只截输入会让输出膨胀到 limit 的 4 倍
        escaped = app_module._escape_log_text("\x1b" * 100, 20)

        self.assertLessEqual(len(escaped), 20)

    def test_upstream_error_message_stays_bounded(self):
        message = app_module._escape_log_text(
            "\x0b" * 500, app_module.MAX_UPSTREAM_ERROR_CHARS
        )

        self.assertLessEqual(len(message), app_module.MAX_UPSTREAM_ERROR_CHARS)


if __name__ == "__main__":
    unittest.main()
