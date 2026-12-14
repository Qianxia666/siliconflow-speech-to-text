"""跨站守卫回归用例：``/api/*`` 只允许本机页面调用。

复现载荷（修复前）::

    POST /api/summarize  Origin: https://evil.example   -> 503（直达视图逻辑）
    POST /api/summarize  Origin: null                   -> 503（直达视图逻辑）

``/api/*`` 没有 token 鉴权，且 multipart / 表单属于 CORS「简单请求」，
恶意页面无需预检即可发出，修复前可替受害者消耗 S2T / OPT 上游配额。
修复后两条载荷都必须 403，其余合法调用（本机 Origin、无 Origin 的脚本、
只读请求）行为不变。
"""

import os
import unittest
from unittest.mock import patch

import app as app_module


class CrossSiteGuardTests(unittest.TestCase):
    def setUp(self):
        app_module.app.config.update(TESTING=True)
        self.client = app_module.app.test_client()
        self.payload = {"text_to_summarize": "跨站载荷"}

    def tearDown(self):
        app_module._RATE_LIMITER.reset()

    def _post(self, origin=None, path="/api/summarize", host=None):
        # 每个用例前清空限流桶，避免 429 掩盖守卫结果。
        app_module._RATE_LIMITER.reset()
        headers = {} if origin is None else {"Origin": origin}
        if host:
            headers["Host"] = host
        return self.client.post(path, json=self.payload, headers=headers)

    def test_cross_site_origin_is_rejected(self):
        response = self._post("https://evil.example")
        self.assertEqual(response.status_code, 403)
        payload = response.get_json()
        self.assertIn("跨站", payload["error"]["message"])
        self.assertEqual(payload["error"]["code"], "cross_site_rejected")

    def test_null_origin_is_rejected(self):
        # Origin: null = file:// 或沙箱 iframe，无法归属到受信页面。
        self.assertEqual(self._post("null").status_code, 403)

    def test_loopback_origin_still_reaches_view(self):
        # 只要不是 403 就说明过了守卫；未配置上游 Key 时视图返回 503。
        self.assertNotEqual(self._post("http://localhost:5000").status_code, 403)

    def test_missing_origin_is_not_cross_site(self):
        # curl / 本地脚本不带 Origin，必须继续可用。
        self.assertNotEqual(self._post().status_code, 403)

    def test_rejection_log_escapes_newlines_in_path(self):
        """PATH_INFO 已被百分号解码：%0A 不得在日志里伪造独立行。"""
        app_module._RATE_LIMITER.reset()
        with self.assertLogs(app_module.app.logger, level="WARNING") as logs:
            response = self.client.post(
                "/api/x%0AFAKE-STOPPED",
                data=b"",
                headers={"Origin": "https://evil.example"},
            )

        self.assertEqual(response.status_code, 403)
        self.assertIn("\\n", logs.output[0])
        self.assertNotIn("\nFAKE-STOPPED", "\n".join(logs.output))

    def test_allowed_origin_hosts_env_is_honoured(self):
        with patch.dict(os.environ, {"ALLOWED_ORIGIN_HOSTS": "stt.example.com"}):
            self.assertNotEqual(self._post("https://stt.example.com").status_code, 403)

    def test_same_host_on_another_port_is_rejected(self):
        # 同主机不同端口是不同来源：只比主机名会让任意本机端口上的页面被放行。
        with patch.dict(os.environ, {"ALLOWED_ORIGIN_HOSTS": "stt.example.com"}):
            self.assertEqual(
                self._post("https://stt.example.com:8443").status_code, 403
            )
        self.assertEqual(self._post("http://localhost:8080").status_code, 403)

    def test_allowed_origin_hosts_accepts_an_explicit_port(self):
        with patch.dict(os.environ, {"ALLOWED_ORIGIN_HOSTS": "stt.example.com:8443"}):
            self.assertNotEqual(
                self._post("https://stt.example.com:8443").status_code, 403
            )
            self.assertEqual(
                self._post("https://stt.example.com:9443").status_code, 403
            )

    def test_allowed_origin_hosts_accepts_a_full_origin(self):
        entry = "https://proxy.example.com:8443"
        with patch.dict(os.environ, {"ALLOWED_ORIGIN_HOSTS": entry}):
            self.assertNotEqual(
                self._post("https://proxy.example.com:8443").status_code, 403
            )
            # 协议不同即不同来源，不能因为主机名相同就放行。
            self.assertEqual(
                self._post("http://proxy.example.com:8443").status_code, 403
            )

    def test_multi_valued_or_whitespace_origin_is_rejected(self):
        # 手工构造的多值 / 畸形 Origin 无法归属到单个页面，一律按跨站处理。
        self.assertEqual(
            self._post("http://localhost:5000, http://evil.example").status_code, 403
        )
        self.assertEqual(self._post("http://localhost:5000 evil").status_code, 403)

    def test_dns_rebinding_domain_is_rejected_when_host_is_wildcard(self):
        # 攻击页 origin 与 Host 同为域名（DNS 重绑定到 127.0.0.1）时不得放行。
        with patch.object(app_module, "HOST", "0.0.0.0"):
            response = self._post("http://evil.example:5000", host="evil.example:5000")
        self.assertEqual(response.status_code, 403)

    def test_lan_ip_origin_is_allowed_when_host_is_wildcard(self):
        # 通配监听时，直接用局域网 IP 访问（IP 字面量）仍应可用。
        with patch.object(app_module, "HOST", "0.0.0.0"):
            response = self._post("http://192.168.1.10:5000", host="192.168.1.10:5000")
        self.assertNotEqual(response.status_code, 403)

    def test_read_only_request_is_not_blocked(self):
        self.assertEqual(self.client.get("/healthz").status_code, 200)


class TrustedPortTests(unittest.TestCase):
    """回归：收紧 Origin 后，端口映射 / TLS 反代 / IP 字面量访问不能被误杀。

    修复前可信端口只取 ``SERVER_PORT``，于是 ``-p 8080:5000``（浏览器来源
    ``:8080``）、TLS 反代（来源走 ``443``）与直接按 IP 访问全部 403 —— 页面
    静态资源能加载，但所有 ``/api/*`` 写请求被拒。
    """

    def setUp(self):
        app_module.app.config.update(TESTING=True)
        self.client = app_module.app.test_client()

    def tearDown(self):
        app_module._RATE_LIMITER.reset()

    def _post(self, origin, host):
        app_module._RATE_LIMITER.reset()
        return self.client.post(
            "/api/summarize",
            json={"text_to_summarize": "端口载荷"},
            headers={"Origin": origin, "Host": host},
        )

    def test_port_mapping_origin_is_allowed(self):
        # docker -p 8080:5000：浏览器来源是 :8080，容器内 PORT 仍是 5000。
        response = self._post("http://127.0.0.1:8080", "127.0.0.1:8080")
        self.assertNotEqual(response.status_code, 403)

    def test_tls_reverse_proxy_origin_is_allowed(self):
        # 反代在 443 终止 TLS：来源是 https://host（缺省端口 443），Host 可能带也可能不带端口。
        with patch.dict(os.environ, {"ALLOWED_ORIGIN_HOSTS": "stt.example.com"}):
            for host in ("stt.example.com", "stt.example.com:443"):
                with self.subTest(host=host):
                    response = self._post("https://stt.example.com", host)
                    self.assertNotEqual(response.status_code, 403)

    def test_ip_literal_host_port_is_allowed(self):
        # 通配监听下直接用局域网 IP + 映射端口访问。
        with patch.object(app_module, "HOST", "0.0.0.0"):
            response = self._post("http://192.168.1.10:8080", "192.168.1.10:8080")
        self.assertNotEqual(response.status_code, 403)

    def test_request_host_port_does_not_widen_untrusted_hosts(self):
        # Host 端口只在主机名已可信时才进入白名单，否则伪造 Host 就能绕过守卫。
        with patch.object(app_module, "HOST", "0.0.0.0"):
            response = self._post("http://evil.example:8080", "evil.example:8080")
        self.assertEqual(response.status_code, 403)

    def test_loopback_default_ports_are_trusted(self):
        # 回环额外信任 80/443，避免本机反代场景被误杀。
        self.assertNotEqual(
            self._post("http://localhost", "localhost").status_code, 403
        )
        self.assertNotEqual(
            self._post("https://127.0.0.1", "127.0.0.1").status_code, 403
        )
