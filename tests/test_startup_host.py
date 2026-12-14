"""启动监听地址（HOST）与启动横幅回归（`_normalize_listen_host`、`_log_startup_configuration`）。

为什么需要这组用例
------------------
``HOST`` 在模块导入时由兜底表达式决定，之后才被 ``serve()`` 使用。
改了这一行却没有任何用例覆盖，等于「默认仍绑 0.0.0.0」这种回归可以悄悄发生 ——
而这正是本轮修复的 P1：``/api/*`` 无 token 鉴权，默认不该对局域网开放。

三态覆盖
--------
* 未设置 HOST   → 必须回落到回环 ``127.0.0.1``；
* HOST 为空白   → ``_text_env`` 返回 ``None``，兜底表达式必须接住，否则 ``serve(host=None)`` 启动即崩；
* HOST 显式值   → 必须原样透传（含 ``0.0.0.0`` 这类运维刻意的通配监听）。

横幅断言同时锁定两件事：IPv6 字面量要加方括号，通配监听要在启动时给出局域网暴露提示。
"""

import http.client
import importlib
import json
import os
import runpy
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import waitress

import app as app_module

LOOPBACK = "127.0.0.1"
LAN_WARNING_FRAGMENT = "局域网内其他机器可访问页面"
REPO_ROOT = Path(__file__).resolve().parent.parent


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
            2 * app_module.MAX_REQUEST_BODY_BYTES,
            "waitress 上限只做兜底，必须是 Flask 上限的 2 倍；两者相等时 "
            "waitress 会抢先返回 text/plain 413，丢掉 JSON 错误体与安全响应头",
        )


class WaitressBodyLimitTests(unittest.TestCase):
    """真实 waitress 进程：超限请求必须由 Flask 生成 JSON 413。

    修复前 ``max_request_body_size`` 与 ``MAX_CONTENT_LENGTH`` 相等，落在两者
    之间的请求会在 waitress 层被拒，客户端拿到 text/plain 且没有安全响应头，
    与 ``/api/*`` 的 JSON 契约不符。这里启动真实 ``__main__`` 进程复现该边界：
    ``MAX_UPLOAD_MB=1`` → Flask 上限 2 MiB、waitress 兜底 4 MiB，发送 3 MiB。
    """

    @classmethod
    def setUpClass(cls):
        cls._port = cls._free_port()
        cls._process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import runpy; runpy.run_module('app', run_name='__main__')",
            ],
            cwd=REPO_ROOT,
            env=dict(
                os.environ,
                HOST=LOOPBACK,
                PORT=str(cls._port),
                MAX_UPLOAD_MB="1",
                RATE_LIMIT_PER_MINUTE="0",
            ),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cls._wait_until_ready()

    @classmethod
    def tearDownClass(cls):
        cls._process.terminate()
        try:
            cls._process.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - 仅在进程卡死时触发
            cls._process.kill()
            cls._process.wait(timeout=10)

    @staticmethod
    def _free_port():
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind((LOOPBACK, 0))
            return probe.getsockname()[1]

    @classmethod
    def _wait_until_ready(cls):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if cls._process.poll() is not None:
                raise AssertionError(
                    f"waitress 进程已退出，退出码 {cls._process.returncode}"
                )
            try:
                connection = http.client.HTTPConnection(LOOPBACK, cls._port, timeout=1)
                try:
                    connection.request("GET", "/healthz")
                    if connection.getresponse().status == 200:
                        return
                finally:
                    connection.close()
            except OSError:
                pass
            time.sleep(0.1)
        raise AssertionError("waitress 进程 20 秒内未就绪")

    def _post_multipart(self, path, payload_size):
        boundary = "waitress-limit"
        head = (
            f"--{boundary}\r\nContent-Disposition: form-data; "
            'name="audio_file"; filename="big.wav"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode()
        tail = f"\r\n--{boundary}--\r\n".encode()
        body = head + b"\0" * payload_size + tail
        connection = http.client.HTTPConnection(LOOPBACK, self._port, timeout=30)
        try:
            connection.request(
                "POST",
                path,
                body=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
            response = connection.getresponse()
            return response.status, response.getheader("Content-Type"), response.read()
        finally:
            connection.close()

    def test_oversized_body_is_rejected_by_flask_with_json_and_headers(self):
        # 3 MiB：大于 Flask 的 2 MiB 上限，仍小于 waitress 的 4 MiB 兜底。
        status, content_type, body = self._post_multipart(
            "/api/transcribe", 3 * 1024 * 1024
        )
        self.assertEqual(status, 413, "Flask 上限必须先于 waitress 兜底生效")
        self.assertIn("application/json", content_type or "")
        self.assertEqual(json.loads(body)["error"]["code"], "request_too_large")


if __name__ == "__main__":
    unittest.main()
