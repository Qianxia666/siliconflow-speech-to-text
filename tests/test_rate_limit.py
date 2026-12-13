import unittest
from unittest.mock import patch

import app as app_module


class RateLimitTests(unittest.TestCase):
    _MUTATED_CONFIG_KEYS = ("TESTING", "RATE_LIMIT_PER_MINUTE")

    def setUp(self):
        # 保存原始配置，避免 tearDown 把值硬编码成 0 后污染后续用例类。
        self._saved_config = {
            key: app_module.app.config.get(key) for key in self._MUTATED_CONFIG_KEYS
        }
        app_module.app.config.update(TESTING=True, RATE_LIMIT_PER_MINUTE=2)
        app_module._RATE_LIMITER.reset()
        self.client = app_module.app.test_client()

    def tearDown(self):
        app_module._RATE_LIMITER.reset()
        for key, value in self._saved_config.items():
            if value is None:
                app_module.app.config.pop(key, None)
            else:
                app_module.app.config[key] = value

    def _post(self, remote_addr="10.0.0.1"):
        with patch.object(
            app_module,
            "_perform_text_optimization",
            return_value=("校准文本", "校准成功！", True),
        ):
            return self.client.post(
                "/api/recalibrate",
                json={"raw_transcription": "你好"},
                environ_base={"REMOTE_ADDR": remote_addr},
            )

    def test_requests_beyond_limit_are_rejected_with_retry_after(self):
        self.assertEqual(self._post().status_code, 200)
        self.assertEqual(self._post().status_code, 200)
        blocked = self._post()
        self.assertEqual(blocked.status_code, 429)
        self.assertGreaterEqual(int(blocked.headers["Retry-After"]), 1)
        self.assertEqual(blocked.get_json()["error"]["type"], "rate_limit_error")

    def test_limits_are_tracked_per_client_address(self):
        self.assertEqual(self._post("10.0.0.1").status_code, 200)
        self.assertEqual(self._post("10.0.0.1").status_code, 200)
        self.assertEqual(self._post("10.0.0.1").status_code, 429)
        self.assertEqual(self._post("10.0.0.2").status_code, 200)

    def test_disabled_limit_never_blocks(self):
        app_module.app.config.update(RATE_LIMIT_PER_MINUTE=0)
        for _ in range(5):
            self.assertEqual(self._post().status_code, 200)


class EffectiveRateLimitTests(unittest.TestCase):
    def test_invalid_runtime_overrides_fall_back_to_safe_default(self):
        invalid_values = [
            -1,
            -60,
            "abc",
            "",
            "   ",
            None,
            app_module.RATE_LIMIT_MAX_PER_MINUTE + 1,
            10**9,
            float("inf"),
            True,
            {"limit": 1},
        ]
        for value in invalid_values:
            with (
                self.subTest(value=repr(value)),
                patch.dict(app_module.app.config, {"RATE_LIMIT_PER_MINUTE": value}),
            ):
                self.assertEqual(
                    app_module._effective_rate_limit(),
                    app_module.RATE_LIMIT_PER_MINUTE,
                )

    def test_valid_runtime_overrides_are_honoured(self):
        cases = (
            (0, 0),
            (30, 30),
            ("45", 45),
            (
                app_module.RATE_LIMIT_MAX_PER_MINUTE,
                app_module.RATE_LIMIT_MAX_PER_MINUTE,
            ),
        )
        for value, expected in cases:
            with (
                self.subTest(value=repr(value)),
                patch.dict(app_module.app.config, {"RATE_LIMIT_PER_MINUTE": value}),
            ):
                self.assertEqual(app_module._effective_rate_limit(), expected)

    def test_requests_still_succeed_with_invalid_rate_limit_config(self):
        app_module._RATE_LIMITER.reset()
        self.addCleanup(app_module._RATE_LIMITER.reset)
        client = app_module.app.test_client()
        with (
            patch.dict(
                app_module.app.config, {"RATE_LIMIT_PER_MINUTE": "not-a-number"}
            ),
            patch.object(
                app_module,
                "_perform_text_optimization",
                return_value=("校准文本", "校准成功！", True),
            ),
        ):
            response = client.post(
                "/api/recalibrate", json={"raw_transcription": "你好"}
            )
        self.assertEqual(response.status_code, 200)


class RateLimiterRegistryTests(unittest.TestCase):
    def test_key_registry_is_capped_to_avoid_unbounded_growth(self):
        limiter = app_module.RateLimiter(window_seconds=60, max_keys=5)
        for index in range(200):
            limiter.hit(f"client-{index}", 10)
        self.assertLessEqual(len(limiter._hits), 5)

    def test_reset_clears_all_counters(self):
        limiter = app_module.RateLimiter(window_seconds=60)
        limiter.hit("client-a", 10)
        limiter.reset()
        self.assertEqual(len(limiter._hits), 0)


if __name__ == "__main__":
    unittest.main()
