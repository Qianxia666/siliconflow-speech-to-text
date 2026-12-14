# 更新日志

本项目的所有重要变更都会记录在此文件。格式遵循
[Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### Added

- 新增按客户端地址的请求限流 `RATE_LIMIT_PER_MINUTE`（默认 60 次/分钟，`0` 表示关闭），
  覆盖 `/api/*` 与 `/v1/*`，超限返回 `429` 与 `Retry-After`。
- 新增 `SECURITY.md`（安全模型与漏洞报告流程）与 `CONTRIBUTING.md`（本地开发与提交约定）。
- 页面主区域补充 `data-testid="workspace"` 契约属性，便于自动化测试稳定定位。

### Changed

- 页面标题契约以模板 `声稿 · 音频转录台` 为准，`tests/test_app.py` 断言与 `templates/index.html` 对齐。

### Fixed

- `/api/*` 跨站守卫不再信任任意 `request.host`（DNS rebinding 页面可用域名同时伪造 Origin 与 Host）；改为只信任回环、`HOST`、`ALLOWED_ORIGIN_HOSTS`，以及通配监听下的 IP 字面量请求主机。
- `Dockerfile` 内置 `HOST=0.0.0.0`，修复 `docker run -p 5000:5000` 无法连接容器的问题（`app.py` 默认绑定回环）。
- 默认监听地址改为 `127.0.0.1`，避免无鉴权的 `/api/*` 在未显式配置时暴露到局域网；`HOST` 空白时也安全回落到回环地址。显式使用 `0.0.0.0`、`::` 或 `*` 时，启动横幅会提示所有网卡监听风险。实现位于 `_normalize_listen_host` 与 `HOST` 的兜底赋值、`_log_startup_configuration` 的通配地址分支；回归覆盖位于 `tests/test_startup_host.py`。
- 修复限流键注册表可能无界增长的问题（`RateLimiter.max_keys` + `_prune`）。
- 修复仓库 URL 校验测试误扫 `.venv` 等目录导致的误报。
- 修复 `CODE_OF_CONDUCT.md:47` 报告渠道链接指向账号主页（而非仓库）导致
  `test_only_qianxia666_github_repository_is_referenced` 失败的问题，改为指向仓库地址。
- 修复 skip-link 焦点环被视口裁切（**U-9b**，`static/style.css:102-112`）：聚焦态 `top`/`left`
  由 `0` 改为 `4px`（`:108`/`:109`），环外沿 = 4 − 2(offset) − 2(环宽) = 0，四边全部回到视口内；
  同时 `static/style.css:99` 的 `transition` 扩容为 `transform, top, left`，blur 首帧位移由
  `4px/4px` 降为 `0/0`（375×812 / 768×1024 / 1440×900 三档实测一致）。
- 修复状态提示出现/消失时推动正文与页脚（**D6**，`static/style.css:676-686`、
  `templates/index.html:161-163`）：新增 `.status-slot` 槽位，高度锁定为固定两行
  `--status-lines: 2`（`:677`）→ `calc(2 * 1.6 * 12.5px + 18px + 1px)`（`:678`）= `59px`
  （`:683` `height` / `:684` `min-height` / `:685` `overflow: hidden`），文案本身再由
  `-webkit-line-clamp: 2`（`:663`）截断。三档视口 × 5 场景（空 → 单行 → 真实最长 → 注入超长
  → 清空）实测：槽位高恒 `59px`、`.canvas` 顶部位移 `d_canvas_top = 0.0` 全量成立
  （`canvasTop` 依次 `839.3` / `569` / `219`）；注入 6 行（375）与 3 行（768）文案被裁到 2 行
  （`clipped=true`），1440 恰好 2 行未触发裁切（`clipped=false`）；三档 `hPageOverflow=false`
  （无页面级横向溢出）；axe 4.14.1 同轮三档 `violations=[]`（`passes` 42/43/42，
  `color-contrast` 仍为 `incomplete`，未判定即不计通过）。证据：本轮实测记录。

### Verified

- `python -m unittest discover -s tests` → **65 tests OK**
- `node --test tests/frontend.test.mjs` → **4 tests / 4 pass / 0 fail**；`node --check static/script.js` 通过
- `templates/index.html` 标签平衡：`<div>` 16 / `</div>` 16（delta 0）
- `grep -c 未修复 findings/*.md` → 四份台账均为 `0`
- `ruff check .` → **All checks passed!**（全仓库 0 违规；`tools/browser_walkthrough.py:21`
  的 `F401`（`import urllib.request` 未使用）已删除该冗余导入，`py_compile` 复核通过）
- `pip-audit -r requirements.txt` / `pip-audit -r requirements-dev.txt` →
  `No known vulnerabilities found`

### Accessibility

- `--dim` 文本色由 `#656c75` 提升至 `#888f98`，在 `--panel-2` 背景上的对比度由 2.83:1 提升至 4.61:1，
  满足 WCAG 2.1 AA 正文 4.5:1；同时将 `--muted` 提亮至 `#9ca2aa` 以保持四级视觉层次。
- 新增统一的 `:focus-visible` 焦点环，覆盖按钮、链接、输入框与 `[tabindex]` 元素。
- 上传区新增 `.dropzone:focus-within` 焦点指示，修复 `#audioFile` 为 `visually-hidden` 时
  键盘用户看不到焦点的问题。
- 新增 `prefers-reduced-motion: reduce` 规则，关闭过渡与动画。
- 状态区改为按严重度动态切换活区强度（**D7**，`static/script.js:104`、`:109-127`）：
  错误走 `aria-live="assertive"`，成功/进行中走 `polite`（`STATUS_LIVE_LEVEL`）；`aria-invalid`
  只挂在触发错误的那一个控件上，其余自动摘除（`markInvalidControl`）。7 态实测：`idle` /
  `recovered_after_file` 回落 `polite` 且 `hidden=true`，`error_audiofile` / `error_submit` /
  `error_summary` 为 `assertive`，`success_transcribe` / `recovered_after_summary` 为 `polite`；
  axe（4.14.1，wcag2a/2aa/21a/21aa/best-practice）3 档视口 × 3 态共 9 次扫描 **violations = 0**。
