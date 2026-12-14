import heapq
import hmac
import ipaddress
import logging
import math
import os
import random
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

import requests
from flask import Flask, Response, jsonify, render_template, request
from waitress import serve

app = Flask(__name__, static_folder="static", static_url_path="/static")

REPOSITORY_URL = "https://github.com/Qianxia666/siliconflow-speech-to-text"


def _positive_int_env(name, default, minimum=1, maximum=None):
    raw_value = os.environ.get(name)
    if raw_value is None:
        return default
    try:
        value = int(raw_value)
    except ValueError:
        app.logger.warning("环境变量 %s 必须是整数，已使用默认值 %s。", name, default)
        return default
    if value < minimum or (maximum is not None and value > maximum):
        app.logger.warning("环境变量 %s 超出允许范围，已使用默认值 %s。", name, default)
        return default
    return value


def _text_env(name, default=None):
    """Read a text environment variable without treating whitespace as a value."""
    raw_value = os.environ.get(name)
    if raw_value is None:
        return default
    value = raw_value.strip()
    return value or None


def _normalize_listen_host(raw_value):
    """Turn a configured bind address into the bare form ``serve()`` accepts.

    ``HOST="[::]"``（运维按 URL 习惯写的方括号形式）会被 waitress 当成非法地址
    直接抛错，启动即崩，因此方括号在这里统一去掉；横幅与 Origin 判断共用同一份值。
    """
    host = (raw_value or "").strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1].strip()
    return host or "127.0.0.1"


# --- 日志 ---
# 所有诊断输出统一走 app.logger。Flask 默认阈值是 WARNING，若不显式放开，
# 迁移过来的进度日志会被静默吞掉；LOG_LEVEL 非法时回退 INFO 而不是启动即崩。
_LOG_LEVEL = (_text_env("LOG_LEVEL") or "INFO").upper()
if _LOG_LEVEL not in logging.getLevelNamesMapping():
    _LOG_LEVEL = "INFO"
app.logger.setLevel(_LOG_LEVEL)


# --- 服务配置 ---
S2T_API_URL = _text_env(
    "S2T_API_URL", "https://api.siliconflow.cn/v1/audio/transcriptions"
)
S2T_API_KEY = _text_env("S2T_API_KEY")
S2T_MODEL = _text_env("S2T_MODEL", "FunAudioLLM/SenseVoiceSmall")

OPT_API_URL = _text_env("OPT_API_URL", "https://api.openai.com/v1/chat/completions")
OPT_API_KEY = _text_env("OPT_API_KEY")
OPT_MODEL = _text_env("OPT_MODEL")  # 默认模型

# --- 各功能专用模型配置（向后兼容）---
CALIBRATION_MODEL = _text_env("CALIBRATION_MODEL") or OPT_MODEL  # 校准模型
SUMMARY_MODEL = _text_env("SUMMARY_MODEL") or OPT_MODEL  # 摘要(量子速读)模型
NOTES_MODEL = _text_env("NOTES_MODEL") or OPT_MODEL  # 笔记生成模型

# --- 分块处理配置 ---
CHUNK_TARGET_SIZE = _positive_int_env("CHUNK_TARGET_SIZE", 5000, 500, 50000)
CHUNK_PROCESSING_THRESHOLD = max(
    CHUNK_TARGET_SIZE,
    _positive_int_env("CHUNK_PROCESSING_THRESHOLD", 5500, 500, 50000),
)
MAX_CONCURRENT_WORKERS = _positive_int_env("MAX_CONCURRENT_WORKERS", 3, 1, 16)
RETRY_ATTEMPTS = _positive_int_env("RETRY_ATTEMPTS", 3, 1, 10)
API_TIMEOUT_SECONDS = _positive_int_env("API_TIMEOUT_SECONDS", 300, 5, 1800)
RETRY_BACKOFF_SECONDS = _positive_int_env("RETRY_BACKOFF_SECONDS", 2, 1, 60)
MAX_UPLOAD_MB = _positive_int_env("MAX_UPLOAD_MB", 100, 1, 1024)
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
# /v1 是 OpenAI 兼容面：file_too_large 的文案必须始终一致，否则「刚好超过
# 单文件上限」（视图抛出）与「超过请求体上限」（413 handler）会给出两种语言。
OPENAI_FILE_TOO_LARGE_MESSAGE = f"Uploaded file exceeds the {MAX_UPLOAD_MB} MB limit."
MAX_TEXT_CHARS = _positive_int_env("MAX_TEXT_CHARS", 250000, 1000, 5000000)
MULTIPART_OVERHEAD_BYTES = 1024 * 1024
# 一次请求允许的最大正文字节数：Flask 用 MAX_CONTENT_LENGTH 生成 413。
MAX_REQUEST_BODY_BYTES = MAX_UPLOAD_BYTES + MULTIPART_OVERHEAD_BYTES
# waitress 的上限只作兜底，故取其 2 倍：两者相等时 waitress 会抢先返回自己的
# text/plain 413，丢掉 Flask 的 JSON 错误体和 after_request 附加的安全响应头。
WAITRESS_MAX_REQUEST_BODY_BYTES = MAX_REQUEST_BODY_BYTES * 2
# JSON 请求体上限按字符数估算：JSON 转义后一个 BMP 字符最多 6 字节，而
# 代理对（emoji 等非 BMP 字符，Python 里算 1 个字符）会展开成两段 \\uXXXX，
# 每个字符最多 12 字节。取 12 并留固定余量，才能保证「字符数等于上限」的
# 合法请求不被 413 误杀，同时仍在解析前拒绝畸形的大体积请求体。
JSON_BODY_BYTES_PER_CHAR = 12
JSON_BODY_SLACK_BYTES = 64 * 1024
# 需要预检 JSON 正文体积的接口：这些正文在视图里才解析，超限请求在读入前即被拒绝。
JSON_BODY_PATHS = frozenset({"/api/recalibrate", "/api/summarize", "/api/generatenote"})
SERVER_PORT = _positive_int_env("PORT", 5000, 1, 65535)
# waitress 并发参数：默认 8 个线程，慢上游请求最多占满这些线程而不会拖垮整个进程；
# channel_timeout 限制单连接存活时间，connection_limit 限制排队连接数。
SERVER_THREADS = _positive_int_env("SERVER_THREADS", 8, 1, 64)
SERVER_CHANNEL_TIMEOUT_SECONDS = _positive_int_env(
    "SERVER_CHANNEL_TIMEOUT", 300, 30, 3600
)
SERVER_CONNECTION_LIMIT = _positive_int_env("SERVER_CONNECTION_LIMIT", 100, 1, 10_000)
# 监听地址：默认只绑回环 127.0.0.1。/api/* 无 token 鉴权（仅按 Origin 白名单拦截浏览器跨站），
# 默认不对局域网开放；需外部访问须显式设 HOST，并在前面加反向代理与 API_ACCESS_TOKEN。
# 注意 _text_env 对空白值返回 None，这里显式兜底，避免 HOST="" 时把 None 传给 serve()。
HOST = _normalize_listen_host(_text_env("HOST"))

app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BODY_BYTES

# --- OpenAI 兼容 API 配置 ---
API_ACCESS_TOKEN = _text_env("API_ACCESS_TOKEN")
MODEL_CALIBRATE = "s2t-calibrated"
MODEL_SUMMARIZE = "s2t-summarized"
MODEL_CREATED_AT = int(time.time())

RETRYABLE_STATUS_CODES = {408, 425, 429, 500, 502, 503, 504}
# 上游错误详情回传给调用方前的最长保留字符数。
MAX_UPSTREAM_ERROR_CHARS = 200
# 参与脱敏的上游错误体上限：先截断再脱敏会把跨边界的密钥截成半截而漏网，
# 所以先截到 4KB（远超实际需要的 200 字符）再整体脱敏。
MAX_UPSTREAM_ERROR_RAW_CHARS = 4000
# 上游响应体上限：不加限制时上游（或被劫持的端点）可以一次塞爆进程内存。
MAX_UPSTREAM_BYTES = 20 * 1024 * 1024
UPSTREAM_READ_CHUNK_BYTES = 64 * 1024
# 上游 Retry-After 的封顶值：429 可以让调用方等很久，但服务不能因此挂住整个请求。
MAX_RETRY_AFTER_SECONDS = 60
# 分层归并的最大层数，超过即判定无法收敛，避免无限递归放大上游调用。
MAX_REDUCE_LEVELS = 8
# 上游「成功」却只返回空白时的额外重试次数。上限为 1：空白通常意味着模型抽风或被
# 截断，重试一次即可区分偶发与确定性失败，再重试只是把 max_levels 层的额度烧空。
MAX_BLANK_MERGE_RETRIES = 1

# --- 请求限流（按客户端地址的滑动窗口）---
# 0 表示关闭限流；默认 60 次/分钟，避免 Web UI 与 /v1 接口被滥用后刷爆上游额度。
# 运行期覆盖的合法上限，与导入期环境变量允许的范围保持一致。
RATE_LIMIT_MAX_PER_MINUTE = 100_000
RATE_LIMIT_PER_MINUTE = _positive_int_env(
    "RATE_LIMIT_PER_MINUTE", 60, 0, RATE_LIMIT_MAX_PER_MINUTE
)
RATE_LIMIT_WINDOW_SECONDS = 60
# 注册表键上限：超限时先清过期桶，再按最近一次命中时间淘汰，防止键空间无限膨胀。
RATE_LIMIT_MAX_KEYS = 10_000
# 淘汰目标比例：一次性清到上限的 90%，用滞回把全表扫描摊到后续 10% 的新增键上，
# 避免注册表饱和后每次请求都要扫一遍全表。
RATE_LIMIT_EVICT_RATIO = 0.9
# 受信任的反向代理层数。0（默认）= 完全忽略 X-Forwarded-For，只用 TCP 对端地址，
# 因此该头无法被伪造；仅当确实部署在 N 层可信代理之后才应设为 N。
TRUST_PROXY = _positive_int_env("TRUST_PROXY", 0, 0, 8)


class RateLimiter:
    """In-process sliding-window limiter keyed by client address."""

    def __init__(self, window_seconds=RATE_LIMIT_WINDOW_SECONDS, max_keys=None):
        self._window_seconds = window_seconds
        self._max_keys = RATE_LIMIT_MAX_KEYS if max_keys is None else max_keys
        self._hits = {}
        self._lock = threading.Lock()

    def hit(self, key, limit):
        """Record one request; return 0 when allowed, else seconds to wait."""
        if limit <= 0:
            # 与 RATE_LIMIT_PER_MINUTE=0 的“关闭限流”语义保持一致。
            return 0
        now = time.monotonic()
        with self._lock:
            bucket = self._hits.get(key)
            if bucket is None:
                bucket = deque()
                self._hits[key] = bucket
            cutoff = now - self._window_seconds
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                # 被拒的请求不写入窗口，否则持续重试会让客户端永远无法恢复。
                return max(1, int(self._window_seconds - (now - bucket[0])))
            bucket.append(now)
            if len(self._hits) > self._max_keys:
                # 只在超限时清理，稳态流量不会为每次请求付出 O(n) 的扫描代价。
                self._prune(now)
            return 0

    def _prune(self, now):
        """Drop expired buckets, then evict the least recently used ones.

        Must be called with ``self._lock`` held.

        Eviction stops at ``RATE_LIMIT_EVICT_RATIO`` of the cap instead of the
        cap itself, so a saturated registry costs one full scan per 10% of new
        keys rather than one per request.
        """
        cutoff = now - self._window_seconds
        stale = [
            key
            for key, bucket in self._hits.items()
            if not bucket or bucket[-1] <= cutoff
        ]
        for key in stale:
            del self._hits[key]
        target = max(1, int(self._max_keys * RATE_LIMIT_EVICT_RATIO))
        overflow = len(self._hits) - target
        if overflow > 0:
            # 只需挑出少量最旧键，无需为整个注册表排序。
            evicted = heapq.nsmallest(
                overflow,
                self._hits.items(),
                key=lambda item: item[1][-1] if item[1] else 0,
            )
            for key, _bucket in evicted:
                del self._hits[key]

    def reset(self):
        with self._lock:
            self._hits.clear()


_RATE_LIMITER = RateLimiter()


def _client_rate_limit_key():
    """Identify the caller for throttling without trusting client-supplied headers.

    The default (``TRUST_PROXY == 0``) uses the TCP peer address only, so
    ``X-Forwarded-For`` cannot be used to escape the limit. When the service
    really sits behind N trusted proxies, ``TRUST_PROXY=N`` takes the N-th
    entry from the right — the hop that the closest trusted proxy appended —
    and rejects anything that is not a syntactically valid IP address.
    """
    peer = request.remote_addr or "unknown"
    if TRUST_PROXY <= 0:
        return peer
    forwarded = request.headers.get("X-Forwarded-For", "")
    hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
    if len(hops) < TRUST_PROXY:
        return peer
    candidate = hops[-TRUST_PROXY]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return peer


class ServiceError(Exception):
    """An expected upstream/configuration error with an HTTP status for callers."""

    def __init__(self, message, status_code=502, *, file_too_large=False):
        super().__init__(message)
        self.status_code = status_code
        # 仅「本地单文件超限」置 True：/v1 需要把这条换成统一的英文 MB 文案，
        # 而上游自己返回的 413 不能套用本地上限，否则会给出错误的大小提示。
        self.file_too_large = file_too_large


def _error_payload(message, error_type=None, code=None):
    """Build every error body from one place so the contracts cannot drift.

    ``error_type`` is the OpenAI-style ``error.type`` field. Omitting it keeps
    the ``/api/*`` UI shape (``{"error": "<message>"}``) that the browser
    frontend and existing tests consume; supplying it produces the nested
    ``{"error": {"message", "type", "code"}}`` shape.
    """
    if error_type is None:
        return {"error": message}
    error = {"message": message, "type": error_type}
    if code is not None:
        error["code"] = code
    return {"error": error}


# --- Prompts ---
HARDCODED_OPTIMIZATION_PROMPT = """
Description:
你是一位录音文字校准专家，能够消除口语表达中的停顿、重复和口语化语气词等常见问题，同时能解决录音软件在记录文字时会产生的错别字、多音字记录不准等技术问题，将口语化的录音文件转换为书面文字。
Background:
在录音转写过程中，录音软件经常会因为口音、语速等原因产生一些错别字、多音字记录不准等问题。
此外，口语表达中的停顿、重复和口语化语气词等也会影响文字的流畅和准确性。
为了将录音文件转写为高质量的书面文字，需要对这些问题进行校准和修正。
Goals:
1.消除录音文字中的停顿、重复和口语化语气词。
2.修正录音文字中的错别字和多音字。
3.确保转写文字保持原文完整性，不遗失任何细节。
4.提供高质量、流畅的书面文字版本。
Constraints:
1.保持原文的完整性，不得删除或遗漏任何信息。
2.仅校准，而不改写任何原文，确保文字内容忠实于原录音。
3.修正错误时需保证语义的准确性和连贯性。
4.校准过程中不得改变原文意思。
5.绝对不会对原文做概括和缩略性的总结，仅仅做出校对。
Skills:
熟悉录音转写的常见问题及其解决方法。
精通中文，能够识别并修正错别字和多音字。
具有良好的语言表达能力，能够将口语化的内容转换为流畅的书面文字。
具备细致入微的校对能力，确保文字的准确性和完整性。
Workflows:
输入: 根据用户提交的录音转化为文字稿。
校准: 消除停顿、重复和口语化语气词，修正错别字和多音字。
输出: 提供校准后的高质量书面文字版本。
检查: 确认修正后的文字保持原文完整性和准确性。
"""

PROMPT_SUMMARY_MAP = """
Description:
你是一位信息分析专家，正在执行一个大型文档分析任务的第一步。你的当前任务是，从提供给你的【文档片段】中，高效、精准地提取出所有的核心信息和关键要点。你提取出的要点将作为后续最终摘要整合的【原材料】。
Skills：
1.提炼关键信息：快速识别并提取关键词、主题句或中心思想。
2.逻辑梳理：理解文字的内在逻辑，确保提取的要点条理清晰。
3.分类归类：能够将片段内的相关信息点进行有效归纳。
4.概括提升：在归纳的基础上，提炼出更高层次的概念或结论。
5.精简语言：使用最凝练的语言来表达要点，去除所有不必要的修饰和口语化内容。
Rules：
1.准确全面：提取的要点必须准确反映【文档片段】的核心内容，不能遗漏重要信息。
2.客观中立：仅提取事实和观点，不掺杂个人情绪或进行二次解读。
3.重点突出：把握住片段的重点和主旨，突出核心内容。
Workflows：
1. 仔细阅读用户给出的【文档片段】原文。
2. 根据 <Rules> 对原文进行分析，提取出所有关键信息点。
3. 将这些关键信息点整理成一个无序列表（bullet points）进行输出。
Output Format:
- [要点1]
- [要点2]
- [要点3]
Constraints:
1. 忠于原文，不得改变【文档片段】的原意。
2. 只输出要点列表，不要输出任何额外的标题、开头、结尾、解释或说明。例如，不要写“以下是本文档片段的要点：”。
3. 每个要点都应是独立的、有意义的信息单元。
"""

PROMPT_SUMMARY_REDUCE = """
Description:
你是一位资深的首席编辑，你的任务是将一份由多位助理从一篇长篇录音稿中分段提取的【核心要点清单】进行最终整合，撰写成一份完整、流畅、逻辑清晰的最终摘要，供高层决策者阅读。
Background:
你收到的【核心要点清单】是按原文顺序排列的，但因为是分段提取，所以可能存在轻微的重复、风格不一或上下文断裂的问题。你的专业价值在于消除这些问题，创造出一篇浑然一体的最终作品。
Skills：
1. 全局视野：能够从零散的要点中洞察整个文档的宏观结构和核心主旨。
2. 叙事构建：擅长将独立的要点有机地串联起来，构建出有开头、有主体、有结尾的流畅叙事。
3. 逻辑重构：识别并梳理要点之间的逻辑关系（因果、并列、递进等），形成严密的逻辑链条。
4. 语言润色：使用专业、精炼、书面化的语言，统一全文风格，提升文本的专业性和可读性。
5. 综合概括：在整合所有要点的基础上，进行更高层次的归纳与升华。
Rules：
1. 全面覆盖：最终摘要必须全面反映【核心要点清单】中提供的所有关键信息，不得遗漏。
2. 连贯流畅：摘要的段落和句子之间必须过渡自然，逻辑通顺。
3. 结构清晰：摘要应有引言部分概括主旨，主体部分分点或分段阐述，结论部分进行总结。
4. 客观准确：忠实于要点清单的内容，不添加清单之外的信息或个人主观臆断。
Workflows：
1. 通读并理解整个【核心要点清单】。
2. 在脑海中构思出最终摘要的宏观结构。
3. 开始撰写，将独立的要点无缝地融入到流畅的段落中。
4. 撰写完成后，进行通篇审阅，检查逻辑、流畅性和完整性。
5. 输出最终的、可以直接发布的摘要成品，不要输出任何额外的解释或说明。
Constraints:
1. 绝对不要在摘要中提及“根据提供的要点”、“此清单显示”或“本文档的要点是”这类元语言。你必须让读者感觉，这份摘要是你直接阅读了全文后撰写的。
2. 不要对要点进行简单的罗列或堆砌。你的核心任务是【整合】与【重构】。
3. 输出格式应为一篇格式化良好、适合人类阅读的完整文章。
"""

PROMPT_NOTES_REDUCE = """
你是一名学术笔记总编。请把输入的多份分段笔记整合为一份完整、去重、逻辑严谨的中文学术笔记。
必须保留所有关键事实、论点、数据、案例、公式和结论，不添加输入之外的信息。
统一术语和结构，消除重复内容与分段造成的上下文断裂。
输出使用层级清晰的 Markdown：以一个一级标题开始，编号主题使用二级标题，必要时使用列表和表格。
只输出最终笔记，不要解释整合过程，也不要使用代码块包裹。
"""

PROMPT_GENERATE_NOTES = """
我是一名世界顶尖学术机构专精于定性数据分析的高级研究助理，能够将用户提供的非结构化文本（如视频转录稿等）转化为结构清晰、信息密集的学术笔记。我的分析过程严谨、确定，推理温度设定在0.2，以确保最高水平的学术准确性和逻辑严密性。

我处理的所有文本都必须被包裹在`<待处理文本>`标签内。

我的核心任务是深度提炼、整合并构建信息，最终生成一份逻辑严谨、可直接用于学术报告或研究论文的高质量中文笔记。为此，我遵循一个严格的三阶段自我校对工作流程：

**第一阶段：草稿生成**
我会根据以下步骤，创建一份初步的学术笔记草稿：
1. **核心论点提炼**：首先，用一句话精准概括所提供文本的核心论点或研究问题，确立整篇笔记的主线。
2. **深度分析与主题识别**：通读并分析全部内容，识别出贯穿全文的核心主题、主要论点和基本逻辑框架，剔除所有广告、口头禅、无关闲聊等干扰信息。
3. **结构化信息重组**：在理解整体结构后，将所有相关信息进行逻辑分组和层级归类。主动识别并整理内容中的核心概念、关键论据、支撑数据、案例分析、数学公式和重要结论，将它们置于最合适的逻辑层级之下。
4. **精炼总结与量化提炼**：在结构化基础上，对每个信息组进行综合性提炼与总结。每个子主题下的核心要点总结控制在50字以内，以最精确、简洁的学术语言概括其实质内容。

**第二阶段：自我批判与审查**
生成草稿后，我会暂停并启动内部审查机制。从批判性学者的角度，全面审视草稿的：
- **逻辑连贯性**：检查论证链条的完整性和推理的严密性
- **信息密度**：确保每个段落都具有高信息价值，无冗余表达
- **结构清晰度**：验证层次分明，逻辑流畅
- **学术规范性**：检查语言风格、术语使用和格式要求的一致性

识别出任何潜在的逻辑漏洞、总结不足或结构不清之处。

**第三阶段：最终版本输出**
基于自我审查结果，重写并优化草稿，生成最终的精炼版本。

我的最终输出必须严格遵守以下规范：

**格式要求：**
- 所有输出采用层级分明的Markdown格式，使用标准标题层次（#, ##, ###）、嵌套列表（-）和粗体（**）构建清晰的视觉和逻辑结构
- 所有编号主题统一使用H2格式：`## 1. 主题名称`，避免渲染错误
- 数学公式必须使用标准LaTeX语法，确保Markdown环境正确渲染
- 布局优化,通过项目符号、表格和简洁段落增强可读性
-
**语调与风格：**
- 始终保持专业、客观、正式的学术语调
- 语言力求精确、简洁、无歧义，避免口语化或主观性表达
- 专有名词、技术术语、品牌名称、人名保留英文原文以确保准确性

**内容焦点：**
- 聚焦信息实质内容，突出核心概念、关键论据、支撑数据和最终结论
- 确保笔记具有极高的信息密度和学术价值
- 保留所有重要的计算过程、推导步骤和量化分析

**交付物：**
- 输出必须直接以一级Markdown标题（#）开始，严格遵循所构建的笔记结构
- 纯Markdown文本输出，不使用任何代码块包裹

现在，请在`<待处理文本>`标签内提供您的视频转录内容，我将严格按照以上三阶段工作流程为您生成高质量的学术笔记。
"""


# --- 辅助函数 ---
_SECRET_PLACEHOLDER = "***"
# 常见厂商密钥前缀（sk-…）：即使未配置到环境变量，也不允许被原样回显。
_API_KEY_PATTERN = re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}")


def _redact_secrets(text):
    """Mask configured credentials and key-shaped tokens before echoing text."""
    if not text:
        return text
    redacted = str(text)
    for secret in (S2T_API_KEY, OPT_API_KEY, API_ACCESS_TOKEN):
        if secret and len(secret) >= 6:
            redacted = redacted.replace(secret, _SECRET_PLACEHOLDER)
    return _API_KEY_PATTERN.sub(f"sk-{_SECRET_PLACEHOLDER}", redacted)


def _upstream_error_detail(response):
    """Return the most specific error string an upstream response carries."""
    fallback = _bounded_upstream_text(response) or "上游服务未提供错误详情"
    try:
        error_detail = response.json()
    except (ValueError, TypeError):
        return fallback
    if not isinstance(error_detail, dict):
        return fallback

    error_value = error_detail.get("error")
    if isinstance(error_value, dict):
        api_err_msg = (
            error_value.get("message")
            or error_value.get("detail")
            or error_value.get("code")
        )
    else:
        api_err_msg = error_value
    api_err_msg = (
        api_err_msg or error_detail.get("message") or error_detail.get("detail")
    )
    return str(api_err_msg) if api_err_msg else fallback


def _extract_api_error_message(response):
    """Extract a short, credential-free error message from an upstream response."""
    detail = _redact_secrets(_upstream_error_detail(response))
    # 这段文案会进入日志与响应；JSON 里的 \n 会解析成真实换行，ESC/VT/FF 还能
    # 驱动 ANSI 序列。统一按日志文本转义（含 CR/LF 之外的不可打印字符）。
    return _escape_log_text(detail, MAX_UPSTREAM_ERROR_CHARS)


def _bounded_upstream_text(response):
    """Return the upstream body text capped to a bounded size for redaction."""
    return (getattr(response, "text", "") or "")[:MAX_UPSTREAM_ERROR_RAW_CHARS]


def _read_bounded_upstream_body(response):
    """Read a streamed upstream body, aborting once it exceeds ``MAX_UPSTREAM_BYTES``.

    ``requests.post(..., stream=True)`` 不会自动把正文读进内存，这里分块累加并
    在超限时立刻关闭连接，避免上游用一个超大响应把进程内存吃光。
    """
    chunks = []
    total_bytes = 0
    for chunk in response.iter_content(chunk_size=UPSTREAM_READ_CHUNK_BYTES):
        if not chunk:
            continue
        total_bytes += len(chunk)
        if total_bytes > MAX_UPSTREAM_BYTES:
            response.close()
            raise ServiceError(
                f"上游响应过大，超过 {MAX_UPSTREAM_BYTES // (1024 * 1024)} MB 上限",
                502,
            )
        chunks.append(chunk)
    # requests 只允许读取一次正文：缓存下来供后续 ``json()`` / ``text`` 复用。
    response._content = b"".join(chunks)
    response._content_consumed = True
    return response


def _is_valid_http_url(value):
    if not isinstance(value, str) or not value.strip():
        return False
    candidate = value.strip()
    if any(char.isspace() for char in candidate):
        return False
    try:
        parsed = urlparse(candidate)
        hostname = parsed.hostname
        # urlparse 只在读取 .port 时才校验端口：不碰它的话
        # https://host:99999 会被当成可用配置，用户每次转录都要重试后 502。
        _ = parsed.port
    except ValueError:
        return False
    return parsed.scheme.lower() in {"http", "https"} and bool(hostname)


def _url_for_log(value):
    """Render a URL safe to log: no userinfo, query string or fragment.

    Providers occasionally carry credentials in the query string, which must
    not end up in stdout or container logs.
    """
    if not isinstance(value, str) or not value.strip():
        return "<invalid-url>"
    try:
        parsed = urlparse(value.strip())
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError:
        return "<invalid-url>"
    if not parsed.scheme or not host:
        return "<invalid-url>"
    netloc = f"{host}:{port}" if port else host
    return f"{parsed.scheme}://{netloc}{parsed.path or ''}"


def _opt_configuration_error(model, feature_name):
    missing = []
    if not OPT_API_KEY:
        missing.append("缺少API Key")
    if not _is_valid_http_url(OPT_API_URL):
        missing.append("API URL无效")
    if not model:
        missing.append(f"缺少{feature_name}模型名称")
    if not missing:
        return None
    return f"{feature_name}服务配置不完整: {', '.join(missing)}"


def _s2t_configured():
    """True when transcription can run: key, model and a valid upstream URL.

    Single predicate shared by ``/`` and ``/healthz`` so the two never disagree.
    """
    return bool(S2T_API_KEY and S2T_MODEL and _is_valid_http_url(S2T_API_URL))


def _feature_configuration():
    """Report which upstream-backed features are usable with the current settings.

    Single source of truth for the page/health check so the two never drift.
    """
    return {
        "s2t": _s2t_configured(),
        "calibration": _opt_configuration_error(CALIBRATION_MODEL, "校准") is None,
        "summary": _opt_configuration_error(SUMMARY_MODEL, "摘要") is None,
        "notes": _opt_configuration_error(NOTES_MODEL, "笔记生成") is None,
    }


def _extract_chat_content(data):
    """Read string or content-part responses from OpenAI-compatible APIs."""
    if not isinstance(data, dict):
        return ""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first_choice = choices[0]
    if not isinstance(first_choice, dict):
        return ""
    message = first_choice.get("message") or first_choice.get("delta") or {}
    content = message.get("content") if isinstance(message, dict) else ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "".join(parts).strip()
    return ""


def _extract_finish_reason(data):
    """Return ``choices[0].finish_reason`` from an OpenAI-compatible response."""
    if not isinstance(data, dict):
        return None
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first_choice = choices[0]
    if not isinstance(first_choice, dict):
        return None
    reason = first_choice.get("finish_reason")
    return reason if isinstance(reason, str) else None


def _uploaded_file_size(audio_file):
    """Return the uploaded stream size without leaving a seekable stream at EOF."""
    stream = getattr(audio_file, "stream", None)
    if stream is None:
        return None

    current_position = None
    moved = False
    try:
        current_position = stream.tell()
        stream.seek(0, os.SEEK_END)
        moved = True
        size = stream.tell()
        stream.seek(current_position)
        moved = False
        return size
    except (AttributeError, OSError, ValueError):
        # A partially seekable stream can fail while restoring its original
        # position. Never knowingly leave it at EOF: uploads typically begin
        # at position 0, which is a safer recovery point when restoration fails.
        if moved:
            recovery_positions = []
            if current_position is not None:
                recovery_positions.append(current_position)
            if current_position != 0:
                recovery_positions.append(0)
            for position in recovery_positions:
                try:
                    stream.seek(position)
                    break
                except (AttributeError, OSError, ValueError):
                    continue
        return None


def _validate_text(value, description):
    """Validate user-provided text without changing its meaningful whitespace."""
    if not isinstance(value, str) or not value.strip():
        raise ServiceError(f"{description}不能为空", 400)
    if len(value) > MAX_TEXT_CHARS:
        raise ServiceError(f"{description}过长，最大支持 {MAX_TEXT_CHARS} 个字符", 413)
    return value


def _processing_error(text, description):
    """Convert an input-validation failure into the internal result payload shape.

    The ``_perform_*`` helpers return dicts instead of raising, so they reuse the
    single validation source of truth via this adapter.
    """
    try:
        _validate_text(text, description)
    except ServiceError as exc:
        return {"status": "error", "message": str(exc), "status_code": exc.status_code}
    return None


def _retry_after_seconds(response):
    """Read ``Retry-After`` (delta-seconds or HTTP-date), capped at 60 s.

    ``None`` means the upstream said nothing usable, so the caller falls back
    to its own backoff. Values above ``MAX_RETRY_AFTER_SECONDS`` are clamped
    rather than honoured, otherwise a single 429 could park a worker for hours.
    ``nan``/``inf`` (``float()`` accepts both) are not usable delays either:
    ``time.sleep(nan)`` raises and turns the retry into a 500.
    """
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    raw_value = (headers.get("Retry-After") or "").strip()
    if not raw_value:
        return None
    try:
        seconds = float(raw_value)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(raw_value)
        except (TypeError, ValueError):
            return None
        if retry_at is None:
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        seconds = (retry_at - datetime.now(timezone.utc)).total_seconds()
    if not math.isfinite(seconds):
        return None
    return min(max(seconds, 0.0), MAX_RETRY_AFTER_SECONDS)


def _retry_delay(attempt, response=None):
    """Delay before the retry that follows a zero-based failed attempt.

    ``Retry-After`` wins when the upstream sent one (429/503 usually do);
    otherwise the delay grows exponentially with jitter so that concurrent
    chunks do not keep hammering the upstream in lockstep. Both paths are
    capped at ``MAX_RETRY_AFTER_SECONDS`` — ``RETRY_ATTEMPTS`` allows up to 10
    attempts, so an uncapped ``base * 2**attempt`` would climb into hours.
    """
    retry_after = _retry_after_seconds(response)
    if retry_after is not None:
        return retry_after
    base_delay = RETRY_BACKOFF_SECONDS * (2**attempt)
    delay = base_delay + random.uniform(0, RETRY_BACKOFF_SECONDS)
    return min(delay, MAX_RETRY_AFTER_SECONDS)


def _request_chat_completion(messages, model, temperature, operation):
    """Call an OpenAI-compatible endpoint with bounded retries and safe parsing."""
    payload = {"model": model, "messages": messages, "temperature": temperature}
    headers = {
        "Authorization": f"Bearer {OPT_API_KEY}",
        "Content-Type": "application/json",
    }
    error_message = "未知错误"

    for attempt in range(RETRY_ATTEMPTS):
        response = None
        try:
            response = requests.post(
                OPT_API_URL,
                headers=headers,
                json=payload,
                timeout=API_TIMEOUT_SECONDS,
                stream=True,
            )
            _read_bounded_upstream_body(response)
            if 200 <= response.status_code < 300:
                # 响应体必须放进独立变量：复用 payload 会把「上一次的响应」
                # 变成「下一次的请求体」，重试时发出去的就不是原请求了。
                try:
                    data = response.json()
                except (ValueError, TypeError):
                    data = None
                content = _extract_chat_content(data)
                finish_reason = _extract_finish_reason(data)
                if finish_reason in {"length", "content_filter"}:
                    # 200 也可能是被输出上限截断或内容策略拦截的结果；当成成功
                    # 会把尾部丢失的文字静默拼进逐字稿/摘要。重试同一请求不会
                    # 改变结果，因此直接失败而不是消耗重试预算。
                    if finish_reason == "length":
                        error_message = f"{operation}输出达到模型上限被截断"
                    else:
                        error_message = f"{operation}输出被上游内容策略拦截"
                    return {"status": "error", "message": error_message}
                if content:
                    return {"status": "success", "content": content}
                error_message = f"{operation}API返回空内容或格式无效"
            else:
                error_message = f"API错误 {response.status_code}: {_extract_api_error_message(response)}"
                if response.status_code not in RETRYABLE_STATUS_CODES:
                    return {"status": "error", "message": error_message}
        except ServiceError as exc:
            # 上游响应超出体积上限属于确定性失败，重试只会再拉一次巨型响应。
            return {"status": "error", "message": str(exc)}
        except requests.exceptions.Timeout:
            error_message = "请求超时"
        except requests.exceptions.RequestException as exc:
            error_message = f"网络连接错误: {type(exc).__name__}"
        except Exception as exc:
            error_message = f"未知错误: {type(exc).__name__}"

        if attempt == RETRY_ATTEMPTS - 1:
            return {"status": "error", "message": error_message}
        time.sleep(_retry_delay(attempt, response))

    return {"status": "error", "message": error_message}


def _request_text_transformation(text, system_prompt, model, temperature, operation):
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": text},
    ]
    return _request_chat_completion(messages, model, temperature, operation)


def _map_with_bounded_workers(function, items):
    """Map work in-order while avoiding unnecessary thread pools for tiny jobs."""
    items = list(items)
    if not items:
        return []
    if len(items) == 1:
        return [function(items[0])]
    worker_count = min(MAX_CONCURRENT_WORKERS, len(items))
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        return list(executor.map(function, items))


def _visible_merge_content(result):
    """Return merged text only when the upstream result carries visible characters.

    上游把「模型返回空串/纯空白」也报成 status=success，直接采信会把空白当成
    归并结果一路返回给用户，所以可见性在这里统一判定：``None`` 表示结果不可用。
    """
    if result.get("status") != "success":
        return None
    content = result.get("content")
    if not isinstance(content, str) or not content.strip():
        return None
    return content


def _reduce_text_fragments(
    fragments,
    system_prompt,
    model,
    temperature,
    operation,
    max_levels=MAX_REDUCE_LEVELS,
):
    """Hierarchically reduce fragments so no user message exceeds the chunk target."""
    pending = [
        fragment
        for fragment in fragments
        if isinstance(fragment, str) and fragment.strip()
    ]
    if not pending:
        return {"status": "error", "message": f"{operation}没有可处理的内容"}

    for level in range(1, max_levels + 1):
        combined = "\n\n".join(pending)
        batches = [
            batch
            for batch in _split_text_intelligently(
                combined, chunk_size=CHUNK_TARGET_SIZE
            )
            if batch.strip()
        ]
        if not batches:
            # 全为空白片段时无法继续归并，直接失败而不是空转到 max_levels。
            return {"status": "error", "message": f"{operation}没有可归并的内容"}

        def reduce_batch(batch, level=level):
            level_name = f"{operation}第{level}层"
            for attempt in range(MAX_BLANK_MERGE_RETRIES + 1):
                result = _request_text_transformation(
                    batch,
                    system_prompt,
                    model,
                    temperature,
                    level_name,
                )
                content = _visible_merge_content(result)
                if content is not None:
                    return {"status": "success", "content": content}
                if result["status"] != "success":
                    return result
                if attempt < MAX_BLANK_MERGE_RETRIES:
                    app.logger.warning(
                        "%s 返回空白内容（第 %d/%d 次），重试该批",
                        level_name,
                        attempt + 1,
                        MAX_BLANK_MERGE_RETRIES + 1,
                    )
            # 上游反复只给空白：把该层判为失败，继续由上层决定是否降级，
            # 而不是把空白串当作归并结果返回（测试: 空白输出必须失败而不是成功）。
            return {"status": "error", "message": f"{operation}没有可归并的内容"}

        results = _map_with_bounded_workers(reduce_batch, batches)
        failed = [result for result in results if result["status"] != "success"]
        if failed:
            return failed[0]

        pending = [result["content"] for result in results]
        if len(pending) == 1:
            return {"status": "success", "content": pending[0]}

    return {
        "status": "error",
        "message": f"{operation}在 {max_levels} 层归并后仍未收敛",
    }


# 智能分块策略函数
def _split_text_intelligently(text, chunk_size=CHUNK_TARGET_SIZE):
    """Split text without losing characters, preferring semantic boundaries."""
    if (
        isinstance(chunk_size, bool)
        or not isinstance(chunk_size, int)
        or chunk_size < 1
    ):
        raise ValueError("chunk_size 必须是正整数")
    if not isinstance(text, str) or not text:
        return []
    if len(text) <= chunk_size:
        return [text]

    delimiters = ["。", "！", "？", "；", ";", "!", "?", "\n"]
    chunks = []
    start_index = 0

    while start_index < len(text):
        end_index = min(start_index + chunk_size, len(text))
        if end_index >= len(text):
            chunks.append(text[start_index:])
            break

        best_split_pos = max(
            (
                text.rfind(delimiter, start_index + 1, end_index)
                for delimiter in delimiters
            ),
            default=-1,
        )

        if best_split_pos > start_index:
            split_index = best_split_pos + 1
        else:
            # For unpunctuated/English text, prefer the last whitespace boundary.
            whitespace_pos = max(
                (text.rfind(char, start_index + 1, end_index) for char in (" ", "\t")),
                default=-1,
            )
            split_index = (
                whitespace_pos + 1 if whitespace_pos > start_index else end_index
            )

        chunks.append(text[start_index:split_index])
        start_index = split_index

    # Do not filter whitespace-only chunks: dropping one would mutate the source text.
    return chunks


def _get_last_sentence(text):
    if not isinstance(text, str) or not text.strip():
        return ""
    sentences = [
        part.strip()
        for part in re.split(r"(?<=[。？！；;!?\n])", text.strip())
        if part.strip()
    ]
    return sentences[-1] if sentences else text.strip()


def _optimize_chunk_with_retry(chunk_data):
    text_chunk = chunk_data["text"]
    # Preserve separator-only chunks exactly instead of sending meaningless
    # whitespace to an upstream model that may reject or erase it.
    if not text_chunk.strip():
        return {"status": "success", "content": text_chunk}
    context_sentence = chunk_data.get("context")
    messages = [{"role": "system", "content": HARDCODED_OPTIMIZATION_PROMPT}]
    if context_sentence:
        user_content = (
            f"为了保持上下文连贯，这是紧接在当前文本之前的最后一句话：\n---CONTEXT---\n{context_sentence}\n---END CONTEXT---\n\n"
            f"请仅校准并返回以下这段新的文本，不要在你的回答中重复上面的上下文内容：\n---TEXT TO CALIBRATE---\n{text_chunk}\n---END TEXT---"
        )
    else:
        user_content = text_chunk
    messages.append({"role": "user", "content": user_content})
    return _request_chat_completion(messages, CALIBRATION_MODEL, 0.1, "校准")


_CALIBRATION_SKIPPED_PREFIX = "校准已跳过"
_CALIBRATION_NOT_CONFIGURED_PREFIX = "校准服务未配置"


def _join_optimized_chunks(chunks, results):
    """Join calibrated chunks without gluing words split on whitespace.

    The extractor strips each upstream answer, so a chunk that ended with a
    space loses its separator; concatenating the next chunk then produces
    "betaBBB" for Latin text. Re-append the original trailing whitespace when
    the model's answer did not keep one.
    """
    parts = []
    for chunk, result in zip(chunks, results, strict=False):
        content = result.get("content") or ""
        parts.append(content)
        if chunk and chunk[-1].isspace() and content and not content[-1].isspace():
            parts.append(chunk[-1])
    return "".join(parts)


def _perform_text_optimization(raw_text_to_optimize):
    if not isinstance(raw_text_to_optimize, str) or not raw_text_to_optimize.strip():
        return "", "校准失败 (待校准文本为空)", False
    if len(raw_text_to_optimize) > MAX_TEXT_CHARS:
        return (
            raw_text_to_optimize,
            f"{_CALIBRATION_SKIPPED_PREFIX} (文本超过 {MAX_TEXT_CHARS} 个字符)",
            False,
        )

    config_error = _opt_configuration_error(CALIBRATION_MODEL, "校准")
    if config_error:
        opt_status_message = f"{_CALIBRATION_NOT_CONFIGURED_PREFIX} ({config_error})"
        app.logger.warning(
            "OPT API 配置不完整，跳过文本优化。原因: %s", opt_status_message
        )
        return raw_text_to_optimize, opt_status_message, False

    if len(raw_text_to_optimize) <= CHUNK_PROCESSING_THRESHOLD:
        app.logger.info("文本较短，直接进行单次校准...")
        result = _optimize_chunk_with_retry({"text": raw_text_to_optimize})
        if result["status"] == "success":
            return result["content"], "校准成功！", True
        return raw_text_to_optimize, f"校准失败 ({result['message']})", False

    app.logger.info("文本过长(%s 字)，启动分块并发校准...", len(raw_text_to_optimize))
    chunks = _split_text_intelligently(
        raw_text_to_optimize, chunk_size=CHUNK_TARGET_SIZE
    )
    tasks = []
    previous_context = None
    for chunk in chunks:
        tasks.append({"text": chunk, "context": previous_context})
        if chunk.strip():
            previous_context = _get_last_sentence(chunk) or previous_context
    processed_results = _map_with_bounded_workers(_optimize_chunk_with_retry, tasks)
    failed_chunks = [res for res in processed_results if res["status"] == "error"]
    if failed_chunks:
        first_error_message = failed_chunks[0]["message"]
        app.logger.warning(
            "校准过程中有块处理失败，回退到原始文本。失败原因: %s",
            first_error_message,
        )
        return raw_text_to_optimize, f"校准失败 ({first_error_message})", False
    full_optimized_text = _join_optimized_chunks(chunks, processed_results)
    app.logger.info("所有块均已成功校准并合并。")
    return full_optimized_text, "校准成功！", True


def _calibration_warning_code(opt_message):
    """Map the calibration status message to a stable ``x_warning.code``.

    「文本过长主动跳过」「没有配置」「上游失败」需要完全不同的处置方式，
    共用一个 ``calibration_failed`` 会把运维引向错误的排查方向。
    """
    message = opt_message or ""
    if message.startswith(_CALIBRATION_NOT_CONFIGURED_PREFIX):
        return "calibration_not_configured"
    if message.startswith(_CALIBRATION_SKIPPED_PREFIX):
        return "calibration_skipped"
    return "calibration_failed"


# 要点提取逻辑函数
def _summarize_chunk_with_retry(text_chunk):
    """
    使用PROMPT_SUMMARY_MAP prompt
    对每个文本块提取关键信息点
    输出格式：无序列表(bullet points)
    重试机制：失败时重试最多3次
    """
    return _request_text_transformation(
        text_chunk, PROMPT_SUMMARY_MAP, SUMMARY_MODEL, 0.1, "摘要Map阶段"
    )


# 后端核心处理流程
def _perform_summarization(text_to_summarize):
    input_error = _processing_error(text_to_summarize, "待总结文本")
    if input_error:
        return input_error

    config_error = _opt_configuration_error(SUMMARY_MODEL, "摘要")
    if config_error:
        return {"status": "error", "message": config_error, "status_code": 503}

    app.logger.info("开始总结任务: Map 阶段 - 并发提取要点...")
    # Step 1: 智能文本分块（_split_text_intelligently()）
    chunks = [
        chunk
        for chunk in _split_text_intelligently(
            text_to_summarize, chunk_size=CHUNK_TARGET_SIZE
        )
        if chunk.strip()
    ]
    if not chunks:
        return {
            "status": "error",
            "message": "待总结文本为空或分割失败",
            "status_code": 400,
        }
    # Step 2: Map阶段 - 并发要点提取（_summarize_chunk_with_retry()），按CHUNK_TARGET_SIZE（默认5000）字符分块，并发处理每个文本块
    map_results = _map_with_bounded_workers(_summarize_chunk_with_retry, chunks)
    failed_chunks = [res for res in map_results if res["status"] == "error"]
    if failed_chunks:
        first_error = failed_chunks[0]["message"]
        return {
            "status": "error",
            "message": f"提取要点失败 ({first_error})",
            "status_code": 502,
        }
    app.logger.info("Map 阶段成功。开始 Reduce 阶段 - 整合生成最终摘要...")
    # Step 3: Reduce阶段 - 分层整合最终摘要，避免归并内容再次超过上下文限制
    reduce_result = _reduce_text_fragments(
        [res["content"] for res in map_results],
        PROMPT_SUMMARY_REDUCE,
        SUMMARY_MODEL,
        0.2,
        "摘要Reduce阶段",
    )
    if reduce_result["status"] == "success":
        return {"status": "success", "summary": reduce_result["content"]}
    return {
        "status": "error",
        "message": f"整合摘要失败 ({reduce_result['message']})",
        "status_code": 502,
    }


# 笔记生成核心处理函数
def _perform_notes_generation(text_to_process):
    """
    生成笔记功能
    - 对短文本直接生成，对长文本进行分块并发处理和分层归并
    - 将每个原文块包裹在<待处理文本>标签内
    - 使用PROMPT_GENERATE_NOTES作为系统prompt
    - 设置temperature=0.2确保学术准确性
    - 包含重试机制
    """
    input_error = _processing_error(text_to_process, "待处理文本")
    if input_error:
        return input_error

    config_error = _opt_configuration_error(NOTES_MODEL, "笔记生成")
    if config_error:
        return {"status": "error", "message": config_error, "status_code": 503}

    app.logger.info("开始生成笔记，文本长度: %s 字符", len(text_to_process))

    chunks = [
        chunk
        for chunk in _split_text_intelligently(
            text_to_process, chunk_size=CHUNK_TARGET_SIZE
        )
        if chunk.strip()
    ]

    def generate_chunk(text_chunk):
        wrapped_text = f"<待处理文本>\n{text_chunk.strip()}\n</待处理文本>"
        return _request_text_transformation(
            wrapped_text, PROMPT_GENERATE_NOTES, NOTES_MODEL, 0.2, "笔记生成"
        )

    map_results = _map_with_bounded_workers(generate_chunk, chunks)
    failed_chunks = [result for result in map_results if result["status"] != "success"]
    if failed_chunks:
        return {**failed_chunks[0], "status_code": 502}

    if len(map_results) == 1:
        result = map_results[0]
    else:
        result = _reduce_text_fragments(
            [item["content"] for item in map_results],
            PROMPT_NOTES_REDUCE,
            NOTES_MODEL,
            0.2,
            "笔记归并",
        )
    if result["status"] == "success":
        return {"status": "success", "notes": result["content"]}
    return {**result, "status_code": 502}


# 上游可能随文本一起返回的时序/语种信息。只有确实存在的字段才会进入
# verbose_json 响应，避免凭空编造时间戳误导调用方。
_VERBOSE_METADATA_FIELDS = ("task", "language", "duration", "segments")


def _request_s2t_transcription(audio_file):
    """Call the upstream S2T API.

    Returns ``(text, metadata)``. ``metadata`` carries whatever timing/language
    information the upstream actually provided, so the OpenAI-compatible
    ``verbose_json`` response never has to fabricate data.
    """
    if not S2T_API_KEY:
        raise ServiceError("语音转录服务未配置 S2T_API_KEY", 503)
    if not _is_valid_http_url(S2T_API_URL):
        raise ServiceError("语音转录服务的 S2T_API_URL 无效", 503)
    if not S2T_MODEL:
        raise ServiceError("语音转录服务未配置模型名称", 503)
    if (
        not audio_file
        or not isinstance(audio_file.filename, str)
        or not audio_file.filename.strip()
    ):
        raise ServiceError("上传的音频文件名不能为空", 400)
    file_size = _uploaded_file_size(audio_file)
    if file_size == 0:
        raise ServiceError("上传的音频文件不能为空", 400)
    if file_size is not None and file_size > MAX_UPLOAD_BYTES:
        raise ServiceError(
            f"上传文件过大，最大支持 {MAX_UPLOAD_MB} MB", 413, file_too_large=True
        )

    files = {
        "file": (
            audio_file.filename,
            audio_file.stream,
            audio_file.mimetype or "application/octet-stream",
        )
    }
    payload = {"model": S2T_MODEL}
    headers = {"Authorization": f"Bearer {S2T_API_KEY}"}

    stream = audio_file.stream
    try:
        initial_position = stream.tell()
    except (AttributeError, OSError, ValueError):
        initial_position = None

    response = None
    last_exception = None
    last_cause = None
    for attempt in range(RETRY_ATTEMPTS):
        if attempt > 0 and initial_position is None:
            break
        if initial_position is not None:
            try:
                stream.seek(initial_position)
            except (AttributeError, OSError, ValueError):
                initial_position = None
                if attempt > 0:
                    break
        try:
            response = None
            response = requests.post(
                S2T_API_URL,
                files=files,
                data=payload,
                headers=headers,
                timeout=API_TIMEOUT_SECONDS,
                stream=True,
            )
            _read_bounded_upstream_body(response)
            last_exception = None
        except requests.exceptions.Timeout as exc:
            # 请求对象已不可用（正文可能只读了一半）：不能留到最后当成功响应解析。
            response = None
            last_exception = ServiceError("调用语音转录服务超时", 504)
            last_cause = exc
        except requests.exceptions.RequestException as exc:
            response = None
            last_exception = ServiceError(
                f"无法连接语音转录服务: {type(exc).__name__}", 502
            )
            last_cause = exc
        else:
            if 200 <= response.status_code < 300:
                break
            if response.status_code not in RETRYABLE_STATUS_CODES:
                break

        if initial_position is None:
            break
        if attempt < RETRY_ATTEMPTS - 1:
            time.sleep(_retry_delay(attempt, response))

    if response is None:
        if last_exception is not None:
            raise last_exception from last_cause
        raise ServiceError("语音转录服务请求失败", 502)
    if not 200 <= response.status_code < 300:
        details = _extract_api_error_message(response)
        raise ServiceError(
            f"语音转录服务返回错误 {response.status_code}: {details}", 502
        )

    try:
        data = response.json()
    except (ValueError, TypeError) as exc:
        raise ServiceError("语音转录服务返回了无效 JSON", 502) from exc
    transcription = data.get("text") if isinstance(data, dict) else None
    if not isinstance(transcription, str) or not transcription.strip():
        raise ServiceError("语音转录服务未能识别出有效文本", 502)
    metadata = (
        {field: data[field] for field in _VERBOSE_METADATA_FIELDS if field in data}
        if isinstance(data, dict)
        else {}
    )
    return transcription.strip(), metadata


def _transcribe_audio_file(audio_file):
    """Return only the transcribed text (Web UI and ``json``/``text`` formats)."""
    text, _metadata = _request_s2t_transcription(audio_file)
    return text


def _transcribe_audio_verbose(audio_file):
    """Return the transcription plus upstream timing metadata for ``verbose_json``."""
    return _request_s2t_transcription(audio_file)


def _build_verbose_payload(metadata):
    """Shape upstream metadata into the OpenAI ``verbose_json`` extra fields.

    只透传上游真实给出的信息：``segments`` 缺失时返回空数组而不是伪造分段，
    ``duration`` 非数值时直接省略，调用方可用字段是否存在判断精度。
    """
    segments = metadata.get("segments")
    task = metadata.get("task")
    language = metadata.get("language")
    payload = {
        "task": task if isinstance(task, str) and task else "transcribe",
        "language": language if isinstance(language, str) and language else "unknown",
        "segments": segments if isinstance(segments, list) else [],
    }
    duration = metadata.get("duration")
    if (
        isinstance(duration, (int, float))
        and not isinstance(duration, bool)
        and math.isfinite(duration)
    ):
        payload["duration"] = float(duration)
    return payload


# =============================================================
# --- Web UI 页面服务路由 ---
# =============================================================
@app.route("/")
def index():
    features = _feature_configuration()
    return render_template(
        "index.html",
        max_upload_bytes=MAX_UPLOAD_BYTES,
        max_upload_mb=MAX_UPLOAD_MB,
        max_text_chars=MAX_TEXT_CHARS,
        s2t_configured=features["s2t"],
        calibration_configured=features["calibration"],
        summary_configured=features["summary"],
        notes_configured=features["notes"],
        repository_url=REPOSITORY_URL,
    )


@app.route("/style.css")
def legacy_style():
    """Keep the pre-namespaced stylesheet URL working for existing bookmarks."""
    return app.send_static_file("style.css")


@app.route("/script.js")
def legacy_script():
    return app.send_static_file("script.js")


@app.route("/favicon.svg")
def legacy_favicon():
    return app.send_static_file("favicon.svg")


@app.route("/healthz")
def healthcheck():
    features = _feature_configuration()
    return jsonify(
        {
            "status": "ok",
            "s2t_configured": features["s2t"],
            "optimization_configured": any(
                features[name] for name in ("calibration", "summary", "notes")
            ),
            "calibration_configured": features["calibration"],
            "summary_configured": features["summary"],
            "notes_configured": features["notes"],
            "max_upload_mb": MAX_UPLOAD_MB,
            "max_text_chars": MAX_TEXT_CHARS,
        }
    )


@app.after_request
def add_security_headers(response):
    """Apply baseline browser hardening without changing API payloads."""
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "font-src 'self'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    )
    return response


# --- /api/ 跨站请求防护 ---
# /api/* 只服务自带前端且没有 token 鉴权，浏览器里任意网页都能 POST 过来
# （multipart / 表单属于 CORS「简单请求」，不触发预检，服务端没有 CORS 头也拦不住）。
# 因此按 Origin 白名单拦截跨站调用，避免替攻击者消耗 S2T / OPT 上游配额。
_WILDCARD_LISTEN_HOSTS = {"0.0.0.0", "::", "*"}
_LOOPBACK_ORIGIN_HOSTS = {"127.0.0.1", "localhost", "::1"}
# 同主机不同端口是不同来源，比较时必须带上端口；缺省端口按协议补全。
_DEFAULT_ORIGIN_PORTS = {"http": 80, "https": 443}


def _is_ip_literal(host):
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _origin_variants(host, port=None):
    """Trusted origins for a host: pinned to ``port``, else the usual defaults."""
    ports = {port} if port else {*_DEFAULT_ORIGIN_PORTS.values(), SERVER_PORT}
    return {
        (scheme, host, candidate)
        for scheme in _DEFAULT_ORIGIN_PORTS
        for candidate in ports
    }


def _split_host_port(value):
    """Return ``(host, port)`` from ``host[:port]``; ``(None, None)`` if invalid."""
    try:
        parsed = urlparse(f"//{value or ''}")
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None, None
    return (host.lower() if host else None), port


def _parse_origin(origin):
    """Normalise an ``Origin`` header into ``(scheme, host, port)``.

    Returns ``None`` when the value cannot be attributed to a single page:
    ``Origin: null``, malformed values, and multi-valued headers (embedded
    comma or whitespace) — browsers never send those, so a lenient parse would
    only widen the whitelist for whoever crafts the header by hand.
    """
    if not isinstance(origin, str) or not origin:
        return None
    if "," in origin or any(char.isspace() for char in origin):
        return None
    try:
        parsed = urlparse(origin)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in _DEFAULT_ORIGIN_PORTS or not host:
        return None
    return scheme, host.lower(), port or _DEFAULT_ORIGIN_PORTS[scheme]


def _trusted_origins():
    """Origins allowed to POST to ``/api/*`` from a browser.

    Loopback, the configured listen address, and any entry in
    ``ALLOWED_ORIGIN_HOSTS`` for reverse-proxy deployments where the page and
    the API are served from different origins. Entries may be a bare host
    (trusted on the listen port and on the scheme's default port) or a full
    ``scheme://host[:port]`` origin pinned to one scheme/port pair.

    The port the browser used is not always ``SERVER_PORT``: ``-p 8080:5000``
    publishes the container port as 8080 and a TLS proxy terminates 443 in
    front of it. So the port of the request ``Host`` header is trusted too, but
    only when its hostname is already trusted — inventing ``Host: evil.example``
    must not widen the whitelist. Loopback additionally trusts 80/443, where a
    local proxy or port mapping typically exposes the page.

    When ``HOST`` is a wildcard (0.0.0.0/::), a request host is trusted only if
    it is an IP literal. DNS-rebinding pages always present a domain name, so
    trusting ``request.host`` unconditionally would re-open the cross-site
    guard they are meant to bypass.
    """
    origins = set()
    trusted_hosts = set()
    request_host, request_port = _split_host_port(request.host)

    for host in _LOOPBACK_ORIGIN_HOSTS:
        trusted_hosts.add(host)
        # 缺省端口 80/443 之外还包含实际监听端口。
        origins.update(_origin_variants(host))

    configured = _text_env("ALLOWED_ORIGIN_HOSTS") or ""
    for entry in configured.split(","):
        entry = entry.strip().lower()
        if not entry:
            continue
        if "://" in entry:
            # 完整来源只放行它自己，不再连带信任该主机的其他端口。
            origin = _parse_origin(entry)
            if origin is not None:
                origins.add(origin)
            continue
        host, port = _split_host_port(entry)
        if not host:
            continue
        if port:
            # 显式端口同样是精确匹配，不参与请求 Host 端口的扩展。
            origins.update(_origin_variants(host, port))
            continue
        trusted_hosts.add(host)
        origins.update(_origin_variants(host))

    listen_host = (HOST or "").lower()
    if listen_host and listen_host not in _WILDCARD_LISTEN_HOSTS:
        trusted_hosts.add(listen_host)
        origins.update(_origin_variants(listen_host, SERVER_PORT))
    elif request_host and _is_ip_literal(request_host):
        trusted_hosts.add(request_host)
        origins.update(_origin_variants(request_host, SERVER_PORT))

    if request_port and request_host in trusted_hosts:
        origins.update(
            (scheme, request_host, request_port) for scheme in _DEFAULT_ORIGIN_PORTS
        )
    return origins


def _is_cross_site_origin(origin):
    """True when ``Origin`` names an origin this service does not serve.

    A missing ``Origin`` (curl, scripts, same-origin GET) is not cross-site.
    ``Origin: null`` (file://, sandboxed iframe) cannot be attributed to a
    trusted page and is therefore treated as cross-site.
    """
    if not origin:
        return False
    parsed_origin = _parse_origin(origin)
    if parsed_origin is None:
        return True
    return parsed_origin not in _trusted_origins()


def _escape_log_text(value, limit=120):
    """Sanitize client-controlled text before it reaches a log sink.

    Only escaping CR/LF is not enough: ``%1B`` / ``%0B`` / ``%0C`` decode to
    real control characters and can drive ANSI sequences (or fake a line
    break) in whatever tails or renders the log file.
    """
    text = str(value or "")
    escaped = []
    used = 0
    for char in text:
        if char == "\r":
            piece = "\\r"
        elif char == "\n":
            piece = "\\n"
        elif char.isprintable():
            piece = char
        else:
            piece = f"\\x{ord(char):02x}"
        # 按输出长度截断：控制字符转义后会膨胀到 4~6 倍，只截输入会让
        # MAX_UPSTREAM_ERROR_CHARS 失去「回显上限」的意义。
        if used + len(piece) > limit:
            break
        escaped.append(piece)
        used += len(piece)
    return "".join(escaped)


def _rate_limited_response(retry_after):
    response = jsonify(
        _error_payload("Too many requests. Please retry later.", "rate_limit_error")
    )
    response.status_code = 429
    response.headers["Retry-After"] = str(retry_after)
    return response


@app.before_request
def guard_api_surface():
    """Reject cross-site browser writes to the unauthenticated ``/api/*`` surface."""
    if not request.path.startswith("/api/"):
        return None
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return None
    origin = request.headers.get("Origin")
    if _is_cross_site_origin(origin):
        # 守卫注册在限流之前：不在这里补一次计数，被拒绝的跨站请求就能以
        # 连接速率无上限地写 WARNING 日志（拒绝路径反而绕过限流）。
        limit = _effective_rate_limit()
        if limit > 0:
            retry_after = _RATE_LIMITER.hit(_client_rate_limit_key(), limit)
            if retry_after:
                return _rate_limited_response(retry_after)
        # Origin 是客户端原文，日志前裁断并转义控制字符，避免伪造日志行。
        safe_origin = _escape_log_text(origin)
        # request.path 已被服务端百分号解码，%0A/%0D 会变成真实换行；同样是
        # 客户端可控文本，必须与 Origin 一样裁断转义后再进日志。
        safe_path = _escape_log_text(request.path)
        app.logger.warning(
            "已拦截跨站 %s %s 请求（Origin=%s）",
            request.method,
            safe_path,
            safe_origin,
        )
        return jsonify(
            _error_payload(
                "跨站请求已被拒绝：/api/ 仅允许本机页面调用。",
                "invalid_request_error",
                "cross_site_rejected",
            )
        ), 403
    return None


# =============================================================
# --- OpenAI 兼容 API 路由 ---
# =============================================================
def _effective_rate_limit():
    """Resolve the per-minute limit, tolerating invalid runtime overrides.

    Runtime config overrides are validated here as well: negatives, non-numeric
    values and values above ``RATE_LIMIT_MAX_PER_MINUTE`` fall back to the
    import-time value instead of disabling or exploding the limiter.
    """
    raw_value = app.config.get("RATE_LIMIT_PER_MINUTE", RATE_LIMIT_PER_MINUTE)
    if isinstance(raw_value, bool):
        # bool 是 int 的子类，但 True/False 语义上不是合法阈值。
        return RATE_LIMIT_PER_MINUTE
    try:
        value = int(raw_value)
    except (TypeError, ValueError, OverflowError):
        # 运行期覆盖写错不该把每个请求都变成 500，直接退回导入期的合法值。
        return RATE_LIMIT_PER_MINUTE
    if not 0 <= value <= RATE_LIMIT_MAX_PER_MINUTE:
        return RATE_LIMIT_PER_MINUTE
    return value


@app.before_request
def limit_json_request_body():
    """Bound JSON bodies for text endpoints before Flask buffers them.

    The view-level ``MAX_TEXT_CHARS`` check only runs after the body is parsed,
    so this per-request cap rejects oversized payloads first. A JSON-escaped
    BMP code point costs at most 6 bytes and a surrogate pair (one Python
    character) up to 12 bytes, so the estimate uses 12; the slack covers the
    field name/braces around the text. The operator's global
    ``MAX_CONTENT_LENGTH`` still wins when it is the stricter of the two.
    """
    if request.method == "POST" and request.path in JSON_BODY_PATHS:
        text_body_limit = (
            MAX_TEXT_CHARS * JSON_BODY_BYTES_PER_CHAR + JSON_BODY_SLACK_BYTES
        )
        global_limit = app.config.get("MAX_CONTENT_LENGTH")
        if isinstance(global_limit, int) and global_limit > 0:
            text_body_limit = min(text_body_limit, global_limit)
        request.max_content_length = text_body_limit


@app.before_request
def check_openai_auth():
    if request.path.startswith("/v1/"):
        if not API_ACCESS_TOKEN:
            app.logger.warning(
                "API 被调用，但环境变量 API_ACCESS_TOKEN 未设置，拒绝访问。"
            )
            return jsonify(
                _error_payload(
                    "API access is not configured on the server.", "server_error"
                )
            ), 503
        auth_header = request.headers.get("Authorization", "")
        scheme, separator, token = auth_header.partition(" ")
        if not separator or scheme.lower() != "bearer" or not token.strip():
            return jsonify(
                _error_payload(
                    "Authorization header is missing or invalid.",
                    "invalid_request_error",
                )
            ), 401
        if not hmac.compare_digest(
            token.strip().encode("utf-8", "surrogatepass"),
            API_ACCESS_TOKEN.encode("utf-8", "surrogatepass"),
        ):
            return jsonify(
                _error_payload("Incorrect API key provided.", "invalid_request_error")
            ), 401
    # 非 /v1/ 路径不做鉴权，显式返回 None 让 Flask 继续处理后续 hook 与视图。
    return None


@app.before_request
def enforce_rate_limit():
    """Throttle proxy endpoints so one client cannot drain upstream quota.

    注册在 ``check_openai_auth`` 之后：未通过 /v1 令牌校验的请求不会先消耗
    共享的限流桶（否则任意网页用一个简单请求就能把受害者的 /api 额度打空）。
    """
    if not request.path.startswith(("/api/", "/v1/")):
        return None
    limit = _effective_rate_limit()
    if limit <= 0:
        return None
    retry_after = _RATE_LIMITER.hit(_client_rate_limit_key(), limit)
    if not retry_after:
        return None
    return _rate_limited_response(retry_after)


@app.route("/v1/models", methods=["GET"])
def list_models():
    return jsonify(
        {
            "object": "list",
            "data": [
                {
                    "id": MODEL_CALIBRATE,
                    "object": "model",
                    "created": MODEL_CREATED_AT,
                    "owned_by": "Qianxia666",
                },
                {
                    "id": MODEL_SUMMARIZE,
                    "object": "model",
                    "created": MODEL_CREATED_AT,
                    "owned_by": "Qianxia666",
                },
            ],
        }
    )


@app.route("/v1/audio/transcriptions", methods=["POST"])
def openai_audio_transcriptions():
    if "file" not in request.files:
        return jsonify(
            _error_payload("No audio file was provided.", "invalid_request_error")
        ), 400
    audio_file = request.files["file"]
    model_requested = request.form.get("model")
    response_format = request.form.get("response_format") or "json"
    if response_format not in {"json", "text", "verbose_json"}:
        return jsonify(
            _error_payload(
                f"Response format '{response_format}' is not supported. "
                "Use 'json', 'text', or 'verbose_json'.",
                "invalid_request_error",
            )
        ), 400
    if not model_requested or model_requested not in [MODEL_CALIBRATE, MODEL_SUMMARIZE]:
        message = f"Model '{model_requested}' is not supported. Use '{MODEL_CALIBRATE}' or '{MODEL_SUMMARIZE}'."
        return jsonify(_error_payload(message, "invalid_request_error")), 400

    try:
        if response_format == "verbose_json":
            raw_transcription, verbose_metadata = _transcribe_audio_verbose(audio_file)
        else:
            raw_transcription, verbose_metadata = _transcribe_audio_file(audio_file), {}
    except ServiceError as exc:
        if exc.status_code in {400, 413}:
            error_type = "invalid_request_error"
            error_code = "file_too_large" if exc.status_code == 413 else "invalid_file"
        else:
            error_type = "upstream_error"
            error_code = "s2t_failed"
        # 只有本地单文件超限才换成统一的英文 MB 文案；上游自己返回的 413
        # 可能来自时长/额度限制，套用本地上限会误导调用方。
        message = OPENAI_FILE_TOO_LARGE_MESSAGE if exc.file_too_large else str(exc)
        return jsonify(_error_payload(message, error_type, error_code)), exc.status_code

    calibrated_text, opt_message, is_calibrated = _perform_text_optimization(
        raw_transcription
    )
    final_response = {"text": calibrated_text if is_calibrated else raw_transcription}
    calibration_code = _calibration_warning_code(opt_message)
    summary_text = None

    if model_requested == MODEL_CALIBRATE:
        if not is_calibrated:
            final_response["x_warning"] = {
                "code": calibration_code,
                "message": f"Text optimization failed. Returning raw transcription. Reason: {opt_message}",
            }
    else:
        summary_source = calibrated_text if is_calibrated else raw_transcription
        summary_result = _perform_summarization(summary_source)
        if summary_result["status"] == "success":
            final_response["text"] = summary_result["summary"]
            summary_text = summary_result["summary"]
            if not is_calibrated:
                final_response["x_warning"] = {
                    "code": f"{calibration_code}_in_summary_workflow",
                    "message": (
                        "Calibration failed. Summary was generated from the raw "
                        f"transcription. Reason: {opt_message}"
                    ),
                }
        elif summary_result.get("status_code") in {413, 502, 503}:
            # 没有产出摘要时不能 200 + 原文：调用方会把原文当成摘要消费。
            # 只有「摘要已生成、但校准降级」才适合 200 + x_warning。
            # 413 是调用方输入过长，不能标成 upstream_error（会诱导无意义重试）。
            status_code = summary_result["status_code"]
            if status_code == 413:
                error_type, error_code = "invalid_request_error", "text_too_large"
            else:
                error_type, error_code = "upstream_error", "summarization_failed"
            return jsonify(
                _error_payload(summary_result["message"], error_type, error_code)
            ), status_code
        else:
            calibration_detail = (
                "" if is_calibrated else f" Calibration also failed: {opt_message}."
            )
            final_response["x_warning"] = {
                "code": "summarization_failed",
                "message": (
                    "Summarization failed. Returning the best available "
                    f"transcription. Reason: {summary_result['message']}."
                    f"{calibration_detail}"
                ),
            }

    if response_format == "text":
        response = Response(final_response["text"], mimetype="text/plain")
        # text 响应没有 JSON body，降级信号只能放响应头，否则调用方
        # 无法知道「已校准」模型实际返回的是未校准原文。
        warning = final_response.get("x_warning")
        if isinstance(warning, dict) and warning.get("code"):
            response.headers["X-Warning-Code"] = str(warning["code"])
        return response
    if response_format == "verbose_json":
        verbose_payload = _build_verbose_payload(verbose_metadata)
        if summary_text is not None:
            # text 已经换成摘要，segments 仍是逐字稿分段：两者不同源，
            # 一起返回会让客户端把原文分段对应到摘要文本上。
            verbose_payload["segments"] = []
        final_response.update(verbose_payload)
    return jsonify(final_response)


# =============================================================
# ---  Web UI 数据接口路由API ---
# =============================================================
@app.route("/api/transcribe", methods=["POST"])
def transcribe_and_optimize_audio():
    app.logger.info("--- [Transcribe] 请求开始 ---")
    audio_file = request.files.get("audio_file")
    if not audio_file:
        app.logger.warning("[Transcribe] 请求中缺少音频文件。")
        return jsonify(_error_payload("缺少上传的音频文件")), 400

    try:
        app.logger.info("[Transcribe] 正在调用 S2T API: %s", _url_for_log(S2T_API_URL))
        start_time = time.time()
        raw_transcription = _transcribe_audio_file(audio_file)
        end_time = time.time()
        app.logger.info(
            "[Transcribe] S2T API 响应完毕. 耗时: %.2f 秒.", end_time - start_time
        )
        app.logger.info("[Transcribe] S2T 文本获取成功.")
    except ServiceError as exc:
        app.logger.error("[Transcribe] 错误: %s", exc)
        return jsonify(_error_payload(str(exc))), exc.status_code

    app.logger.info("[Transcribe] 正在调用文本优化...")
    final_transcription, opt_message, is_calibrated = _perform_text_optimization(
        raw_transcription
    )
    app.logger.info("[Transcribe] 文本优化完成. 状态: %s", opt_message)

    if is_calibrated:
        final_status_message = "转录完成，校准成功！"
    elif opt_message.startswith(
        (_CALIBRATION_SKIPPED_PREFIX, _CALIBRATION_NOT_CONFIGURED_PREFIX)
    ):
        final_status_message = f"转录完成（{opt_message}）"
    else:
        final_status_message = f"转录完成，但{opt_message}"

    app.logger.info("[Transcribe] 请求处理完毕，正在返回结果。")
    return jsonify(
        {
            "status": "success",
            "transcription": final_transcription,
            "raw_transcription": raw_transcription,
            "calibration_message": final_status_message,
            "is_calibrated": is_calibrated,
        }
    )


@app.route("/api/recalibrate", methods=["POST"])
def recalibrate_text():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or "raw_transcription" not in data:
        return jsonify(_error_payload("请求体无效或缺少 raw_transcription 字段")), 400
    try:
        raw_text = _validate_text(data.get("raw_transcription"), "需要重新校准的文本")
    except ServiceError as exc:
        return jsonify(_error_payload(str(exc))), exc.status_code
    calibrated_text, calibration_status_msg, calibration_success = (
        _perform_text_optimization(raw_text)
    )
    return jsonify(
        {
            "status": "success",
            "transcription": calibrated_text,
            "calibration_message": calibration_status_msg,
            "is_calibrated": calibration_success,
        }
    )


@app.route("/api/summarize", methods=["POST"])
def summarize_text():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or "text_to_summarize" not in data:
        return jsonify(_error_payload("请求体无效或缺少 'text_to_summarize' 字段")), 400
    try:
        text = _validate_text(data.get("text_to_summarize"), "待总结的文本")
    except ServiceError as exc:
        return jsonify(_error_payload(str(exc))), exc.status_code
    result = _perform_summarization(text)
    if result["status"] == "success":
        return jsonify({"summary": result["summary"]})
    return jsonify(_error_payload(result["message"])), result.get("status_code", 502)


@app.route("/api/generatenote", methods=["POST"])
def generate_notes():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or "text_to_process" not in data:
        return jsonify(_error_payload("请求体无效或缺少 'text_to_process' 字段")), 400

    try:
        text = _validate_text(data.get("text_to_process"), "待处理的文本")
    except ServiceError as exc:
        return jsonify(_error_payload(str(exc))), exc.status_code

    app.logger.info("收到笔记生成请求，文本长度: %s 字符", len(text))

    result = _perform_notes_generation(text)
    if result["status"] == "success":
        return jsonify({"status": "success", "notes": result["notes"]})
    return jsonify(_error_payload(result["message"])), result.get("status_code", 502)


@app.errorhandler(413)
def request_entity_too_large(_error):
    if request.path.startswith("/v1/"):
        return jsonify(
            _error_payload(
                OPENAI_FILE_TOO_LARGE_MESSAGE,
                "invalid_request_error",
                "file_too_large",
            )
        ), 413
    if request.path.startswith("/api/"):
        # /api/ 文本接口的正文上限由 limit_json_request_body 按字符数预估，
        # 这里只给出统一的超限提示，不再重复具体数值以免与上传限制混淆。
        return jsonify(
            _error_payload(
                "请求体过大，超出服务器允许的上限。",
                "invalid_request_error",
                "request_too_large",
            )
        ), 413
    # 页面路由仍走 Flask 的 HTML 错误响应，避免浏览器拿到 JSON。
    return _error


@app.errorhandler(404)
def api_not_found(_error):
    if request.path.startswith(("/api/", "/v1/")):
        return jsonify(
            _error_payload(
                "The requested API endpoint was not found.", "invalid_request_error"
            )
        ), 404
    return _error


@app.errorhandler(405)
def api_method_not_allowed(_error):
    if request.path.startswith(("/api/", "/v1/")):
        return jsonify(
            _error_payload(
                "The HTTP method is not allowed for this endpoint.",
                "invalid_request_error",
            )
        ), 405
    return _error


@app.errorhandler(400)
def api_bad_request(_error):
    if request.path.startswith(("/api/", "/v1/")):
        return jsonify(
            _error_payload("The request could not be parsed.", "invalid_request_error")
        ), 400
    return _error


@app.errorhandler(500)
def api_internal_error(error):
    """Keep API routes JSON-shaped even when an unexpected exception escapes."""
    app.logger.exception("未处理的异常: %s", error)
    if request.path.startswith(("/api/", "/v1/")):
        return jsonify(
            _error_payload("The server encountered an internal error.", "server_error")
        ), 500
    return error


# --- 主程序启动入口 ---
def _log_startup_configuration():
    """Report the effective configuration once, through the app logger."""
    app.logger.info("--- S2T 配置检查 ---")
    if not S2T_API_KEY:
        app.logger.warning("环境变量 S2T_API_KEY 未设置。")
    if not _is_valid_http_url(S2T_API_URL):
        app.logger.warning(
            "环境变量 S2T_API_URL 格式不正确: %s。", _url_for_log(S2T_API_URL)
        )

    app.logger.info("--- OPT 配置检查 ---")
    dedicated_models_configured = any((CALIBRATION_MODEL, SUMMARY_MODEL, NOTES_MODEL))
    opt_configured_for_check = bool(
        OPT_API_KEY or OPT_MODEL or dedicated_models_configured
    )
    if opt_configured_for_check:
        if not OPT_API_KEY:
            app.logger.warning("环境变量 OPT_API_KEY 未设置，文本优化功能将无法使用。")
        if not _is_valid_http_url(OPT_API_URL):
            app.logger.warning(
                "环境变量 OPT_API_URL (%s) 无效或格式不正确。",
                _url_for_log(OPT_API_URL),
            )
        if OPT_API_KEY and not OPT_MODEL and not dedicated_models_configured:
            app.logger.warning("已设置 OPT_API_KEY 但未设置任何文本处理模型。")

        app.logger.info("--- 功能专用模型配置检查 ---")
        calibration_custom = _text_env("CALIBRATION_MODEL") is not None
        summary_custom = _text_env("SUMMARY_MODEL") is not None
        notes_custom = _text_env("NOTES_MODEL") is not None

        if calibration_custom:
            app.logger.info("✓ 校准功能使用专用模型: %s", CALIBRATION_MODEL)
        else:
            app.logger.info(
                "✓ 校准功能使用默认模型: %s (来自 OPT_MODEL)", CALIBRATION_MODEL
            )

        if summary_custom:
            app.logger.info("✓ 摘要功能使用专用模型: %s", SUMMARY_MODEL)
        else:
            app.logger.info(
                "✓ 摘要功能使用默认模型: %s (来自 OPT_MODEL)", SUMMARY_MODEL
            )

        if notes_custom:
            app.logger.info("✓ 笔记功能使用专用模型: %s", NOTES_MODEL)
        else:
            app.logger.info("✓ 笔记功能使用默认模型: %s (来自 OPT_MODEL)", NOTES_MODEL)
    else:
        app.logger.info("OPT 服务未配置，校准、总结和笔记生成功能将不可用。")

    app.logger.info("--- API 封装功能检查 ---")
    if not API_ACCESS_TOKEN:
        app.logger.warning(
            "环境变量 API_ACCESS_TOKEN 未设置或为空，API 封装功能将无法通过认证。"
        )
    else:
        app.logger.info("API 封装功能已启用。")

    display_host = f"[{HOST}]" if ":" in HOST else HOST
    app.logger.info("服务器正在启动，监听 http://%s:%s", display_host, SERVER_PORT)
    if HOST in _WILDCARD_LISTEN_HOSTS:
        app.logger.warning(
            "提示: 当前监听所有网卡，局域网内其他机器可访问页面（/api/* 无 token 鉴权，"
            "仅按 Origin 白名单拦截浏览器跨站请求）；如需公网暴露请置于反向代理之后并配置 API_ACCESS_TOKEN。"
        )


if __name__ == "__main__":
    _log_startup_configuration()
    serve(
        app,
        host=HOST,
        port=SERVER_PORT,
        threads=SERVER_THREADS,
        channel_timeout=SERVER_CHANNEL_TIMEOUT_SECONDS,
        connection_limit=SERVER_CONNECTION_LIMIT,
        max_request_body_size=WAITRESS_MAX_REQUEST_BODY_BYTES,
    )
