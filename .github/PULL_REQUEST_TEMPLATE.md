# 合并请求说明

感谢提交 PR。本项目是单文件 Flask 服务（`app.py`）+ 原生前端（`templates/`、`static/`），定位是自托管的个人转录工具。合并标准见 [CONTRIBUTING.md](../CONTRIBUTING.md) 与 [SECURITY.md](../SECURITY.md)。请先补全下面内容，再请求 review。

## 变更类型

- [ ] 缺陷修复（不夹带格式化或重命名）
- [ ] 新功能（转录 / 校准 / 摘要 / 学术笔记 / OpenAI 兼容接口）
- [ ] 配置项或默认值调整
- [ ] 长文本分块、并发或重试逻辑调整
- [ ] 前端交互（`templates/index.html`、`static/script.js`、`static/style.css`）
- [ ] 测试、文档、CI 或依赖维护

## 关联 Issue

Closes #

## 变更说明

**问题现象**

<!-- 改之前会发生什么，用户看到的是什么。 -->

**原因**

<!-- 为什么会出现这个问题，指到具体的函数 / 路由 / 模板行号。 -->

**改法**

<!-- 关键改动与取舍。动到了鉴权、令牌校验、路径校验、限流或前端状态机时，单独说明旧行为与新行为。 -->

## 自测命令与结果

在仓库根目录执行，把真实输出贴进来，不要写「已测试」：

```text
$ python -m compileall -q app.py tests

$ python -m unittest discover -v
Ran <N> tests in <t>s

OK

$ node --test tests/frontend.test.mjs
# pass 4

$ ruff check .
All checks passed!

$ ruff format --check .
<N> files already formatted
```

## 检查清单

- [ ] `python -m unittest discover -v` 全部通过，输出已贴在上方
- [ ] `node --test tests/frontend.test.mjs` 全部通过（改了前端逻辑时必须跑）
- [ ] `python -m compileall -q app.py tests` 通过
- [ ] `ruff check .` 输出 `All checks passed!`（口径见 `ruff.toml`）
- [ ] `ruff format --check .` 输出 `<N> files already formatted`——这是 CI lint job 的全仓门禁，整个仓库都必须干净，本 PR 不例外
- [ ] 改了转录 / 校准 / 摘要流程时，附上「上传 → 进度 → 完成 / 失败重试」的手测步骤与结果
- [ ] 前端改动覆盖 loading / empty / error 三态，键盘可达、焦点可见，暗色模式下无白底黑字
- [ ] 改了环境变量或默认值时，同步更新 `app.py` 默认值、`.env.example` 与 `README.md` 的配置说明
- [ ] 改了接口响应字段时，同步更新 `README.md` 的 API 章节

## 行为变更与测试覆盖

- [ ] 新增或修改了接口、错误语义、限流行为时，已在 `tests/test_app.py` 或 `tests/test_rate_limit.py` 增加对应用例
- [ ] 涉及前端逻辑时，已在 `tests/frontend.test.mjs` 增加对应用例
- [ ] 涉及分块 / 并发 / 重试时，已说明 `CHUNK_TARGET_SIZE`、`CHUNK_PROCESSING_THRESHOLD`、`MAX_CONCURRENT_WORKERS`、`RETRY_ATTEMPTS` 的影响

## 安全清单

- [ ] 没有提交 `.env`、真实 API Key、音频样本或其他隐私数据（`.gitignore` 已覆盖 `.env`、`.venv/`、`*.log`，提交前仍请自查）
- [ ] 没有降低安全默认值：`RATE_LIMIT_PER_MINUTE` 默认仍为 `60`，未默认信任 `X-Forwarded-For`
- [ ] 新增 `/v1/*` 路由仍受 `API_ACCESS_TOKEN` 保护，token 比较仍使用 `hmac.compare_digest`
- [ ] 新增输出到页面的文本仍经过转义，没有引入 `|safe` 或 `innerHTML` 拼接
- [ ] 错误结构未被破坏：`/api/*` 返回 `{"error": "..."}`，`/v1/*` 返回 OpenAI 风格 `{"error": {"message": ..., "type": ...}}`
- [ ] 若修复的是安全问题，已按 `SECURITY.md` 走私有 Advisory，没有在公开 PR 描述里给出可直接利用的载荷

## 文档与依赖

- [ ] 新增或修改环境变量时，已同步 `README.md` 的「配置说明」与 `.env.example`
- [ ] 变更对外可见时，已在 `CHANGELOG.md` 的 `[Unreleased]` 下补条目
- [ ] 没有把 `requirements-dev.txt` 里的测试依赖装进生产镜像
- [ ] 保留了 MIT 许可与上游来源 / 致谢说明（不修改 `LICENSE`）

## 补充说明

<!-- 兼容性影响、回滚方式、需要维护者手动做的事写在这里。 -->
