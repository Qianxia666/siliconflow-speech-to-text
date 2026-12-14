"""第十轮审计回归用例。

覆盖：上游对极短音频返回 ``duration: 0`` 时，取值阶段不能再用真值过滤把它
当成「字段缺失」丢掉，否则调用方无法区分「上游没给」与「上游给了 0」。
"""

import io
import unittest
from unittest.mock import Mock, patch

from werkzeug.datastructures import FileStorage

import app as app_module


class DurationZeroTests(unittest.TestCase):
    def test_duration_zero_survives_metadata_filtering(self):
        response = Mock(status_code=200)
        response.json.return_value = {"text": "hi", "duration": 0}
        upload = FileStorage(
            stream=io.BytesIO(b"audio"),
            filename="sample.wav",
            content_type="audio/wav",
        )

        with (
            patch.object(app_module, "S2T_API_KEY", "test-key"),
            patch.object(app_module.requests, "post", return_value=response),
            patch.object(app_module, "_read_bounded_upstream_body"),
        ):
            text, metadata = app_module._request_s2t_transcription(upload)

        self.assertEqual(text, "hi")
        self.assertEqual(metadata["duration"], 0)
        self.assertEqual(app_module._build_verbose_payload(metadata)["duration"], 0.0)
