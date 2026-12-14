"""启动监听地址（HOST）与启动横幅回归（app.py:92-95、app.py:1714-1725）。

为什么需要这组用例
------------------
``HOST`` 在模块导入时由 ``app.py:95`` 的兜底表达式决定，之后才被 ``serve()`` 使用。
改了这一行却没有任何用例覆盖，等于「默认仍绑 0.0.0.0」这种回归可以悄悄发生 ——
而这正是本轮修复的 P1：``/api/*`` 无 token 鉴权，默认不该对局域网开放。

三态覆盖
--------
* 未设置 HOST   → 必须回落到回环 ``127.0.0.1``；
* HOST 为空白   → ``_text_env`` 返回 ``None``，兜底表达式必须接住，否则 ``serve(host=None)`` 启动即崩；
* HOST 显式值   → 必须原样透传（含 ``0.0.0.0`` 这类运维刻意的通配监听）。

横幅断言同时锁定两件事：IPv6 字面量要加方括号，通配监听要在启动时给出局域网暴露提示。
"""

import importlib
import os
import runpy
import unittest
from unittest.mock import patch

import waitress

import app as app_module

LOOPBACK = "127.0.0.1"
LAN_WARNING_FRAGMENT = "局域网内其他机器可访问页面"


class HostResolutionTests(unittest.TestCase):
    """HOST 缺省值只在重新导入模块时才会重新求值，因此必须按环境变量 reload。"""

    def _resolve(self, raw):
        original = os.environ.get("HOST")
        try:
            if raw is None:
                os.environ.pop("HOST", None)
            else:
                os.environ["HOST"] = raw
            return importlib.reload(app_module).HOST
        finally:
            # 还原环境并重新导入，避免把测试用的 HOST 泄漏给后续用例类。
            if original is None:
                os.environ.pop("HOST", None)
            else:
                os.environ["HOST"] = original
            importlib.reload(app_module)

    def test_default_host_is_loopback(self):
        self.assertEqual(self._resolve(None), LOOPBACK)

    def test_blank_host_falls_back_to_loopback(self):
        # _text_env 对空白值返回 None：少了兜底就会把 None 交给 serve()，启动即崩。
        self.assertEqual(self._resolve("   "), LOOPBACK)

    def test_explicit_host_is_passed_through(self):
        self.assertEqual(self._resolve("0.0.0.0"), "0.0.0.0")
        self.assertEqual(self._resolve("192.168.1.10"), "192.168.1.10")

    def test_bracketed_ipv6_host_is_normalised(self):
        # ``HOST="[::]"`` 是 URL 写法，原样交给 waitress 会启动即崩。
        self.assertEqual(self._resolve("[::]"), "::")
        self.assertEqual(self._resolve("[::1]"), "::1")


class StartupBannerTests(unittest.TestCase):
    """横幅格式与告警文案：改文案必须同步改用例，避免告警悄悄消失。"""

    def _banner(self, host, port=5099):
        with (
            patch.object(app_module, "HOST", host),
            patch.object(app_module, "SERVER_PORT", port),
        ):
            with self.assertLogs(app_module.app.logger, level="INFO") as captured:
                app_module._log_startup_configuration()
        return "\n".join(captured.output)

    def test_loopback_banner_does_not_claim_lan_exposure(self):
        text = self._banner(LOOPBACK)
        self.assertIn("监听 http://127.0.0.1:5099", text)
        self.assertNotIn(LAN_WARNING_FRAGMENT, text)

    def test_wildcard_host_banner_warns_about_lan(self):
        text = self._banner("0.0.0.0")
        self.assertIn("监听 http://0.0.0.0:5099", text)
        self.assertIn(LAN_WARNING_FRAGMENT, text)

    def test_ipv6_host_is_bracketed_in_banner(self):
        text = self._banner("::1")
        self.assertIn("监听 http://[::1]:5099", text)
        self.assertNotIn("http://::1:", text)
        self.assertNotIn(LAN_WARNING_FRAGMENT, text)


class ServeCallTests(unittest.TestCase):
    """``__main__`` 启动段必须把配置值交给 serve()，不得再回到硬编码地址。"""

    def test_serve_receives_configured_host_and_port(self):
        calls = []
        original = os.environ.get("HOST")
        try:
            os.environ["HOST"] = "10.1.2.3"
            os.environ["PORT"] = "5098"
            with patch.object(
                waitress, "serve", lambda app, **kwargs: calls.append(kwargs)
            ):
                runpy.run_module("app", run_name="__main__")
        finally:
            if original is None:
                os.environ.pop("HOST", None)
            else:
                os.environ["HOST"] = original
            os.environ.pop("PORT", None)

        self.assertEqual(len(calls), 1, "启动段必须调用且只调用一次 serve()")
        self.assertEqual(
            calls[0]["host"],
            "10.1.2.3",
            f"serve() 的 host 必须来自 HOST 配置：{calls[0]}",
        )
        self.assertEqual(
            calls[0]["port"], 5098, f"serve() 的 port 必须来自 PORT 配置：{calls[0]}"
        )
        # 默认值下 waitress 只有 4 个线程且无超时，慢请求可以把服务占满。
        self.assertGreaterEqual(
            calls[0]["threads"], 8, f"serve() 必须显式配置并发线程：{calls[0]}"
        )
        self.assertEqual(calls[0]["channel_timeout"], 300)
        self.assertEqual(calls[0]["connection_limit"], 100)
        self.assertEqual(
            calls[0]["max_request_body_size"],
            app_module.MAX_REQUEST_BODY_BYTES,
            "waitress 的请求体上限必须与 413 文案一致，而不是默认的 1 GiB",
        )


if __name__ == "__main__":
    unittest.main()
