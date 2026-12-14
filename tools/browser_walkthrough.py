#!/usr/bin/env python3
"""真实渲染走查：headless Chromium 对 P3 首页做多断点渲染 + 可访问性事实抽取。

设计原则：只做**观测**，不做断言失败即中断——所有事实都打印成可复核的数字，
便于写进 findings 文档。退出码恒为 0（观测脚本），断言判定交给人工/CI 复核。

用法:
    ./.venv/bin/python tools/browser_walkthrough.py
    ./.venv/bin/python tools/browser_walkthrough.py --shots-dir /tmp/p3-shots
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
VIEWPORTS = [
    ("mobile-375", 375, 667, True),  # 375x667 @1x 触屏
    ("tablet-768", 768, 1024, True),  # 768x1024 触屏
    ("desktop-1440", 1440, 900, False),  # 1440x900 鼠标
]

# 与 templates/index.html 对应的关键结构（选择器只用稳定 id/role）
ACCESSIBLE_NAME_JS = r"""
() => {
  const controls = [];
  const seen = new Set();
  const push = (el) => {
    if (seen.has(el)) return;
    seen.add(el);
    controls.push(el);
  };
  document.querySelectorAll(
    'button, input, select, textarea, a[href], [role="tab"], [role="button"], [tabindex]:not([tabindex="-1"])'
  ).forEach(push);

  const labelsOf = (el) => {
    const names = [];
    if (el.getAttribute('aria-label')) names.push(['aria-label', el.getAttribute('aria-label')]);
    const lb = el.getAttribute('aria-labelledby');
    if (lb) {
      const txt = lb.split(/\s+/).map((id) => {
        const n = document.getElementById(id);
        return n ? n.textContent.trim() : '';
      }).join(' ').trim();
      if (txt) names.push(['aria-labelledby', txt]);
    }
    if (el.tagName === 'INPUT' || el.tagName === 'SELECT' || el.tagName === 'TEXTAREA') {
      if (el.labels && el.labels.length) {
        const txt = Array.from(el.labels).map((l) => l.textContent.trim()).join(' ').trim();
        if (txt) names.push(['label', txt.slice(0, 80)]);
      }
      const ph = el.getAttribute('placeholder');
      if (ph) names.push(['placeholder', ph]);
      const ti = el.getAttribute('title');
      if (ti) names.push(['title', ti]);
      if (el.type === 'submit' || el.type === 'button') {
        if (el.value) names.push(['value', el.value]);
      }
    }
    const ti2 = el.getAttribute('title');
    if (ti2 && !names.length) names.push(['title', ti2]);
    // 可见文本（含内部 <span data-button-label>）
    const txt = (el.textContent || '').replace(/\s+/g, ' ').trim();
    if (txt) names.push(['text', txt.slice(0, 80)]);
    const alt = el.querySelector && el.querySelector('img[alt]');
    if (alt && alt.getAttribute('alt').trim()) names.push(['img-alt', alt.getAttribute('alt').trim()]);
    return names;
  };

  const pathOf = (el) => {
    if (el.id) return '#' + el.id;
    const parts = [];
    let n = el;
    while (n && n.nodeType === 1 && parts.length < 5) {
      let p = n.tagName.toLowerCase();
      if (n.className && typeof n.className === 'string') {
        p += '.' + n.className.trim().split(/\s+/).slice(0, 2).join('.');
      }
      parts.unshift(p);
      n = n.parentElement;
    }
    return parts.join(' > ');
  };

  const isVisible = (el) => {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none';
  };

  const rows = controls.map((el) => {
    const names = labelsOf(el);
    const r = el.getBoundingClientRect();
    return {
      selector: pathOf(el),
      tag: el.tagName.toLowerCase(),
      type: el.getAttribute('type') || null,
      role: el.getAttribute('role') || null,
      visible: isVisible(el),
      disabled: el.disabled === true || el.getAttribute('aria-disabled') === 'true',
      name_sources: names.map((n) => n[0]),
      accessible_name: names.length ? names[names.length - 1][1] : '',
      has_name: names.length > 0,
      box: { w: Math.round(r.width), h: Math.round(r.height) },
      tabindex: el.getAttribute('tabindex'),
    };
  });
  return rows;
}
"""

FOCUS_VISIBLE_JS = r"""
() => {
  const sel = 'button:not([disabled]), a[href], input:not([disabled]):not(.visually-hidden), [role="tab"]:not([disabled])';
  const first = document.querySelector(sel);
  if (!first) return { supported: false, reason: 'no focusable found' };
  try { first.focus({ focusVisible: true }); } catch (e) { first.focus(); }
  const cs = getComputedStyle(first);
  const out = {
    supported: !!(cs.outlineStyle && cs.outlineWidth) || 'boxShadow' in cs,
    target: first.id || first.tagName.toLowerCase(),
    outline_style: cs.outlineStyle,
    outline_width: cs.outlineWidth,
    outline_color: cs.outlineColor,
    outline_offset: cs.outlineOffset,
    box_shadow: cs.boxShadow === 'none' ? 'none' : cs.boxShadow.slice(0, 80),
    // 关键：是否真的画出可见焦点（outline 非 none 且宽度 > 0，或 box-shadow 非 none）
    has_visible_focus:
      (cs.outlineStyle !== 'none' && parseFloat(cs.outlineWidth) > 0) ||
      cs.boxShadow !== 'none',
    matches_focus_visible: first.matches(':focus-visible'),
  };
  first.blur();
  return out;
}
"""

OVERFLOW_JS = r"""
() => {
  const de = document.documentElement;
  const body = document.body;
  const offenders = [];
  const vw = window.innerWidth;
  document.querySelectorAll('*').forEach((el) => {
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) return;
    const cs = getComputedStyle(el);
    if (cs.position === 'fixed') return;
    const right = r.right + window.scrollX;
    if (right > vw + 1) {
      offenders.push({
        selector: el.id ? '#' + el.id : el.tagName.toLowerCase() + (typeof el.className === 'string' && el.className ? '.' + el.className.trim().split(/\s+/).slice(0,2).join('.') : ''),
        right: Math.round(right),
        vw: vw,
        overflow: Math.round(right - vw),
      });
    }
  });
  return {
    scrollWidth: de.scrollWidth,
    clientWidth: de.clientWidth,
    bodyScrollWidth: body.scrollWidth,
    innerWidth: vw,
    has_horizontal_overflow: de.scrollWidth > de.clientWidth,
    offenders: offenders.slice(0, 12),
  };
}
"""

CONTRAST_JS = r"""
() => {
  const parse = (c) => {
    const m = c.match(/rgba?\(([^)]+)\)/);
    if (!m) return null;
    const p = m[1].split(',').map((x) => parseFloat(x));
    return { r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1 };
  };
  const lum = ({ r, g, b }) => {
    const f = (v) => {
      v /= 255;
      return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
    };
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
  };
  const blend = (fg, bg) => ({
    r: fg.r * fg.a + bg.r * (1 - fg.a),
    g: fg.g * fg.a + bg.g * (1 - fg.a),
    b: fg.b * fg.a + bg.b * (1 - fg.a),
    a: 1,
  });
  const effBg = (el) => {
    let n = el;
    while (n && n.nodeType === 1) {
      const c = parse(getComputedStyle(n).backgroundColor);
      if (c && c.a > 0) return c;
      n = n.parentElement;
    }
    return { r: 255, g: 255, b: 255, a: 1 };
  };
  const ratio = (a, b) => {
    const l1 = lum(a), l2 = lum(b);
    const hi = Math.max(l1, l2), lo = Math.min(l1, l2);
    return (hi + 0.05) / (lo + 0.05);
  };
  const targets = [
    ['h1', '#taskPanelTitle'], ['h2', '#workspaceTitle'], ['h3', '.empty h3'],
    ['body-text', '.empty p'], ['stage-status', '#workspaceStatus'],
    ['rail-note', '.rail-note'], ['rail-foot', '.rail-foot'],
    ['deck-link', '.deck-link'], ['deck-live', '.deck-live'],
    ['readout', '.readout-item'], ['cap-name', '.cap-name'], ['cap-val', '.cap-val'],
    ['empty-time', '.empty-time'], ['empty-flow-li', '.empty-flow li'],
    ['paper-stats', '#resultStats'], ['foot-cell', '.foot-cell'],
    ['submit-btn', '#submitBtn'], ['op-btn', '#recalibrateBtn'], ['view-tab', '#sourceTab'],
  ];
  const out = [];
  for (const [label, sel] of targets) {
    const el = document.querySelector(sel);
    if (!el) { out.push({ label, sel, missing: true }); continue; }
    const cs = getComputedStyle(el);
    let fg = parse(cs.color);
    const bg = effBg(el);
    if (fg && fg.a < 1) fg = blend(fg, bg);
    const size = parseFloat(cs.fontSize);
    const weight = parseInt(cs.fontWeight, 10) || 400;
    const isLarge = size >= 24 || (size >= 18.66 && weight >= 700);
    const cr = fg ? ratio(fg, bg) : null;
    out.push({
      label, sel,
      color: cs.color,
      bg: `rgb(${Math.round(bg.r)}, ${Math.round(bg.g)}, ${Math.round(bg.b)})`,
      font_size: size, font_weight: weight,
      large_text: isLarge,
      ratio: cr ? Math.round(cr * 100) / 100 : null,
      aa_required: isLarge ? 3.0 : 4.5,
      passes_aa: cr ? cr >= (isLarge ? 3.0 : 4.5) : null,
    });
  }
  return out;
}
"""

TOUCH_TARGET_JS = r"""
() => {
  const res = [];
  document.querySelectorAll('button, a[href], input:not([type=hidden]), [role="tab"]').forEach((el) => {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden') return;
    if (r.width === 0 && r.height === 0) return;
    if (el.classList.contains('visually-hidden')) return;
    res.push({
      selector: el.id ? '#' + el.id : el.tagName.toLowerCase() + '.' + (typeof el.className === 'string' ? el.className.trim().split(/\s+/)[0] : ''),
      w: Math.round(r.width), h: Math.round(r.height),
      meets_44: r.width >= 44 && r.height >= 44,
      meets_wcag_24: r.width >= 24 && r.height >= 24,
    });
  });
  return res;
}
"""


def wait_port(host: str, port: int, timeout: float = 40.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket() as s:
            s.settimeout(1)
            if s.connect_ex((host, port)) == 0:
                return True
        time.sleep(0.3)
    return False


def start_server(port: int) -> subprocess.Popen:
    env = dict(os.environ)
    env["PORT"] = str(port)
    env.setdefault("PYTHONUNBUFFERED", "1")
    return subprocess.Popen(
        [sys.executable, "app.py"],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )


def split_unnamed(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """把「无无障碍名称」的控件按可见性拆成 (可见, 隐藏) 两组。

    ACCESSIBLE_NAME_JS 的每一项形如
    ``{"selector", "tag", "has_name", "visible", "box"}``。其中「可见却没有名称」
    是真实缺陷（键盘与读屏用户无法识别该控件），必须单独上报；隐藏的控件不计入
    缺陷，只作参考。

    本函数只按 ``r["visible"]`` 二分，不做任何选择器或 class 层过滤，因此它不负责
    排除 ``.visually-hidden``——那个排除在别的探针里：FOCUS_VISIBLE_JS 的选择器
    ``input:not([disabled]):not(.visually-hidden)``（:124）与 TOUCH_TARGET_JS 的
    ``classList.contains('visually-hidden')`` 守卫（:260）。ACCESSIBLE_NAME_JS 的
    ``isVisible``（:95-99）只看 rect 尺寸与 visibility/display，1px×1px + clip 的
    ``.visually-hidden`` 元素落进哪一组由该判定决定；要改口径请改探测端，不要在这里
    加过滤。
    """
    visible = [
        {"selector": r["selector"], "tag": r["tag"]} for r in rows if r["visible"]
    ]
    hidden = [
        {"selector": r["selector"], "tag": r["tag"]} for r in rows if not r["visible"]
    ]
    return visible, hidden


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5099)
    ap.add_argument("--shots-dir", default="/tmp/p3-shots")
    ap.add_argument("--json-out", default="")
    args = ap.parse_args()

    shots = Path(args.shots_dir)
    shots.mkdir(parents=True, exist_ok=True)

    server = start_server(args.port)
    base = f"http://127.0.0.1:{args.port}"
    report = {"base_url": base, "viewports": {}, "browser": None}
    try:
        if not wait_port("127.0.0.1", args.port):
            print("FATAL: server did not start on port", args.port)
            return 1

        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--force-color-profile=srgb"])
            report["browser"] = {"version": browser.version, "headless": True}

            for name, w, h, touch in VIEWPORTS:
                ctx = browser.new_context(
                    viewport={"width": w, "height": h},
                    device_scale_factor=1,
                    has_touch=touch,
                    is_mobile=(w <= 420),
                    color_scheme="dark",
                    reduced_motion="no-preference",
                )
                page = ctx.new_page()
                console_errors: list[str] = []
                page_errors: list[str] = []
                failed_requests: list[str] = []
                page.on(
                    "console",
                    lambda m, bucket=console_errors: (
                        bucket.append(f"{m.type}: {m.text}")
                        if m.type == "error"
                        else None
                    ),
                )
                page.on(
                    "pageerror",
                    lambda e, bucket=page_errors: bucket.append(str(e)),
                )
                page.on(
                    "requestfailed",
                    lambda r, bucket=failed_requests: bucket.append(
                        f"{r.url} :: {r.failure}"
                    ),
                )

                resp = page.goto(base + "/", wait_until="networkidle", timeout=45000)
                status = resp.status if resp else None
                page.wait_for_timeout(400)

                shot = shots / f"{name}.png"
                page.screenshot(path=str(shot), full_page=True)

                overflow = page.evaluate(OVERFLOW_JS)
                names = page.evaluate(ACCESSIBLE_NAME_JS)
                unnamed = [r for r in names if not r["has_name"]]
                unnamed_visible, unnamed_hidden = split_unnamed(unnamed)
                focus = page.evaluate(FOCUS_VISIBLE_JS)
                contrast = page.evaluate(CONTRAST_JS)
                touch_targets = page.evaluate(TOUCH_TARGET_JS)

                # Tab 顺序走查：连续 Tab 记录焦点落点
                tab_order = []
                page.evaluate("() => document.body.focus()")
                page.keyboard.press("Tab")
                for _ in range(14):
                    info = page.evaluate(
                        """() => {
                        const el = document.activeElement;
                        if (!el || el === document.body) return {sel: 'BODY(bounce)'};
                        const tag = el.tagName.toLowerCase();
                        return {
                          sel: el.id ? '#' + el.id : tag + (el.className && typeof el.className === 'string' ? '.' + el.className.trim().split(/\\s+/)[0] : ''),
                          tag: tag,
                          label: (el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 40) || el.getAttribute('aria-label') || '',
                          has_visible_focus: (() => {
                             const cs = getComputedStyle(el);
                             return (cs.outlineStyle !== 'none' && parseFloat(cs.outlineWidth) > 0) || cs.boxShadow !== 'none';
                          })(),
                        };
                      }"""
                    )
                    tab_order.append(info)
                    page.keyboard.press("Tab")

                report["viewports"][name] = {
                    "viewport": {"width": w, "height": h, "has_touch": touch},
                    "http_status": status,
                    "screenshot": str(shot),
                    "console_errors": console_errors,
                    "console_error_count": len(console_errors),
                    "page_errors": page_errors,
                    "failed_requests": failed_requests,
                    "overflow": overflow,
                    "controls_total": len(names),
                    "controls_unnamed": [
                        {
                            "selector": r["selector"],
                            "tag": r["tag"],
                            "visible": r["visible"],
                            "box": r["box"],
                        }
                        for r in unnamed
                    ],
                    "controls_unnamed_visible": unnamed_visible,
                    "controls_unnamed_hidden": unnamed_hidden,
                    "focus_visible": focus,
                    "contrast": contrast,
                    "contrast_failures": [
                        c for c in contrast if c.get("passes_aa") is False
                    ],
                    "touch_targets": touch_targets,
                    "touch_targets_under_44": [
                        t for t in touch_targets if not t["meets_44"]
                    ],
                    "tab_order": tab_order,
                    "doc_title": page.title(),
                }
                ctx.close()

            browser.close()
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()

    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        out_path = Path(args.json_out)
        # 目录不存在时直接 write_text 会在跑完全部视口后才 FileNotFoundError，
        # 整份报告白跑；先补目录。
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
