# 贡献指南

感谢你愿意改进这个项目。请先阅读 [SECURITY.md](SECURITY.md) 了解安全模型，
不要在公开 issue 中披露未修复的漏洞。

## 本地开发

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
```

本项目不读取 `.env` 文件，所有配置通过环境变量注入，变量清单见
[.env.example](.env.example) 与 `README.md` 的「配置说明」。

## 提交前必须通过

```bash
.venv/bin/python -m unittest discover -s tests   # 期望：全部通过
.venv/bin/ruff check .                           # 期望：All checks passed!
.venv/bin/ruff format --check .                  # 期望：already formatted
.venv/bin/pip-audit -r requirements.txt          # 期望：No known vulnerabilities found
```

## 提交约定

- **一次只改一个逻辑单元**：缺陷修复不要和格式化、重命名混在同一个提交里。
- **行为变更必须带测试**：新增接口或修改错误语义时，在 `tests/` 增加覆盖该行为的用例。
- **错误信息保持两种形状**：`/api/*` 返回 `{"error": "..."}`，`/v1/*` 返回
  `{"error": {"message": ..., "type": ...}}`，与 OpenAI 兼容。
- **不要提交 `.env`、密钥、音频样本**；`.gitignore` 已覆盖，但仍请在提交前检查。
- **不要降低安全默认值**：例如把 `RATE_LIMIT_PER_MINUTE` 默认改成 `0`，或默认信任
  `X-Forwarded-For`。

## 报告问题

- 功能缺陷：附最小复现步骤、期望行为与实际行为、`python -m unittest` 输出。
- 需求建议：说明使用场景（会议记录 / 讲座整理 / 快速出稿）与期望的配置项。
