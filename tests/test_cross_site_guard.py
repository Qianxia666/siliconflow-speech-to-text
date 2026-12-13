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
        self.assertIn("跨站", response.get_json()["error"])

    def test_null_origin_is_rejected(self):
        # Origin: null = file:// 或沙箱 iframe，无法归属到受信页面。
        self.assertEqual(self._post("null").status_code, 403)

    def test_loopback_origin_still_reaches_view(self):
        # 只要不是 403 就说明过了守卫；未配置上游 Key 时视图返回 503。
        self.assertNotEqual(self._post("http://localhost:5000").status_code, 403)

    def test_missing_origin_is_not_cross_site(self):
        # curl / 本地脚本不带 Origin，必须继续可用。
        self.assertNotEqual(self._post().status_code, 403)

    def test_allowed_origin_hosts_env_is_honoured(self):
        with patch.dict(os.environ, {"ALLOWED_ORIGIN_HOSTS": "stt.example.com"}):
            self.assertNotEqual(self._post("https://stt.example.com").status_code, 403)

    def test_dns_rebinding_domain_is_rejected_when_host_is_wildcard(self):
        # 攻击页 origin 与 Host 同为域名（DNS 重绑定到 127.0.0.1）时不得放行。
        with patch.object(app_module, "HOST", "0.0.0.0"):
            response = self._post("http://evil.example:5000", host="evil.example:5000")
        self.assertEqual(response.status_code, 403)

    def test_lan_ip_origin_is_allowed_when_host_is_wildcard(self):
        # 通配监听时，直接用局域网 IP 访问（IP 字面量）仍应可用。
        with patch.object(app_module, "HOST", "0.0.0.0"):
            response = self._post(
                "http://192.168.1.10:5000", host="192.168.1.10:5000"
            )
        self.assertNotEqual(response.status_code, 403)

    def test_read_only_request_is_not_blocked(self):
        self.assertEqual(self.client.get("/healthz").status_code, 200)
