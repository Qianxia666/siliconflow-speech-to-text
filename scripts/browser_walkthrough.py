"""P3 浏览器走查脚本（可复现，落盘于仓库内）。

用途
----
1. 三档视口（375 / 768 / 1440）真实渲染走查：console error / warning、pageerror、
   请求失败、横向溢出与越界元素、可聚焦控件的可访问名称、Tab 行走顺序与焦点环。
2. 缺陷 B 专项：`.stage-ops` 内部横向裁切量（scrollWidth - clientWidth）、是否仍有
   隐藏滚动条、最后一个子元素 `offsetLeft + offsetWidth` 是否越过容器内容宽度、
   每个子元素是否被裁切、按钮排布行数（判断是否已换行）。
3. 缺陷 D 专项：`pre#transcriptionResult` 的 `role` / `aria-label` / `aria-labelledby`、
   推导出的可访问名，以及是否与父 `#resultContent[role=tabpanel]` 的 aria-label 撞名。

判据（D5 改造后）
-----------------
- 主判据：`pageerror`（未捕获异常 / 未处理 rejection）必须为 0。
- `console.error` 只统计「预期之外」的条目：`script.js` 5 处 catch 分支的诊断日志
  （见 `BUSINESS_ERROR_PREFIXES`）与 Chromium 对 >=400 响应的自动打点不算失败。
- `console_error_count` 仍保留原始条数，仅供对照历史数据，不参与判定。
- `pageerror` 不做任何豁免：页面级未捕获异常永远是缺陷。业务错误是以
  `console.error` 形式由 `catch` 分支打出来的（5 处前缀见
  `BUSINESS_ERROR_PREFIXES`），才可能属预期；一旦某个 `catch` 漏了 `await`
  或抛在 `catch` 之外，就会走 `pageerror` 通道，必须判红。
- 退出码：0 = 全绿；1 = 有条目失败（`failures` 计数见 `totals`/`failures`）。

用法
----
    cd <仓库根目录>
    PORT=5099 ./.venv/bin/python app.py > /tmp/p3_server.log 2>&1 &
    ./.venv/bin/python scripts/browser_walkthrough.py            # 三档视口走查
    ./.venv/bin/python scripts/browser_walkthrough.py --states    # 7 态走查
    ./.venv/bin/python scripts/browser_walkthrough.py --states \
        --inject-pageerror    # 反向验证判据没被写废（注入未捕获异常，必须退出 1）

输出
----
- 终端：每档一段摘要 + 缺陷 B 明细
- findings/browser_walkthrough.json：机器可读全量结果（前后对比用）
- findings/shots/p3_<label>.png：整页截图

注意：本脚本只做只读观测，不修改源码；除首次进入页面外不触发任何写操作。
"""

import argparse
import io
import json
import os
import pathlib
import sys
import time
import wave

from playwright.sync_api import sync_playwright

BASE = os.environ.get("P3_BASE", "http://127.0.0.1:5099")
VIEWPORTS = [("375x812", 375, 812), ("768x1024", 768, 1024), ("1440x900", 1440, 900)]
CHROME = os.environ.get("P3_CHROME") or None
ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT_JSON = ROOT / "findings" / "browser_walkthrough.json"
OUT_STATES_JSON = ROOT / "findings" / "browser_walkthrough_states.json"
SHOT_DIR = ROOT / "findings" / "shots"

# `static/script.js` 的 5 处 console.error 全部位于 catch 分支，且都配套用户可见反馈
# （转录 467 / 重新校准 497 / 生成摘要 528 / 生成笔记 560 / 复制 613），属预期诊断日志。
# 它们出现在 console 通道属于正常行为，不能当成未捕获异常。
BUSINESS_ERROR_PREFIXES = (
    "转录错误:",
    "重新校准错误:",
    "生成摘要错误:",
    "生成笔记错误:",
    "无法复制文本:",
)
# Chromium 对 >=400 响应的自动打点：location.lineNumber 恒为 0，文本固定以此开头。
RESOURCE_ERROR_MARKER = "Failed to load resource"


def is_expected_error(entry: dict) -> bool:
    """判断一条 console error 是否属「预期内」，是则不应计入失败。

    - 资源加载失败：Chromium 自动生成（line == 0 且含 RESOURCE_ERROR_MARKER），
      与前端代码无关，网络/上游 4xx-5xx 必然触发；
    - 业务诊断日志：`static/script.js` catch 分支主动打印，前缀见
      BUSINESS_ERROR_PREFIXES，均已配套用户可见的错误提示。
    其余（例如脚本语法错误、第三方库抛错、未知来源的打点）一律视为预期之外。
    """
    text = entry.get("text") or ""
    if entry.get("line") == 0 and RESOURCE_ERROR_MARKER in text:
        return True
    return text.startswith(BUSINESS_ERROR_PREFIXES)


def classify_console(entries: list[dict]) -> tuple[list[dict], list[dict]]:
    """把 console 条目分成 (预期内 error, 预期之外 error)。

    三档视口走查与 7 态走查共用这一处判据：判据抄两份，迟早有一份被改废。
    """
    errors = [c for c in entries if c.get("type") == "error"]
    expected = [c for c in errors if is_expected_error(c)]
    unexpected = [c for c in errors if not is_expected_error(c)]
    return expected, unexpected


STATE_ORDER = ("idle", "上传", "busy", "成功", "业务错误", "网络错误", "清空")
STATE_VIEWPORT = (1440, 900)


def silent_wav() -> bytes:
    """内存里造一段 0.1s 静音 WAV：只为触发 input 的 change 事件，不落盘。"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(8000)
        f.writeframes(b"\x00\x00" * 400)
    return buf.getvalue()


def run_state_walk(browser, probe_pageerror: bool = False) -> tuple[dict, int]:
    """跑 7 态并判据，返回 (每态明细, 失败计数)。

    每态只判「本态新增」的 console / pageerror：前几态的日志不污染后几态。
    `expected_floor` 是「预期内 error 至少要有几条」，用来防止豁免规则空转
    （业务错误态一条日志都没打出来时，判据其实没被验证过，同样算失败）。
    """
    console: list[dict] = []
    pageerrors: list[str] = []
    states: dict[str, dict] = {}
    marks = {"console": 0, "pageerror": 0}
    failures = 0
    wav = {"name": "walkthrough.wav", "mimeType": "audio/wav", "buffer": silent_wav()}

    ctx = browser.new_context(
        viewport={"width": STATE_VIEWPORT[0], "height": STATE_VIEWPORT[1]},
        device_scale_factor=1,
    )
    page = ctx.new_page()
    page.on(
        "console",
        lambda m: console.append(
            {
                "type": m.type,
                "text": m.text,
                "url": m.location.get("url", ""),
                "line": m.location.get("lineNumber"),
            }
        ),
    )
    page.on("pageerror", lambda e: pageerrors.append(str(e)))

    def ok_transcribe(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "status": "success",
                    "transcription": "走查转录文本。",
                    "raw_transcription": "走查原始文本",
                    "calibration_message": "转录完成。",
                    "is_calibrated": True,
                },
                ensure_ascii=False,
            ),
        )

    def err_transcribe(route):
        route.fulfill(
            status=502,
            content_type="application/json",
            body=json.dumps({"error": "上游语音服务返回 502"}, ensure_ascii=False),
        )

    def slow_transcribe(route):
        time.sleep(1.0)  # 让「转录中」态停留足够长，能稳定抓到 busy 现场
        ok_transcribe(route)

    def snap(name: str, expected_floor: int = 0) -> None:
        nonlocal failures
        fresh = console[marks["console"] :]
        fresh_pageerrors = pageerrors[marks["pageerror"] :]
        marks["console"] = len(console)
        marks["pageerror"] = len(pageerrors)
        expected, unexpected = classify_console(fresh)
        warnings = [c for c in fresh if c.get("type") == "warning"]
        passed = (
            not unexpected
            and not warnings
            and not fresh_pageerrors
            and len(expected) >= expected_floor
        )
        states[name] = {
            "stage": page.evaluate("() => document.body.dataset.stage"),
            "status": page.evaluate("""() => {
                const el = document.getElementById('statusMessage');
                return {text: el.textContent, hidden: el.hidden,
                        live: el.getAttribute('aria-live')};
            }"""),
            "result_text_len": page.evaluate(
                "() => (document.getElementById('resultContent').textContent || '').trim().length"
            ),
            "console_error_count": len(expected) + len(unexpected),
            "expected_console_errors": [c["text"] for c in expected],
            "unexpected_console_errors": [c["text"] for c in unexpected],
            "console_warning_count": len(warnings),
            "pageerrors": fresh_pageerrors,
            "expected_floor": expected_floor,
            "passed": passed,
        }
        if not passed:
            failures += 1
        print(
            "  [{}] stage={} passed={} expected={} unexpected={} warnings={} pageerrors={}".format(
                name,
                states[name]["stage"],
                passed,
                len(expected),
                len(unexpected),
                len(warnings),
                len(fresh_pageerrors),
            )
        )
        for c in expected:
            print("    EXPECTED console.error:", c["text"])
        for c in unexpected:
            print("    UNEXPECTED console.error:", c["text"])
        for e in fresh_pageerrors:
            print("    PAGEERROR:", e)

    page.route("**/api/transcribe", ok_transcribe)
    page.goto(BASE + "/", wait_until="networkidle", timeout=45000)
    page.wait_for_function("() => document.body.dataset.stage !== undefined")
    page.wait_for_timeout(150)
    snap("idle")

    page.set_input_files("#audioFile", files=[wav])
    page.wait_for_timeout(150)
    snap("上传")

    page.unroute("**/api/transcribe")
    page.route("**/api/transcribe", slow_transcribe)
    page.click("#submitBtn")
    page.wait_for_function(
        "() => document.body.dataset.stage === 'busy'", timeout=10000
    )
    snap("busy")
    page.wait_for_function(
        "() => document.body.dataset.stage === 'done'", timeout=20000
    )
    page.wait_for_timeout(150)
    snap("成功")

    # 业务错误：上游 502 + JSON 错误体，`script.js` catch 打印「转录错误:」，属预期。
    page.unroute("**/api/transcribe")
    page.route("**/api/transcribe", err_transcribe)
    page.click("#submitBtn")
    page.wait_for_function(
        "() => document.body.dataset.stage !== 'busy'", timeout=20000
    )
    page.wait_for_timeout(150)
    snap("业务错误", expected_floor=1)

    # 网络错误：请求被 abort，fetch 抛 TypeError，同样落在 catch 分支（预期）。
    page.unroute("**/api/transcribe")
    page.route("**/api/transcribe", lambda route: route.abort())
    page.click("#submitBtn")
    page.wait_for_function(
        "() => document.body.dataset.stage !== 'busy'", timeout=20000
    )
    page.wait_for_timeout(150)
    snap("网络错误", expected_floor=1)

    page.unroute("**/api/transcribe")
    page.set_input_files("#audioFile", files=[wav])
    page.wait_for_timeout(150)
    snap("清空")

    if probe_pageerror:
        # 反向验证（默认关闭，只在 --inject-pageerror 分支里跑，不进主流程）：
        # 注入一条真实的未捕获异常，判据必须翻红，否则说明豁免规则把门禁写废了。
        page.evaluate(
            "() => { setTimeout(() => { throw new Error('probe-pageerror'); }, 0); }"
        )
        page.wait_for_timeout(400)
        snap("pageerror-probe")
        print("  PROBE pageerrors:", states["pageerror-probe"]["pageerrors"])

    ctx.close()
    return states, failures


def run_states(probe_pageerror: bool = False) -> int:
    """7 态走查入口：跑完落盘并返回退出码（0 全绿 / 1 有失败）。"""
    # 与默认分支一致，先确保落盘目录存在：否则跑完 7 态才在最后一步
    # FileNotFoundError，结果全丢且退出码变成崩溃。
    OUT_STATES_JSON.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            executable_path=CHROME,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        print("browser version:", browser.version)
        states, failures = run_state_walk(browser, probe_pageerror)
        browser.close()

    OUT_STATES_JSON.write_text(
        json.dumps(
            {
                "base": BASE,
                "mode": "states",
                "state_order": list(STATE_ORDER),
                "states": states,
                "failures": failures,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(
        "\n7 态汇总:",
        " | ".join(
            "{}={}".format(k, "PASS" if v["passed"] else "FAIL")
            for k, v in states.items()
        ),
    )
    print("states failed:", failures, "| JSON:", OUT_STATES_JSON)
    return 1 if failures else 0


A11Y_JS = r"""
() => {
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false;
    return true;
  };
  const textOf = (el) => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
  const cssPath = (el) => {
    const parts = [];
    let n = el;
    while (n && n.nodeType === 1 && parts.length < 6) {
      let sel = n.tagName.toLowerCase();
      if (n.id) { parts.unshift(sel + '#' + n.id); break; }
      const cls = (n.getAttribute('class') || '').trim().split(/\s+/).filter(Boolean);
      if (cls.length) sel += '.' + cls.slice(0, 3).join('.');
      const parent = n.parentElement;
      if (parent) {
        const sibs = Array.from(parent.children).filter((c) => c.tagName === n.tagName);
        if (sibs.length > 1) sel += ':nth-of-type(' + (sibs.indexOf(n) + 1) + ')';
      }
      parts.unshift(sel);
      n = n.parentElement;
    }
    return parts.join(' > ');
  };
  const strictName = (el) => {
    const src = [];
    const al = (el.getAttribute('aria-label') || '').trim();
    if (al) src.push(['aria-label', al]);
    const lb = (el.getAttribute('aria-labelledby') || '').trim();
    if (lb) {
      const t = lb.split(/\s+/).map((id) => { const n = document.getElementById(id); return n ? textOf(n) : ''; }).join(' ').trim();
      if (t) src.push(['aria-labelledby', t]);
    }
    if (el.id) {
      const lab = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      if (lab) { const t = textOf(lab); if (t) src.push(['label[for]', t]); }
    }
    const anc = el.closest('label');
    if (anc) { const t = textOf(anc); if (t) src.push(['ancestor-label', t]); }
    if (el.tagName === 'IMG') { const a = el.getAttribute('alt'); if (a && a.trim()) src.push(['alt', a.trim()]); }
    if (el.tagName === 'INPUT' && ['submit', 'button', 'reset'].includes(el.type) && el.value) src.push(['input-value', el.value]);
    if (['BUTTON', 'A', 'SUMMARY', 'OPTION'].includes(el.tagName)) { const t = textOf(el); if (t) src.push(['text', t]); }
    return src;
  };
  const weakName = (el) => {
    const out = [];
    const ph = (el.getAttribute('placeholder') || '').trim();
    if (ph) out.push(['placeholder', ph]);
    const ti = (el.getAttribute('title') || '').trim();
    if (ti) out.push(['title', ti]);
    return out;
  };

  const SEL = 'button, input, select, textarea, a[href]';
  const nodes = Array.from(document.querySelectorAll(SEL)).filter(
    (el) => !(el.tagName === 'INPUT' && el.type === 'hidden')
  );
  const detail = [];
  const emptyName = [];
  const weakOnly = [];
  for (const el of nodes) {
    const s = strictName(el);
    const w = weakName(el);
    const rec = {
      selector: cssPath(el),
      tag: el.tagName.toLowerCase(),
      type: el.getAttribute('type') || '',
      visible: visible(el),
      disabled: el.disabled === true || el.getAttribute('aria-disabled') === 'true',
      name: s.map((x) => x[1]).join(' | '),
      source: s.map((x) => x[0]).join('+'),
      weak: w.map((x) => x[0] + '=' + x[1]).join(' | '),
      html: el.outerHTML.slice(0, 160).replace(/\s+/g, ' '),
    };
    detail.push(rec);
    if (s.length === 0) { if (w.length) weakOnly.push(rec); else emptyName.push(rec); }
  }

  const tabindex = Array.from(document.querySelectorAll('[tabindex]')).map((el) => ({
    selector: cssPath(el), value: el.getAttribute('tabindex'), tag: el.tagName.toLowerCase(),
  }));
  const positiveTabindex = tabindex.filter((t) => parseInt(t.value, 10) > 0);

  const imgsNoAlt = Array.from(document.querySelectorAll('img')).filter((el) => !el.hasAttribute('alt')).map((el) => cssPath(el));
  const imgsEmptyAlt = Array.from(document.querySelectorAll('img')).filter((el) => (el.getAttribute('alt') || '').trim() === '').map((el) => cssPath(el));

  const doc = document.documentElement;
  const overflowBy = doc.scrollWidth - doc.clientWidth;
  let offenders = [];
  if (overflowBy > 0) {
    offenders = Array.from(document.querySelectorAll('body *')).filter((el) => {
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.right > doc.clientWidth + 1;
    }).slice(0, 15).map((el) => {
      const r = el.getBoundingClientRect();
      return { selector: cssPath(el), right: Math.round(r.right * 100) / 100, width: Math.round(r.width * 100) / 100 };
    });
  }

  return {
    url: location.href,
    title: document.title,
    lang: doc.getAttribute('lang'),
    h1Count: document.querySelectorAll('h1').length,
    scrollWidth: doc.scrollWidth,
    clientWidth: doc.clientWidth,
    overflowBy: overflowBy,
    innerWidth: window.innerWidth,
    counts: { controls: nodes.length, tabindex: tabindex.length, images: document.querySelectorAll('img').length },
    detail, emptyName, weakOnly,
    tabindexList: tabindex, positiveTabindex, imgsNoAlt, imgsEmptyAlt, offenders,
    docHeight: doc.scrollHeight,
    bodyText: (document.body.innerText || '').slice(0, 120),
  };
}
"""

# 缺陷 B 专项：.stage-ops 内部裁切度量
STAGE_OPS_JS = r"""
() => {
  const r2 = (n) => Math.round(n * 100) / 100;
  const ops = document.querySelector('.stage-ops');
  if (!ops) return { present: false };
  const cs = getComputedStyle(ops);
  const box = ops.getBoundingClientRect();
  const isRendered = (el) => {
    const s = getComputedStyle(el);
    const b = el.getBoundingClientRect();
    return s.display !== 'none' && s.visibility !== 'hidden' && b.width > 0 && b.height > 0;
  };
  const allKids = Array.from(ops.children);
  const labelled = (el) => {
    const t = (el.innerText || '').replace(/\s+/g, ' ').trim();
    return t || el.className || el.tagName.toLowerCase();
  };
  // 只对实际渲染的子元素做裁切判定（display:none 的装饰分隔线是 0×0，不该算越界）
  const kids = allKids.filter(isRendered);
  const hiddenKids = allKids.filter((el) => !isRendered(el)).map((el) => ({
    label: labelled(el),
    className: el.className,
  }));
  if (!kids.length) {
    return { present: true, empty: true, childCount: allKids.length, hiddenKids,
             scrollWidth: ops.scrollWidth, clientWidth: ops.clientWidth,
             docScrollWidth: document.documentElement.scrollWidth,
             docClientWidth: document.documentElement.clientWidth };
  }
  const items = kids.map((el) => {
    const b = el.getBoundingClientRect();
    return {
      label: labelled(el),
      tag: el.tagName.toLowerCase(),
      left: r2(b.left),
      right: r2(b.right),
      width: r2(b.width),
      top: r2(b.top),
      // 内容坐标：offsetLeft + offsetWidth（相对 offsetParent）
      offsetLeft: el.offsetLeft,
      offsetWidth: el.offsetWidth,
      offsetLeftPlusWidth: el.offsetLeft + el.offsetWidth,
      // 相对滚动容器内容区右缘的超出量
      beyondContentPx: r2((b.right - box.left) + ops.scrollLeft - ops.clientWidth),
      clippedRightPx: r2(Math.max(0, b.right - box.right)),
      fullyInside: b.left >= box.left - 0.5 && b.right <= box.right + 0.5,
    };
  });
  const last = kids[kids.length - 1];
  const lb = last.getBoundingClientRect();
  // 行数按「元素垂直中心」聚类（按钮 34px、分隔线 18px，top 不同但同属一行）
  const rowTops = Array.from(new Set(kids.map((k) => {
    const b = k.getBoundingClientRect();
    return Math.round((b.top + b.height / 2) / 8);
  })));
  const doc = document.documentElement;
  return {
    present: true,
    rect: { left: r2(box.left), right: r2(box.right), width: r2(box.width), height: r2(box.height) },
    scrollWidth: ops.scrollWidth,
    clientWidth: ops.clientWidth,
    hiddenPx: ops.scrollWidth - ops.clientWidth,
    overflowX: cs.overflowX,
    overflowY: cs.overflowY,
    scrollbarWidthProp: cs.scrollbarWidth,
    flexWrap: cs.flexWrap,
    rows: rowTops.length,
    items,
    hiddenKids,
    childCount: allKids.length,
    renderedChildCount: kids.length,
    lastChild: {
      label: labelled(last),
      offsetLeft: last.offsetLeft,
      offsetWidth: last.offsetWidth,
      offsetLeftPlusWidth: last.offsetLeft + last.offsetWidth,
      beyondContentPx: r2((lb.right - box.left) + ops.scrollLeft - ops.clientWidth),
      clippedRightPx: r2(Math.max(0, lb.right - box.right)),
      insideViewport: lb.right <= doc.clientWidth + 0.5,
    },
    anyClipped: items.some((i) => !i.fullyInside),
    allInsideViewport: items.every((i) => i.right <= doc.clientWidth + 0.5),
    docScrollWidth: doc.scrollWidth,
    docClientWidth: doc.clientWidth,
    docOverflowBy: doc.scrollWidth - doc.clientWidth,
  };
}
"""

FOCUS_JS = r"""
() => {
  const el = document.activeElement;
  if (!el || el === document.body) return null;
  const cssPath = (n) => {
    const parts = [];
    while (n && n.nodeType === 1 && parts.length < 6) {
      let sel = n.tagName.toLowerCase();
      if (n.id) { parts.unshift(sel + '#' + n.id); break; }
      parts.unshift(sel);
      n = n.parentElement;
    }
    return parts.join(' > ');
  };
  const s = getComputedStyle(el);
  const hasRing =
    (s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) > 0) ||
    (s.boxShadow && s.boxShadow !== 'none');
  return {
    selector: cssPath(el),
    tag: el.tagName.toLowerCase(),
    text: (el.innerText || el.value || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim().slice(0, 40),
    outline: s.outlineStyle + ' ' + s.outlineWidth + ' ' + s.outlineColor,
    boxShadow: s.boxShadow === 'none' ? 'none' : 'present',
    focusRing: hasRing,
  };
}
"""


# 缺陷 D 专项：pre#transcriptionResult 的角色 / 可访问名 / 是否与父 tabpanel 撞名
PRE_JS = r"""
() => {
  const pre = document.querySelector('#transcriptionResult');
  if (!pre) return { present: false };
  const panel = document.querySelector('#resultContent');
  const textOf = (el) => ((el && (el.innerText || el.textContent)) || '').replace(/\s+/g, ' ').trim();
  const al = (pre.getAttribute('aria-label') || '').trim();
  const lb = (pre.getAttribute('aria-labelledby') || '').trim();
  const lbText = lb
    ? lb.split(/\s+/).map((id) => { const n = document.getElementById(id); return n ? textOf(n) : ''; }).join(' ').trim()
    : '';
  const accName = al || lbText || textOf(pre);
  const panelLabel = panel ? (panel.getAttribute('aria-label') || '').trim() : '';
  return {
    present: true,
    tag: pre.tagName.toLowerCase(),
    id: pre.id,
    role: pre.getAttribute('role'),
    ariaLabel: al,
    ariaLabelledby: lb,
    accessibleName: accName,
    nameSource: al ? 'aria-label' : (lbText ? 'aria-labelledby' : 'content'),
    tabindex: pre.getAttribute('tabindex'),
    parent: {
      id: panel ? panel.id : null,
      role: panel ? (panel.getAttribute('role') || '') : '',
      label: panelLabel,
    },
    nameCollidesWithParent: !!(accName && panelLabel && accName === panelLabel),
    nameContainsParentLabel: !!(accName && panelLabel && accName !== panelLabel && accName.indexOf(panelLabel) >= 0),
  };
}
"""


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="P3 浏览器走查（三档视口 / 7 态）")
    parser.add_argument(
        "--states",
        action="store_true",
        help="只跑 7 态走查：idle/上传/busy/成功/业务错误/网络错误/清空",
    )
    parser.add_argument(
        "--inject-pageerror",
        action="store_true",
        help="7 态走查后注入未捕获异常，反向验证判据未失效（隐含 --states）",
    )
    args = parser.parse_args(argv)
    if args.inject_pageerror:
        args.states = True
    if args.states:
        return run_states(probe_pageerror=args.inject_pageerror)

    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    result = {"base": BASE, "viewports": []}
    failures = 0
    unexpected_total = 0
    pageerror_total = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            executable_path=CHROME,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        print("browser version:", browser.version)
        for label, w, h in VIEWPORTS:
            ctx = browser.new_context(
                viewport={"width": w, "height": h},
                device_scale_factor=1,
                is_mobile=(w < 500),
                has_touch=(w < 900),
            )
            page = ctx.new_page()
            console, pageerrors, failed, bad_responses = [], [], [], []
            page.on(
                "console",
                lambda m, out=console: out.append(
                    {
                        "type": m.type,
                        "text": m.text,
                        "url": m.location.get("url", ""),
                        "line": m.location.get("lineNumber"),
                    }
                ),
            )
            page.on("pageerror", lambda e, out=pageerrors: out.append(str(e)))
            page.on(
                "requestfailed",
                lambda r, out=failed: out.append(
                    {"url": r.url, "failure": (r.failure or "")}
                ),
            )
            page.on(
                "response",
                lambda r, out=bad_responses: (
                    out.append({"url": r.url, "status": r.status})
                    if r.status >= 400
                    else None
                ),
            )

            resp = page.goto(BASE + "/", wait_until="networkidle", timeout=30000)
            page.wait_for_timeout(700)
            data = page.evaluate(A11Y_JS)
            data["stageOps"] = page.evaluate(STAGE_OPS_JS)
            data["preResult"] = page.evaluate(PRE_JS)
            data["http_status"] = resp.status if resp else None
            data["viewport"] = {"label": label, "width": w, "height": h}
            expected_errors, unexpected_errors = classify_console(console)
            console_errors = expected_errors + unexpected_errors
            data["console"] = console
            # 原始条数，保留用于与历史数据对齐，不参与判定
            data["console_error_count"] = len(console_errors)
            data["expected_console_error_count"] = len(expected_errors)
            data["unexpected_console_errors"] = unexpected_errors
            data["unexpected_console_error_count"] = len(unexpected_errors)
            data["console_warning_count"] = len(
                [c for c in console if c["type"] == "warning"]
            )
            data["pageerrors"] = pageerrors
            data["pageerror_count"] = len(pageerrors)
            data["requestfailed"] = failed
            data["bad_responses"] = bad_responses

            shot = SHOT_DIR / f"p3_{label}.png"
            page.screenshot(path=str(shot), full_page=True)
            data["screenshot"] = str(shot)

            # 键盘 Tab 走查：连按 12 次
            page.evaluate(
                "() => { if (document.activeElement) document.activeElement.blur(); window.scrollTo(0, 0); }"
            )
            stops = []
            for i in range(12):
                page.keyboard.press("Tab")
                info = page.evaluate(FOCUS_JS)
                stops.append({"step": i + 1, "focus": info})
            data["tabWalk"] = stops

            result["viewports"].append(data)

            so = data["stageOps"]
            print(f"\n===== viewport {label} ({w}x{h}) =====")
            print(
                "HTTP:",
                data["http_status"],
                "| title:",
                data["title"],
                "| lang:",
                data["lang"],
                "| h1:",
                data["h1Count"],
                "| docHeight:",
                data["docHeight"],
            )
            print(
                "document: scrollWidth =",
                data["scrollWidth"],
                "| clientWidth =",
                data["clientWidth"],
                "| overflowBy =",
                data["overflowBy"],
                "| VERDICT:",
                "OK(==)"
                if data["scrollWidth"] == data["clientWidth"]
                else "FAIL(溢出)",
            )
            print(
                "controls:",
                data["counts"]["controls"],
                "| tabindex:",
                data["counts"]["tabindex"],
                "| positive:",
                len(data["positiveTabindex"]),
                "| emptyName:",
                len(data["emptyName"]),
                "| weakOnly:",
                len(data["weakOnly"]),
            )
            print(
                "console error:",
                data["console_error_count"],
                "(expected:",
                data["expected_console_error_count"],
                "| unexpected:",
                data["unexpected_console_error_count"],
                ")",
                "warning:",
                data["console_warning_count"],
                "total:",
                len(console),
                "| pageerrors:",
                len(pageerrors),
                "| reqfailed:",
                len(failed),
                "| 4xx/5xx:",
                len(bad_responses),
            )
            for c in console:
                tag = ""
                if c["type"] == "error":
                    tag = " EXPECTED" if is_expected_error(c) else " UNEXPECTED"
                print(
                    "  CONSOLE[{}{}] {} @ {}:{}".format(
                        c["type"], tag, c["text"], c["url"], c["line"]
                    )
                )
            for e in pageerrors:
                print("  PAGEERROR:", e)
            for f in failed:
                print("  REQFAILED:", f["url"], f["failure"])
            for b in bad_responses:
                print("  BADRESP:", b["status"], b["url"])
            for o in data["offenders"]:
                print(
                    "  OVERFLOW:", o["selector"], "right=", o["right"], "w=", o["width"]
                )
            if so.get("present"):
                print(
                    "  .stage-ops:",
                    json.dumps(
                        {
                            k: so[k]
                            for k in (
                                "scrollWidth",
                                "clientWidth",
                                "hiddenPx",
                                "overflowX",
                                "overflowY",
                                "flexWrap",
                                "rows",
                                "anyClipped",
                                "allInsideViewport",
                            )
                        },
                        ensure_ascii=False,
                    ),
                )
                print(
                    "  .stage-ops last child:",
                    json.dumps(so["lastChild"], ensure_ascii=False),
                )
                for it in so["items"]:
                    print(
                        "    ITEM {:<8} offsetLeft={:<5} offsetWidth={:<5} sum={:<5} clippedRight={:<5} fullyInside={}".format(
                            it["label"][:8],
                            it["offsetLeft"],
                            it["offsetWidth"],
                            it["offsetLeftPlusWidth"],
                            it["clippedRightPx"],
                            it["fullyInside"],
                        )
                    )
            pr = data["preResult"]
            pre_ok = False
            if pr.get("present"):
                pre_ok = (
                    bool(pr["role"])
                    and bool(pr["accessibleName"])
                    and not pr["nameCollidesWithParent"]
                )
                print(
                    "  pre#transcriptionResult:",
                    json.dumps(
                        {
                            k: pr[k]
                            for k in (
                                "tag",
                                "role",
                                "ariaLabel",
                                "ariaLabelledby",
                                "accessibleName",
                                "nameSource",
                                "tabindex",
                            )
                        },
                        ensure_ascii=False,
                    ),
                )
                print(
                    "  pre parent:",
                    json.dumps(pr["parent"], ensure_ascii=False),
                    "| collidesWithParent:",
                    pr["nameCollidesWithParent"],
                    "| containsParentLabel:",
                    pr["nameContainsParentLabel"],
                    "| VERDICT:",
                    "OK" if pre_ok else "FAIL(缺 role/名称 或 与父撞名)",
                )
            else:
                print("  pre#transcriptionResult: MISSING")
            print("  TAB WALK:")
            for s in stops:
                f = s["focus"]
                if f:
                    print(
                        "   {}. {} [{}] text={!r} ring={} ({})".format(
                            s["step"],
                            f["selector"],
                            f["tag"],
                            f["text"],
                            f["focusRing"],
                            f["outline"],
                        )
                    )
                else:
                    print("   {}. <body> (无焦点元素)".format(s["step"]))
            # 主判据：pageerror（未捕获异常）非空即失败；console 只把预期之外的 error
            # 计入失败；warning 维持既有口径，不因本次改造放宽。
            unexpected_total += data["unexpected_console_error_count"]
            pageerror_total += data["pageerror_count"]
            if (
                data["unexpected_console_error_count"]
                or data["console_warning_count"]
                or data["pageerror_count"]
            ):
                failures += 1
            if data["overflowBy"] != 0:
                failures += 1
            if not pre_ok:
                failures += 1
            ctx.close()
        browser.close()

    result["totals"] = {
        "views_failed": failures,
        "unexpected_console_errors": unexpected_total,
        "pageerrors": pageerror_total,
    }
    OUT_JSON.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print("\nJSON written:", OUT_JSON)
    print("summary views: 溢出/console 异常档数 =", failures)
    print(
        "summary errors: unexpected_console =",
        unexpected_total,
        "| pageerror =",
        pageerror_total,
        "（pageerror 为主判据）",
    )
    # 判据只有写进退出码才算门禁：此前这里恒 return 0，失败计数只打印不生效。
    print("exit code:", 1 if failures else 0)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
