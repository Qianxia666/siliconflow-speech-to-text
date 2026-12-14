"""第十一轮审计回归用例。

覆盖：上游给出的 ``duration`` 可能是 JSON 无法表示的非有限数（``1e400`` 会被
``json.loads`` 解析成 ``inf``，``NaN`` 也被标准库接受）。这类值若原样写进
``verbose_json``，``jsonify`` 会输出 ``Infinity``/``NaN``，整个响应不再是合法
JSON，客户端连其它字段也读不到。非有限数值应按「上游没给」处理。
"""

import unittest

import app as app_module


class NonFiniteDurationTests(unittest.TestCase):
    def test_infinite_duration_is_omitted(self):
        payload = app_module._build_verbose_payload({"duration": float("inf")})

        self.assertNotIn("duration", payload)

    def test_nan_duration_is_omitted(self):
        payload = app_module._build_verbose_payload({"duration": float("nan")})

        self.assertNotIn("duration", payload)

    def test_finite_duration_is_kept(self):
        payload = app_module._build_verbose_payload({"duration": 3})

        self.assertEqual(payload["duration"], 3.0)


if __name__ == "__main__":
    unittest.main()
