<p align="right"><a href="#简体中文">简体中文</a> | <a href="#english">English</a></p>

# siliconflow-speech-to-text

> 声稿 · 音频转录台 —— 自托管的 Web 语音转文字服务：上传音频得到逐字稿，可选用文本校准、摘要与结构化笔记，并对外提供 OpenAI 兼容的 `/v1` 接口。

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/docker-supported-blue.svg)](Dockerfile)
[![CI](https://img.shields.io/github/actions/workflow/status/Qianxia666/siliconflow-speech-to-text/ci.yml?label=CI)](https://github.com/Qianxia666/siliconflow-speech-to-text)

<a id="简体中文"></a>

## 简体中文

### 项目简介

`app.py` 是一个单文件 Flask 应用，由 waitress 提供服务：它把浏览器上传的音频原样转发给任意兼容 OpenAI 的语音识别接口，再把识别文本交给可选的 LLM 做校准、摘要或结构化笔记。前端是原生 HTML/CSS/JavaScript，没有构建步骤；Docker 镜像以非 root 用户运行。

项目定位是**自托管的个人工具**，不是多租户服务：Web 页面与 `/api/*` 没有登录鉴权，默认只监听 `127.0.0.1`，对外暴露请自行置于反向代理与访问控制之后（见 [SECURITY.md](SECURITY.md)）。

### 核心特性

- **语音转录** — 调用 `S2T_API_URL`（默认 SiliconFlow，`FunAudioLLM/SenseVoiceSmall`）；未配置 `S2T_API_KEY` 时转录返回 `503`。
- **文本校准** — 专用提示词消除停顿、重复、语气词并修正错别字；失败或超限时回退原始转录并在消息中说明原因。
- **Map-Reduce 摘要** — 先并发逐块提取要点（temperature 0.1），再分层归并（temperature 0.2），每层请求不超过 `CHUNK_TARGET_SIZE`。
- **结构化笔记** — 三阶段提示词（草稿 → 自我审查 → 终稿，temperature 0.2）；多块时按归并提示词逐层合并。
- **长文本分块** — 超过 `CHUNK_PROCESSING_THRESHOLD` 的文本按句末标点、换行或空白切分，不丢字符；前一块最后一句作为下一块的上下文。
- **分功能模型** — `CALIBRATION_MODEL` / `SUMMARY_MODEL` / `NOTES_MODEL` 可分别指定，未设置时继承 `OPT_MODEL`。
- **OpenAI 兼容接口** — 提供 `s2t-calibrated`、`s2t-summarized` 两个模型与 `json` / `text` / `verbose_json` 三种响应格式，Bearer Token 使用常量时间比较。
- **默认收紧的暴露面** — 默认只绑回环地址；`/api/*` 按 Origin 白名单拦截浏览器跨站写请求；`/api/*` 与 `/v1/*` 内置按客户端地址的滑动窗口限流。
- **零构建前端** — `templates/index.html` + `static/` 原生实现，支持拖放上传、原文/摘要/笔记三个视图与一键复制。

### 工作原理

```mermaid
flowchart TD
    U["浏览器选择音频 accept=audio/*"] --> A["POST /api/transcribe 或 /v1/audio/transcriptions"]
    A --> G{"前置检查：限流 Origin 白名单 Bearer"}
    G -->|拒绝| R1["403 / 429 / 401 / 503"]
    G -->|通过| V{"文件非空且不超过 MAX_UPLOAD_MB"}
    V -->|否| R2["400 / 413"]
    V -->|是| S["POST S2T_API_URL 转发音频"]
    S --> W{"2xx 且返回非空 text"}
    W -->|否| X["按 RETRY_ATTEMPTS 重试：Retry-After 优先，否则指数退避"]
    X --> S
    X -->|重试耗尽| R3["502 / 504"]
    W -->|是| T["原始转录文本"]
    T --> C{"OPT 已配置且文本不超过 CHUNK_PROCESSING_THRESHOLD"}
    C -->|短文本| C1["单次校准"]
    C -->|长文本| C2["分块 + 前块末句上下文 + 并发校准"]
    C -->|未配置或超过 MAX_TEXT_CHARS| C3["跳过校准"]
    C1 --> O["transcription / text"]
    C2 --> O
    C3 --> O
    O --> M{"模型为 s2t-summarized"}
    M -->|是| M1["摘要：Map 提取要点 → 分层 Reduce"]
    M1 --> F["返回摘要；摘要失败返回 502/503，仅校准降级时附 x_warning"]
    M -->|否| F2["返回文本；校准未执行时按原因附 x_warning"]
```

- 服务端**不做音频转码或音频分片**：上传文件按原样以 multipart 转发，`model` 字段取 `S2T_MODEL`；能识别哪些容器格式由上游决定。
- 上游超时（`API_TIMEOUT_SECONDS`）记为 `504`；`408/425/429/500/502/503/504` 等可重试状态码的总尝试次数为 `RETRY_ATTEMPTS`（含首次）：优先遵循上游 `Retry-After`（秒数或 HTTP-date），没有该头时按 `RETRY_BACKOFF_SECONDS` 指数退避并加抖动，两条路径都封顶 60 秒（`nan`/`inf` 这类非法值直接忽略），可 seek 的上传流会回到起始位置再试。
- 上游响应体以流式读取，超过 20 MB 立即中断并返回 `502`，避免单个巨型响应吃光进程内存。
- 校准分块切分依据 `。！？；;!?\n` 与空白，目标长度 `CHUNK_TARGET_SIZE`；任一块失败则整体回退原始文本，避免输出残缺内容。
- 摘要/笔记的 Reduce 阶段按需逐层合并（最多 `MAX_REDUCE_LEVELS` = 8 层），上游返回空白内容会被判为失败而不是当成结果。
- `/api/*` 的业务错误（含文本超限的 `413`）返回扁平 `{"error": "..."}`，框架层错误（限流、跨站拦截、请求体超限的 `413`/`404`/`405`/`500`）返回嵌套 `{"error": {"message", "type", "code"}}`；`/v1/*` 一律返回 OpenAI 风格的嵌套结构。

### 快速开始

#### Docker 部署（推荐）

```bash
git clone https://github.com/Qianxia666/siliconflow-speech-to-text
cd siliconflow-speech-to-text
cp .env.example .env
# 编辑 .env，至少填写 S2T_API_KEY
docker build -t speech-to-text .
docker run -d --name speech-to-text --env-file .env -p 127.0.0.1:5000:5000 speech-to-text
```

- 镜像内已设 `HOST=0.0.0.0`（`app.py` 默认绑 `127.0.0.1`，不改则 `-p` 转发不到容器）；**不要在 `.env` 里把 `HOST` 改回 `127.0.0.1`**，否则容器端口不可达。
- `-p` 冒号前是宿主机地址与端口，冒号后是容器端口（默认 `PORT=5000`）。只想本机访问就保持 `127.0.0.1:5000:5000`；需要局域网访问时改为 `-p 5000:5000`，并自行承担 `/api/*` 无鉴权的风险。
- 端口冲突时换宿主机端口：`-p 8080:5000`，访问 `http://127.0.0.1:8080/`；浏览器来源是 `:8080`，可信主机默认按请求 `Host` 头里的端口放行，无需额外配置 `ALLOWED_ORIGIN_HOSTS`。
- 镜像以非 root 用户 `appuser` 运行，`HEALTHCHECK` 每 30 秒请求一次 `/healthz`（使用容器内 `PORT`）。

常用管理命令：

| 操作 | 命令 |
| --- | --- |
| 查看状态 | `docker ps` |
| 跟踪日志 | `docker logs -f speech-to-text` |
| 停止 / 再次启动 | `docker stop speech-to-text` / `docker start speech-to-text` |
| 修改 `.env` 后生效 | `docker rm -f speech-to-text`，再重新 `docker run` |
| 更新代码后重新部署 | `git pull` → `docker build -t speech-to-text .` → 删除旧容器并重新 `docker run` |

<details>
<summary>可选：自行创建 docker-compose.yml（仓库不提供该文件）</summary>

```yaml
services:
  speech-to-text:
    build: .
    container_name: speech-to-text
    env_file:
      - .env
    ports:
      - "127.0.0.1:5000:5000"
    restart: unless-stopped
```

```bash
docker compose up -d --build
docker compose logs -f
docker compose down
```

</details>

#### 本地运行

需要 Python 3.11+（代码使用标准库 `logging.getLevelNamesMapping`，该接口在 3.11 引入；Docker 镜像基于 `python:3.13-slim`，CI 使用 3.11）。

```bash
git clone https://github.com/Qianxia666/siliconflow-speech-to-text
cd siliconflow-speech-to-text
python3 -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
export S2T_API_KEY="sk-..."        # Windows PowerShell: $env:S2T_API_KEY = "sk-..."
python app.py
```

启动横幅会打印实际监听地址：

```text
服务器正在启动，监听 http://127.0.0.1:5000
```

应用**不读取 `.env` 文件**（没有 python-dotenv），本地运行只认进程环境变量；`.env` 仅用于 `docker run --env-file`。换端口用 `PORT=8080 python app.py`。

#### 验证安装

```bash
curl -s http://127.0.0.1:5000/healthz
```

```json
{
  "status": "ok",
  "s2t_configured": true,
  "optimization_configured": true,
  "calibration_configured": true,
  "summary_configured": true,
  "notes_configured": true,
  "max_upload_mb": 100,
  "max_text_chars": 250000
}
```

只配置 `S2T_API_KEY` 时 `optimization_configured` 及后三项为 `false`，转录仍然可用。浏览器打开 `http://127.0.0.1:5000/` 应看到「声稿 · 音频转录台」页面，左侧「处理能力」显示四项服务的可用状态。

### 配置项

全部通过环境变量注入；整数型变量非法或越界时会记录警告并回退默认值。

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `S2T_API_URL` | `https://api.siliconflow.cn/v1/audio/transcriptions` | 兼容 OpenAI 的语音识别端点，必须是 `http(s)` URL |
| `S2T_API_KEY` | 空 | 转录服务密钥；缺失时转录返回 `503` |
| `S2T_MODEL` | `FunAudioLLM/SenseVoiceSmall` | 转发给上游的 `model` 字段 |
| `OPT_API_URL` | `https://api.openai.com/v1/chat/completions` | 兼容 OpenAI 的对话端点 |
| `OPT_API_KEY` | 空 | 文本处理密钥；缺失时跳过校准，摘要/笔记返回 `503` |
| `OPT_MODEL` | 空 | 默认文本处理模型；不设置且未配置专用模型时文本处理不可用 |
| `CALIBRATION_MODEL` | 继承 `OPT_MODEL` | 校准专用模型 |
| `SUMMARY_MODEL` | 继承 `OPT_MODEL` | 摘要专用模型 |
| `NOTES_MODEL` | 继承 `OPT_MODEL` | 笔记专用模型 |
| `API_ACCESS_TOKEN` | 空 | `/v1/*` 的 Bearer Token；未设置时 `/v1/*` 一律 `503` |
| `HOST` | `127.0.0.1` | 监听地址；Dockerfile 内固定为 `0.0.0.0`。`0.0.0.0`/`::`/`*` 会在启动时告警；`[::]` 这类方括号写法会自动去括号 |
| `PORT` | `5000` | 监听端口，范围 `1`–`65535` |
| `SERVER_THREADS` | `8` | waitress 工作线程数，范围 `1`–`64`；默认值放宽到 8，慢请求不再占满 4 个线程 |
| `SERVER_CHANNEL_TIMEOUT` | `300` | waitress 单连接超时（秒），范围 `30`–`3600`，用于回收挂住的长连接 |
| `SERVER_CONNECTION_LIMIT` | `100` | waitress 并发连接上限，范围 `1`–`10000` |
| `ALLOWED_ORIGIN_HOSTS` | 空 | 额外允许调用 `/api/*` 的浏览器来源，逗号分隔；可写 `example.com`（信任 `80`/`443` 与 `PORT`）、`example.com:8443`（固定端口，`http` 与 `https` 都放行）或 `https://example.com:8443`（精确匹配协议 + 主机 + 端口） |
| `MAX_UPLOAD_MB` | `100` | 单个音频上限（MB），范围 `1`–`1024`；Flask `MAX_CONTENT_LENGTH` 为「该值 + 1 MiB 表单余量」，waitress `max_request_body_size` 取其 2 倍只作兜底 |
| `MAX_TEXT_CHARS` | `250000` | 单次文本处理上限，范围 `1000`–`5000000` |
| `RATE_LIMIT_PER_MINUTE` | `60` | 每客户端地址每分钟 `/api/*` 与 `/v1/*` 请求数，范围 `0`–`100000`，`0` 关闭限流 |
| `TRUST_PROXY` | `0` | 信任的反向代理层数，范围 `0`–`8`；`0` 时忽略 `X-Forwarded-For`，只用 TCP 对端地址 |
| `API_TIMEOUT_SECONDS` | `300` | 上游请求超时（秒），范围 `5`–`1800` |
| `RETRY_ATTEMPTS` | `3` | 上游总尝试次数（含首次），范围 `1`–`10` |
| `RETRY_BACKOFF_SECONDS` | `2` | 指数退避基数（秒），范围 `1`–`60`；第 n 次失败后等待 `该值 × 2ⁿ⁻¹ + 抖动`（首次重试只等基数），上游给 `Retry-After` 时优先按它等待，两条路径均封顶 60 秒 |
| `CHUNK_TARGET_SIZE` | `5000` | 长文本分块目标长度，范围 `500`–`50000` |
| `CHUNK_PROCESSING_THRESHOLD` | `5500` | 超过该长度才分块处理，范围 `500`–`50000`，且不小于 `CHUNK_TARGET_SIZE` |
| `MAX_CONCURRENT_WORKERS` | `3` | 分块并发线程数，范围 `1`–`16` |
| `LOG_LEVEL` | `INFO` | 日志级别；非法值回退 `INFO` |

`OPT_API_URL` 使用 OpenAI 官方端点时必须显式设置 `OPT_MODEL`（官方接口没有默认模型）。

### 使用指南

#### Web UI

1. 拖入或点击选择音频（页面提示 MP3 · WAV · M4A · FLAC，实际可解码格式由上游决定；`accept="audio/*"` 不限制扩展名）。
2. 前端先按 `MAX_UPLOAD_MB` 校验大小，再 `POST /api/transcribe`（字段名 `audio_file`）；转录期间按钮与文件输入禁用。
3. 结果区可在「原文 / 摘要 / 笔记」之间切换，`复制` 按钮写入剪贴板；未配置的能力对应按钮置灰。
4. 可对当前原文重新校准、重新生成摘要或笔记；结果不会被自动重算。

#### OpenAI 兼容接口

设置服务端 `API_ACCESS_TOKEN` 后即可作为 OpenAI 音频转录端点使用：

```bash
curl http://127.0.0.1:5000/v1/audio/transcriptions \
  -H "Authorization: Bearer $API_ACCESS_TOKEN" \
  -F "file=@meeting.m4a" \
  -F "model=s2t-calibrated" \
  -F "response_format=json"
```

```json
{"text": "校准后的文本"}
```

- Base URL：`http://<host>:5000/v1`，API Key 填 `API_ACCESS_TOKEN` 的值，模型填 `s2t-calibrated` 或 `s2t-summarized`。
- 仅读取 `file`、`model`、`response_format` 三个表单字段，其余 OpenAI 参数（`language`、`prompt`、`temperature` 等）会被忽略。
- `response_format=text` 返回纯文本；`verbose_json` 额外附带 `task`（透传上游给出的任务类型，缺省为 `transcribe`）、`language`（上游未给则为 `unknown`）、`segments`（上游未给则为 `[]`；摘要模式 `s2t-summarized` 下恒为 `[]`，此时 `duration`/`language` 仍描述原始音轨），`duration` 仅在上游返回数值时出现，服务不会伪造时间轴。
- 校准未执行但仍有可用文本时（`s2t-calibrated`），`x_warning.code` 按原因区分：`calibration_skipped`（文本超过 `MAX_TEXT_CHARS` 主动跳过）、`calibration_not_configured`（缺少 API Key / URL / 模型）、`calibration_failed`（上游调用失败）。`response_format=text` 没有 JSON body，同样的 `code` 放在 `X-Warning-Code` 响应头。
- `s2t-summarized` 摘要有输出但校准降级时，`json` / `verbose_json` 仍返回 `200` 并附 `x_warning`，`code` 为对应的 `calibration_skipped_in_summary_workflow`、`calibration_not_configured_in_summary_workflow` 或 `calibration_failed_in_summary_workflow`。
- 摘要完全失败时直接返回 OpenAI 风格错误：`502`/`503` 的 `code` 为 `summarization_failed`，输入过长导致的 `413` 为 `invalid_request_error` + `text_too_large`；`response_format=text` 同样返回该错误 JSON。

### API

| 方法 | 路径 | 鉴权 | 说明 |
| --- | --- | --- | --- |
| `GET` | `/` | — | Web 界面（注入上传/文本上限与能力状态） |
| `GET` | `/healthz` | — | 服务状态、各能力配置状态、`max_upload_mb`、`max_text_chars` |
| `GET` | `/style.css`、`/script.js`、`/favicon.svg` | — | 旧静态路径别名（现资源在 `/static/`） |
| `POST` | `/api/transcribe` | Origin 白名单 | `multipart/form-data`，字段 `audio_file`；返回 `transcription`、`raw_transcription`、`calibration_message`、`is_calibrated` |
| `POST` | `/api/recalibrate` | Origin 白名单 | JSON `{"raw_transcription": "..."}`；返回校准文本与状态 |
| `POST` | `/api/summarize` | Origin 白名单 | JSON `{"text_to_summarize": "..."}`；返回 `{"summary": "..."}` |
| `POST` | `/api/generatenote` | Origin 白名单 | JSON `{"text_to_process": "..."}`；返回 `{"status": "success", "notes": "..."}` |
| `GET` | `/v1/models` | Bearer | 列出 `s2t-calibrated`、`s2t-summarized` |
| `POST` | `/v1/audio/transcriptions` | Bearer | 字段 `file`（必填）、`model`（必填）、`response_format`（`json`/`text`/`verbose_json`） |

`/api/*` 没有 Token 鉴权，只在 `POST/PUT/PATCH/DELETE` 时校验 `Origin`；`/healthz` 既不限流也不校验来源，`/v1/*` 的所有方法（含 `GET /v1/models`）都要求 Bearer。`/api/*` 与 `/v1/*` 的未知路径分别返回 JSON 格式的 `404`、`405` 与 `500`。

### 安全设计

- **默认回环监听** — `HOST` 缺省 `127.0.0.1`；显式使用 `0.0.0.0`/`::`/`*` 时启动横幅提示局域网可访问。空白 `HOST` 也会回落到回环。
- **`/api/*` 跨站防护** — 对写请求按**完整来源**（协议 + 主机 + 端口，缺省端口按 `80`/`443`）校验 `Origin`：回环（`127.0.0.1`、`localhost`、`::1`）、`HOST` 的值按实际 `PORT` 比对，`ALLOWED_ORIGIN_HOSTS` 中的条目按主机（`80`/`443`/`PORT`）或完整来源精确比对；可信主机还额外信任**请求 `Host` 头里的端口**（`-p 8080:5000` 的 `:8080`、TLS 反代终止的 `:443`），但主机名本身必须已在可信集内，且回环本就信任 `80`/`443`。通配监听时只额外信任 IP 字面量的请求主机，避免 DNS 重绑定页面通过伪造 `Origin` 与 `Host` 绕过。`Origin: null`、含逗号或空白字符的畸形 `Origin` 一律视为跨站，返回 `403`。
- **`/v1/*` 鉴权** — 必须 `Authorization: Bearer <API_ACCESS_TOKEN>`；使用 `hmac.compare_digest` 常量时间比较，格式错误或密钥不符返回 `401`，服务端未配置 Token 返回 `503`。
- **限流** — 进程内滑动窗口（60 秒），按客户端地址计数，超限返回 `429` 与 `Retry-After`；默认只用 TCP 对端地址，只有设置 `TRUST_PROXY=N` 才从 `X-Forwarded-For` 右数第 N 跳取值并校验其为合法 IP。键注册表有上限并按最近命中淘汰，避免键空间无限增长。
- **上传与请求体上限** — `MAX_CONTENT_LENGTH` 为 `MAX_UPLOAD_MB + 1 MiB`，waitress `max_request_body_size` 取其 2 倍只作兜底（相等时 waitress 会抢在 Flask 之前返回 `text/plain` 的 `413`，丢掉 JSON 错误体与安全响应头）；三个 JSON 文本接口在读入正文前按 `MAX_TEXT_CHARS × 12 B + 64 KiB` 预估拒绝超限请求；超限返回 `413`。
- **上游响应上限** — 上游正文以流式读取，累计超过 20 MB 立即断开并返回 `502`，防止单个上游响应耗尽进程内存。
- **密钥脱敏** — 回显上游错误前替换长度 ≥6 的已配置 `S2T_API_KEY`、`OPT_API_KEY`、`API_ACCESS_TOKEN` 与所有 `sk-` 前缀令牌，截断到 200 字符；日志中的上游 URL 去掉 userinfo、查询串与片段。
- **响应头与运行时** — 统一附加 `Content-Security-Policy`、`X-Frame-Options: DENY`、`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`；容器以非 root 用户运行。

### 项目结构

<details>
<summary>展开目录树</summary>

```text
.
├── app.py                     # Flask 应用：路由、鉴权、限流、转录/校准/摘要/笔记编排
├── templates/
│   └── index.html             # 单页 Web 界面模板
├── static/
│   ├── script.js              # 前端交互：上传、视图切换、复制、状态提示
│   ├── style.css              # 样式
│   └── favicon.svg            # 站点图标
├── tests/
│   ├── __init__.py
│   ├── test_app.py            # 路由、校验、分块、重试、响应契约
│   ├── test_rate_limit.py     # 限流行为与注册表上限
│   ├── test_cross_site_guard.py   # /api/* Origin 白名单
│   ├── test_startup_host.py   # HOST 默认值与启动横幅
│   ├── test_a11y_probe_round2.py  # 页面可访问性口径
│   ├── test_docs_consistency_round2.py  # README / PR 模板与仓库一致性
│   ├── test_round7_fixes.py   # 上游读体失败、跨站限流、日志转义、URL 端口、413 文案
│   ├── test_round8_fixes.py   # 上游详情控制字符、JSON 体积估算、/v1 413 文案
│   ├── test_round9_fixes.py   # 摘要 verbose_json 分段、上游元数据类型、日志转义长度
│   ├── test_round10_fixes.py  # verbose_json 保留 duration=0
│   ├── test_round11_fixes.py  # verbose_json 忽略非有限 duration
│   └── frontend.test.mjs      # 前端逻辑测试（node --test）
├── scripts/
│   └── browser_walkthrough.py # 浏览器渲染走查，失败退出码 1
├── tools/
│   └── browser_walkthrough.py # 可访问性只读观测脚本
├── .github/
│   ├── workflows/ci.yml       # CI：unittest / node / ruff / pip-audit
│   ├── ISSUE_TEMPLATE/
│   │   ├── bug_report.yml
│   │   ├── feature_request.yml
│   │   └── config.yml
│   ├── PULL_REQUEST_TEMPLATE.md
│   └── dependabot.yml
├── .dockerignore
├── .env.example               # 环境变量清单（Docker 用）
├── .gitignore
├── CHANGELOG.md
├── CODE_OF_CONDUCT.md
├── CONTRIBUTING.md
├── Dockerfile                 # python:3.13-slim + 非 root + HEALTHCHECK
├── LICENSE
├── README.md
├── requirements-dev.txt
├── requirements.txt
├── ruff.toml
└── SECURITY.md
```

</details>

### 常见问题

**页面能打开，但点「开始转录」报 `403 跨站请求已被拒绝`**

用域名或反向代理访问时，浏览器 `Origin` 是域名而不在信任列表里。把该来源加入 `ALLOWED_ORIGIN_HOSTS`（逗号分隔）后重启服务：`stt.example.com` 放行该主机的 `80`/`443` 与 `PORT`；`stt.example.com:8443` 固定端口但 `http`/`https` 都放行；要锁死协议请写完整来源 `https://stt.example.com:8443`（协议 + 主机 + 端口必须完全一致）。用 `127.0.0.1`、`localhost` 或 IP 直连访问默认可用。

**Docker 容器显示 `Up`，浏览器却连不上**

先确认 `-p` 绑定的是 `127.0.0.1` 还是需要对外；再确认没有在 `.env` 里把 `HOST` 设为 `127.0.0.1`（容器内必须监听 `0.0.0.0`，镜像已内置）。`docker logs speech-to-text` 里的监听地址是最终生效值。

**请求返回 `429`，或反向代理后所有人一起被限流**

`RATE_LIMIT_PER_MINUTE` 默认 60 次/分钟按客户端地址计数。经反向代理后 TCP 对端是代理地址，需在代理层限流；确认代理可信且层数固定时可设 `TRUST_PROXY=N`，否则 `X-Forwarded-For` 会被忽略。

**校准、摘要、笔记按钮是灰的**

`OPT_API_KEY`、`OPT_API_URL`、对应模型三者缺一即为不可用（模型取 `CALIBRATION_MODEL`/`SUMMARY_MODEL`/`NOTES_MODEL`，回落到 `OPT_MODEL`）。打开 `/healthz` 看对应 `*_configured` 字段。

**长音频或长文本会怎样**

音频不分片，整个文件一次转发上游，大小受 `MAX_UPLOAD_MB` 限制；转录文本超过 `CHUNK_PROCESSING_THRESHOLD` 走分块校准，超过 `MAX_TEXT_CHARS` 直接跳过校准，摘要/笔记接口则返回 `413`。

### 贡献与许可

- 缺陷与建议：使用 [Bug 反馈](.github/ISSUE_TEMPLATE/bug_report.yml)、[功能建议](.github/ISSUE_TEMPLATE/feature_request.yml) 模板；PR 按 [PR 模板](.github/PULL_REQUEST_TEMPLATE.md) 填写。
- 安全问题不要开公开 issue，按 [SECURITY.md](SECURITY.md) 私密上报；参与讨论即视为遵守 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。
- 后端是单文件 `app.py`，前端在 `templates/` 与 `static/`，无构建步骤；ruff 规则见 [ruff.toml](ruff.toml)。

提交前跑：

```bash
python -m compileall -q app.py tests
python -m unittest discover -s tests
node --test tests/frontend.test.mjs
ruff check .
ruff format --check .
```

测试中的上游请求全部使用 mock，不联网、不需要密钥。发布记录见 [CHANGELOG.md](CHANGELOG.md)。

本项目使用 [MIT License](LICENSE) © 2025 Qianxia666。

<a id="english"></a>

## English

### Overview

`app.py` is a single-file Flask service, served by waitress, that forwards audio uploaded from the browser to any OpenAI-compatible speech-to-text endpoint, then optionally passes the transcript through an LLM for calibration, summarization, or structured notes. The frontend is plain HTML/CSS/JavaScript with no build step, and the Docker image runs as a non-root user.

It is designed as a **self-hosted personal tool**, not a multi-tenant service: the web page and `/api/*` have no login, the default bind address is `127.0.0.1`, and public exposure should sit behind a reverse proxy with access control (see [SECURITY.md](SECURITY.md)).

### Features

- **Transcription** — calls `S2T_API_URL` (SiliconFlow by default, `FunAudioLLM/SenseVoiceSmall`); returns `503` when `S2T_API_KEY` is missing.
- **Text calibration** — a dedicated prompt removes filler words, stutters and repetitions and fixes homophone errors; on failure or oversized input the raw transcript is returned with an explanatory message.
- **Map-Reduce summaries** — key points are extracted per chunk concurrently (temperature 0.1), then merged hierarchically (temperature 0.2), with every request bounded by `CHUNK_TARGET_SIZE`.
- **Structured notes** — a three-stage prompt (draft, self-review, final revision, temperature 0.2); multiple chunks are merged level by level.
- **Long-text chunking** — text beyond `CHUNK_PROCESSING_THRESHOLD` is split on sentence punctuation, newlines, or whitespace without dropping characters; the last sentence of the previous chunk becomes context for the next.
- **Per-feature models** — `CALIBRATION_MODEL`, `SUMMARY_MODEL`, and `NOTES_MODEL` can be set independently and fall back to `OPT_MODEL`.
- **OpenAI-compatible API** — `s2t-calibrated` and `s2t-summarized` models with `json`, `text`, and `verbose_json` response formats; bearer tokens are compared in constant time.
- **Conservative defaults** — loopback-only binding, an `Origin` allowlist on `/api/*` writes, and an in-process sliding-window rate limit on `/api/*` and `/v1/*`.
- **No-build frontend** — drag-and-drop upload, three result tabs (source, summary, notes), and one-click copy.

### How it works

```mermaid
flowchart TD
    U["Browser picks audio accept=audio/*"] --> A["POST /api/transcribe or /v1/audio/transcriptions"]
    A --> G{"Pre-checks: rate limit Origin allowlist Bearer"}
    G -->|reject| R1["403 / 429 / 401 / 503"]
    G -->|allow| V{"Non-empty and within MAX_UPLOAD_MB"}
    V -->|no| R2["400 / 413"]
    V -->|yes| S["POST S2T_API_URL with the audio file"]
    S --> W{"2xx with non-empty text"}
    W -->|no| X["Retry up to RETRY_ATTEMPTS: Retry-After first, else exponential backoff"]
    X --> S
    X -->|retries exhausted| R3["502 / 504"]
    W -->|yes| T["Raw transcript"]
    T --> C{"OPT configured and text within CHUNK_PROCESSING_THRESHOLD"}
    C -->|short| C1["Single calibration call"]
    C -->|long| C2["Chunk + previous-sentence context + concurrent calibration"]
    C -->|unconfigured or over MAX_TEXT_CHARS| C3["Skip calibration"]
    C1 --> O["transcription / text"]
    C2 --> O
    C3 --> O
    O --> M{"model is s2t-summarized"}
    M -->|yes| M1["Summary: map key points, then hierarchical reduce"]
    M1 --> F["Return summary; summarization failure returns 502/503, x_warning only when calibration degraded"]
    M -->|no| F2["Return text; x_warning names why calibration did not run"]
```

- No audio transcoding or audio segmentation happens server-side: the upload is forwarded as-is in a multipart request with `model=S2T_MODEL`. Which container formats work is decided by the upstream service.
- Upstream timeouts (`API_TIMEOUT_SECONDS`) surface as `504`; retryable statuses (`408/425/429/500/502/503/504`) are attempted at most `RETRY_ATTEMPTS` times in total (the first call included): an upstream `Retry-After` (seconds or HTTP-date) wins, otherwise `RETRY_BACKOFF_SECONDS` grows exponentially with jitter — both paths are capped at 60 s and non-finite values (`nan`/`inf`) are ignored. Seekable upload streams are rewound before each attempt.
- Upstream bodies are streamed and read up to 20 MB; anything larger is aborted and reported as `502` instead of being buffered into memory.
- Calibration splits on `。！？；;!?` plus newlines and whitespace; if any chunk fails, the entire calibration falls back to the raw transcript.
- Reduction merges fragments level by level (at most `MAX_REDUCE_LEVELS` = 8). A blank upstream completion is treated as a failure, never as a result.
- `/api/*` business errors (including the `413` for oversized text) use the flat `{"error": "..."}`; framework-level errors (rate limiting, cross-site rejection, the `413` for an oversized request body, `404`/`405`/`500`) use the nested `{"error": {"message", "type", "code"}}`; `/v1/*` always uses the OpenAI-style nested shape.

### Quick start

#### Docker (recommended)

```bash
git clone https://github.com/Qianxia666/siliconflow-speech-to-text
cd siliconflow-speech-to-text
cp .env.example .env
# edit .env and set S2T_API_KEY
docker build -t speech-to-text .
docker run -d --name speech-to-text --env-file .env -p 127.0.0.1:5000:5000 speech-to-text
```

- The image sets `HOST=0.0.0.0` because `app.py` binds `127.0.0.1` by default; do not override it back to loopback inside the container, or `-p` will not reach the app.
- The host part of `-p` controls exposure. Keep `127.0.0.1:5000:5000` for local-only access; `-p 5000:5000` exposes the unauthenticated `/api/*` to your network.
- Use `-p 8080:5000` if port 5000 is taken, then open `http://127.0.0.1:8080/`; the browser origin is then `:8080`, which is trusted through the port in the request `Host` header — no `ALLOWED_ORIGIN_HOSTS` entry needed.
- The container runs as `appuser`; `HEALTHCHECK` polls `/healthz` every 30 seconds using the container's `PORT`.

| Task | Command |
| --- | --- |
| Status | `docker ps` |
| Follow logs | `docker logs -f speech-to-text` |
| Stop / start | `docker stop speech-to-text` / `docker start speech-to-text` |
| Apply `.env` changes | `docker rm -f speech-to-text`, then `docker run` again |
| Redeploy after `git pull` | rebuild the image, remove the old container, run again |

<details>
<summary>Optional: your own docker-compose.yml (not shipped in the repo)</summary>

```yaml
services:
  speech-to-text:
    build: .
    container_name: speech-to-text
    env_file:
      - .env
    ports:
      - "127.0.0.1:5000:5000"
    restart: unless-stopped
```

```bash
docker compose up -d --build
docker compose logs -f
docker compose down
```

</details>

#### Local run

Python 3.11+ is required (`logging.getLevelNamesMapping` is a 3.11 API; the Docker image uses `python:3.13-slim` and CI runs 3.11).

```bash
git clone https://github.com/Qianxia666/siliconflow-speech-to-text
cd siliconflow-speech-to-text
python3 -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
export S2T_API_KEY="sk-..."        # Windows PowerShell: $env:S2T_API_KEY = "sk-..."
python app.py
```

The startup banner prints the effective address:

```text
服务器正在启动，监听 http://127.0.0.1:5000
```

The app does not read `.env` files (no python-dotenv); local runs use process environment variables, while `.env` is only consumed by `docker run --env-file`. Change the port with `PORT=8080 python app.py`.

#### Verify

```bash
curl -s http://127.0.0.1:5000/healthz
```

```json
{
  "status": "ok",
  "s2t_configured": true,
  "optimization_configured": true,
  "calibration_configured": true,
  "summary_configured": true,
  "notes_configured": true,
  "max_upload_mb": 100,
  "max_text_chars": 250000
}
```

With only `S2T_API_KEY` set, `optimization_configured` and the last three flags are `false` while transcription still works. Open `http://127.0.0.1:5000/` and confirm the capability panel reflects your configuration.

### Configuration

Everything is configured through environment variables. Invalid or out-of-range integers are logged and replaced by the default.

| Variable | Default | Description |
| --- | --- | --- |
| `S2T_API_URL` | `https://api.siliconflow.cn/v1/audio/transcriptions` | OpenAI-compatible transcription endpoint; must be an `http(s)` URL |
| `S2T_API_KEY` | empty | Transcription credential; missing means `503` on transcription |
| `S2T_MODEL` | `FunAudioLLM/SenseVoiceSmall` | `model` field sent upstream |
| `OPT_API_URL` | `https://api.openai.com/v1/chat/completions` | OpenAI-compatible chat endpoint |
| `OPT_API_KEY` | empty | Text-processing credential; missing skips calibration and returns `503` for summary/notes |
| `OPT_MODEL` | empty | Default text model; text features are unavailable if neither this nor a dedicated model is set |
| `CALIBRATION_MODEL` | inherits `OPT_MODEL` | Calibration model |
| `SUMMARY_MODEL` | inherits `OPT_MODEL` | Summarization model |
| `NOTES_MODEL` | inherits `OPT_MODEL` | Notes model |
| `API_ACCESS_TOKEN` | empty | Bearer token for `/v1/*`; unset means every `/v1/*` call returns `503` |
| `HOST` | `127.0.0.1` | Bind address; pinned to `0.0.0.0` in the Dockerfile. `0.0.0.0`/`::`/`*` trigger a startup warning; bracketed forms such as `[::]` are normalised |
| `PORT` | `5000` | Listen port, `1`–`65535` |
| `SERVER_THREADS` | `8` | waitress worker threads, `1`–`64`; the raised default keeps slow requests from occupying all four default threads |
| `SERVER_CHANNEL_TIMEOUT` | `300` | waitress per-connection timeout in seconds, `30`–`3600` |
| `SERVER_CONNECTION_LIMIT` | `100` | waitress connection limit, `1`–`10000` |
| `ALLOWED_ORIGIN_HOSTS` | empty | Extra origins allowed to call `/api/*` from a browser, comma separated; `example.com` (trusted on `80`/`443` and `PORT`), `example.com:8443` (pinned port, both `http` and `https`), or `https://example.com:8443` (that exact scheme/host/port only) |
| `MAX_UPLOAD_MB` | `100` | Per-file audio limit in MB, `1`–`1024`; Flask `MAX_CONTENT_LENGTH` is this value plus 1 MiB of multipart overhead, and waitress `max_request_body_size` is twice that as a backstop only |
| `MAX_TEXT_CHARS` | `250000` | Per-request text limit, `1000`–`5000000` |
| `RATE_LIMIT_PER_MINUTE` | `60` | Requests per client address per minute for `/api/*` and `/v1/*`, `0`–`100000`; `0` disables limiting |
| `TRUST_PROXY` | `0` | Number of trusted proxy hops, `0`–`8`; `0` ignores `X-Forwarded-For` and uses the TCP peer address |
| `API_TIMEOUT_SECONDS` | `300` | Upstream timeout in seconds, `5`–`1800` |
| `RETRY_ATTEMPTS` | `3` | Total upstream attempts, the first call included, `1`–`10` |
| `RETRY_BACKOFF_SECONDS` | `2` | Exponential backoff base in seconds, `1`–`60`; after failure n the wait is `base × 2ⁿ⁻¹ + jitter` (the first retry waits only the base), an upstream `Retry-After` takes precedence, and both paths are capped at 60 s |
| `CHUNK_TARGET_SIZE` | `5000` | Target chunk length, `500`–`50000` |
| `CHUNK_PROCESSING_THRESHOLD` | `5500` | Text longer than this is chunked, `500`–`50000`, never below `CHUNK_TARGET_SIZE` |
| `MAX_CONCURRENT_WORKERS` | `3` | Chunk-processing threads, `1`–`16` |
| `LOG_LEVEL` | `INFO` | Log level; invalid values fall back to `INFO` |

When pointing `OPT_API_URL` at OpenAI itself, `OPT_MODEL` must be set explicitly — the official endpoint has no default model.

### Usage

#### Web UI

1. Drop or pick an audio file. The page advertises MP3 · WAV · M4A · FLAC, but decodability is decided upstream; the input uses `accept="audio/*"`.
2. The client checks `MAX_UPLOAD_MB`, then calls `POST /api/transcribe` with the `audio_file` field; controls are disabled while the request runs.
3. Switch between source, summary, and notes; the copy button writes the visible result to the clipboard. Features without configuration have disabled buttons.
4. Re-calibrate, re-summarize, or regenerate notes from the current text on demand.

#### OpenAI-compatible endpoint

Set `API_ACCESS_TOKEN` on the server, then use the service as an OpenAI transcription endpoint:

```bash
curl http://127.0.0.1:5000/v1/audio/transcriptions \
  -H "Authorization: Bearer $API_ACCESS_TOKEN" \
  -F "file=@meeting.m4a" \
  -F "model=s2t-calibrated" \
  -F "response_format=json"
```

```json
{"text": "calibrated transcript"}
```

- Base URL: `http://<host>:5000/v1`; API key: the `API_ACCESS_TOKEN` value; model: `s2t-calibrated` or `s2t-summarized`.
- Only `file`, `model`, and `response_format` are read; other OpenAI parameters (`language`, `prompt`, `temperature`, ...) are ignored.
- `response_format=text` returns plain text. `verbose_json` adds `task` (the upstream value passed through, defaulting to `transcribe`), `language` (`unknown` when upstream omits it), and `segments` (`[]` when upstream omits them; always `[]` in `s2t-summarized` mode, where `duration`/`language` still describe the original audio); `duration` appears only if upstream returns a number — timestamps are never fabricated.
- When calibration did not run but usable text exists (`s2t-calibrated`), `x_warning.code` names the reason: `calibration_skipped` (text over `MAX_TEXT_CHARS`), `calibration_not_configured` (missing API key / URL / model), or `calibration_failed` (upstream call failed).
- For `s2t-summarized`, a summary that was produced from the raw transcript still returns `200` with `x_warning`, `code` set to `calibration_skipped_in_summary_workflow`, `calibration_not_configured_in_summary_workflow`, or `calibration_failed_in_summary_workflow`.
- A summarization that produces nothing (`502`/`503`) returns the OpenAI-style error (`code` = `summarization_failed`) instead of `200` plus the raw transcript; `response_format=text` returns the same error JSON.

### API

| Method | Path | Auth | Description |
| --- | --- | --- | --- |
| `GET` | `/` | — | Web UI (renders limits and capability flags) |
| `GET` | `/healthz` | — | Status, capability flags, `max_upload_mb`, `max_text_chars` |
| `GET` | `/style.css`, `/script.js`, `/favicon.svg` | — | Legacy static aliases (current assets live under `/static/`) |
| `POST` | `/api/transcribe` | Origin allowlist | `multipart/form-data` with `audio_file`; returns `transcription`, `raw_transcription`, `calibration_message`, `is_calibrated` |
| `POST` | `/api/recalibrate` | Origin allowlist | JSON `{"raw_transcription": "..."}`; returns calibrated text and status |
| `POST` | `/api/summarize` | Origin allowlist | JSON `{"text_to_summarize": "..."}`; returns `{"summary": "..."}` |
| `POST` | `/api/generatenote` | Origin allowlist | JSON `{"text_to_process": "..."}`; returns `{"status": "success", "notes": "..."}` |
| `GET` | `/v1/models` | Bearer | Lists `s2t-calibrated` and `s2t-summarized` |
| `POST` | `/v1/audio/transcriptions` | Bearer | Fields: `file` (required), `model` (required), `response_format` (`json`/`text`/`verbose_json`) |

`/api/*` has no token auth and only validates `Origin` on `POST/PUT/PATCH/DELETE`; `/healthz` is neither rate-limited nor origin-checked, and every `/v1/*` method (including `GET /v1/models`) requires a bearer token. Unknown paths under `/api/*` and `/v1/*` return JSON `404`, `405`, and `500` errors.

### Security design

- **Loopback by default** — `HOST` defaults to `127.0.0.1`; wildcard binds (`0.0.0.0`, `::`, `*`) log a LAN-exposure warning. A blank `HOST` also falls back to loopback.
- **Origin guard for `/api/*`** — browser writes are accepted only when the **full origin** (scheme + host + port, with `80`/`443` filled in for default ports) matches: loopback (`127.0.0.1`, `localhost`, `::1`) and the configured `HOST` are trusted on the real `PORT`, while `ALLOWED_ORIGIN_HOSTS` entries match either a host (`80`/`443`/`PORT`) or one exact origin. Trusted hosts additionally accept the **port from the request `Host` header** (`:8080` from `-p 8080:5000`, `:443` terminated by a TLS proxy), but only when the hostname itself is already trusted, and loopback always trusts `80`/`443`. Under a wildcard bind, only IP-literal request hosts are additionally trusted, so DNS-rebinding pages cannot spoof both `Origin` and `Host`. `Origin: null` and multi-valued or whitespace-containing `Origin` values are rejected with `403`.
- **`/v1/*` authentication** — requires `Authorization: Bearer <API_ACCESS_TOKEN>`; tokens are compared with `hmac.compare_digest`. Malformed or wrong credentials return `401`; an unset server token returns `503`.
- **Rate limiting** — an in-process 60-second sliding window keyed by client address returns `429` with `Retry-After`. `X-Forwarded-For` is ignored unless `TRUST_PROXY=N`, in which case the N-th hop from the right must parse as an IP. The key registry is capped and evicts least-recently-used entries.
- **Upload and body limits** — Flask `MAX_CONTENT_LENGTH` is `MAX_UPLOAD_MB + 1 MiB`, and waitress `max_request_body_size` is twice that as a backstop only (when they are equal, waitress answers `413` as `text/plain` before Flask can return its JSON error body and security headers). The three JSON text endpoints reject bodies larger than `MAX_TEXT_CHARS × 12 B + 64 KiB` before parsing. Oversized requests return `413`.
- **Upstream response limit** — upstream bodies are streamed and aborted past 20 MB with `502`, so one huge upstream response cannot exhaust process memory.
- **Secret redaction** — configured credentials of at least 6 characters plus every `sk-`-prefixed token are masked before upstream error text is echoed (capped at 200 characters); logged upstream URLs drop userinfo, query strings, and fragments.
- **Headers and runtime** — every response carries `Content-Security-Policy`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, and `Referrer-Policy: no-referrer`; the container runs as a non-root user.

### Project structure

<details>
<summary>Directory tree</summary>

```text
.
├── app.py                     # Flask app: routing, auth, rate limiting, pipeline
├── templates/
│   └── index.html             # Single-page UI template
├── static/
│   ├── script.js              # Upload, tab switching, copy, status messages
│   ├── style.css              # Styles
│   └── favicon.svg            # Site icon
├── tests/
│   ├── __init__.py
│   ├── test_app.py            # Routes, validation, chunking, retries, contracts
│   ├── test_rate_limit.py     # Limiter behaviour and registry cap
│   ├── test_cross_site_guard.py   # /api/* Origin allowlist
│   ├── test_startup_host.py   # HOST default and startup banner
│   ├── test_a11y_probe_round2.py  # Accessibility expectations
│   ├── test_docs_consistency_round2.py  # README / PR template consistency
│   ├── test_round7_fixes.py   # Upstream body failure, guard throttling, log escaping, URL port, 413 text
│   ├── test_round8_fixes.py   # Upstream detail control chars, JSON size estimate, /v1 413 text
│   ├── test_round9_fixes.py   # Summary verbose_json segments, upstream metadata types, escaped log length
│   ├── test_round10_fixes.py  # verbose_json keeps duration=0
│   ├── test_round11_fixes.py  # verbose_json drops non-finite duration
│   └── frontend.test.mjs      # Frontend logic tests (node --test)
├── scripts/
│   └── browser_walkthrough.py # Browser rendering walkthrough, exit 1 on failure
├── tools/
│   └── browser_walkthrough.py # Read-only accessibility observation
├── .github/
│   ├── workflows/ci.yml       # CI: unittest / node / ruff / pip-audit
│   ├── ISSUE_TEMPLATE/
│   │   ├── bug_report.yml
│   │   ├── feature_request.yml
│   │   └── config.yml
│   ├── PULL_REQUEST_TEMPLATE.md
│   └── dependabot.yml
├── .dockerignore
├── .env.example               # Environment variable reference (Docker)
├── .gitignore
├── CHANGELOG.md
├── CODE_OF_CONDUCT.md
├── CONTRIBUTING.md
├── Dockerfile                 # python:3.13-slim, non-root, HEALTHCHECK
├── LICENSE
├── README.md
├── requirements-dev.txt
├── requirements.txt
├── ruff.toml
└── SECURITY.md
```

</details>

### FAQ

**The page loads but transcription returns `403` ("cross-site request rejected")**

When the site is served from a domain or reverse proxy, the browser `Origin` is that domain and is not trusted by default. Add that origin to `ALLOWED_ORIGIN_HOSTS` (comma separated) and restart: `stt.example.com` trusts that host on `80`/`443` and `PORT`; `stt.example.com:8443` pins the port but trusts both `http` and `https`; write the full `https://stt.example.com:8443` to pin the scheme as well. `127.0.0.1`, `localhost`, and direct IP access work without configuration.

**The container is `Up` but the browser cannot connect**

Check the host part of `-p` first, then make sure `.env` does not set `HOST=127.0.0.1` — the container must listen on `0.0.0.0`, which the image already does. `docker logs speech-to-text` prints the effective address.

**All clients get `429` behind a reverse proxy**

The limit is 60 requests/minute per client address by default. Behind a proxy, the TCP peer is the proxy, so either rate-limit at the proxy or set `TRUST_PROXY=N` once you are sure of the number of trusted hops. Otherwise `X-Forwarded-For` is deliberately ignored.

**The calibration, summary, and notes buttons are disabled**

All three of `OPT_API_KEY`, `OPT_API_URL`, and a model are required (the model comes from `CALIBRATION_MODEL`, `SUMMARY_MODEL`, or `NOTES_MODEL`, falling back to `OPT_MODEL`). Check the matching `*_configured` flags on `/healthz`.

**What happens with long audio or long text**

Audio is never chunked: the whole file goes upstream in one request, bounded by `MAX_UPLOAD_MB`. Transcripts longer than `CHUNK_PROCESSING_THRESHOLD` are calibrated in chunks; beyond `MAX_TEXT_CHARS`, calibration is skipped and summary/notes endpoints return `413`.

### Contributing and license

- Bugs and ideas: use the [bug report](.github/ISSUE_TEMPLATE/bug_report.yml) and [feature request](.github/ISSUE_TEMPLATE/feature_request.yml) templates; PRs follow the [PR template](.github/PULL_REQUEST_TEMPLATE.md).
- Do not open public issues for security problems; report them privately as described in [SECURITY.md](SECURITY.md). Participation is governed by [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
- The backend is the single file `app.py`; the frontend lives in `templates/` and `static/` and has no build step. Lint rules are pinned in [ruff.toml](ruff.toml).

Run before committing:

```bash
python -m compileall -q app.py tests
python -m unittest discover -s tests
node --test tests/frontend.test.mjs
ruff check .
ruff format --check .
```

Upstream calls in the test suite are mocked, so tests need no network access and no credentials. See [CHANGELOG.md](CHANGELOG.md) for release history.

Released under the [MIT License](LICENSE) © 2025 Qianxia666.
