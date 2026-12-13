"""统一单文件浅色 HTML 报告与拍板页渲染框架（严禁暗色背景自动切换）。"""

from __future__ import annotations

import html
from typing import Sequence

# 全局铁律：始终浅色背景配深色文字，严禁自动切换暗色背景（根治 FOUND-BUG-08）。
BASE_CSS = """
:root{--bg:#f7f8fa;--sf:#fff;--alt:#f1f5f9;--tx:#1e293b;--mu:#64748b;--bd:#e2e8f0;--pr:#2563eb}
*{box-sizing:border-box}
body{margin:0;padding:24px 20px 92px;background:var(--bg);color:var(--tx);
  font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif}
.container{max-width:1080px;margin:0 auto}header.page-head{margin-bottom:16px}
header.page-head h1{margin:0 0 6px;font-size:22px;color:#0f172a}
header.page-head .sub,.metric-label{color:var(--mu);font-size:12px}
.card{background:var(--sf);border:1px solid var(--bd);border-radius:10px;padding:16px;margin-bottom:14px}
.card-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-bottom:14px}
.metric-val{font-size:24px;font-weight:700;color:#0f172a}.preview-wrap.open{display:block}.toast.show{opacity:1}
table.hwf-table{width:100%;border-collapse:collapse;font-size:13px;background:var(--sf)}
table.hwf-table th,table.hwf-table td{padding:8px 10px;border-bottom:1px solid var(--bd);text-align:left}
table.hwf-table th{background:var(--alt);color:#334155;font-weight:600}
.tag{display:inline-block;padding:2px 8px;border-radius:999px;font-size:12px;background:var(--alt);color:#334155}
.tag.ok{background:#f0fdf4;color:#15803d}.tag.warn{background:#fffbeb;color:#b45309}
.tag.danger{background:#fef2f2;color:#b91c1c}.tag.info{background:#eff6ff;color:var(--pr)}
.btn{padding:7px 14px;border:1px solid var(--bd);border-radius:8px;background:var(--sf);cursor:pointer;font-size:13px}
.btn.primary{background:var(--pr);border-color:var(--pr);color:#fff}
.dock{position:fixed;left:0;right:0;bottom:0;background:rgba(255,255,255,.96);border-top:1px solid var(--bd);
  padding:10px 20px;display:flex;align-items:center;justify-content:space-between;gap:12px;z-index:50}
.preview-wrap{margin-top:10px;padding:12px;border-radius:8px;background:var(--alt);border:1px solid var(--bd);
  font:12px/1.5 ui-monospace,Menlo,monospace;white-space:pre-wrap;display:none}
.toast{position:fixed;right:20px;bottom:72px;background:#0f172a;color:#fff;padding:8px 14px;
  border-radius:8px;font-size:13px;opacity:0;pointer-events:none;transition:opacity .2s;z-index:60}
""".strip()

BASE_JS = """
window.hwfUI = (function () {
  function showToast(m) {
    var e = document.getElementById("hwf-toast");
    if (!e) return;
    e.textContent = m; e.classList.add("show");
    clearTimeout(e._t); e._t = setTimeout(function () { e.classList.remove("show"); }, 2200);
  }
  function copyText(t, m) {
    function fb() {
      var a = document.createElement("textarea"); a.value = t; a.style.cssText = "position:fixed;opacity:0";
      document.body.appendChild(a); a.select();
      var ok = false; try { ok = document.execCommand("copy"); } catch (e) {}
      document.body.removeChild(a); showToast(ok ? (m || "已复制") : "复制失败，请手动复制"); return ok;
    }
    var cb = navigator.clipboard;
    return cb && cb.writeText
      ? cb.writeText(t).then(function () { showToast(m || "已复制"); return true; }, fb)
      : Promise.resolve(fb());
  }
  function loadState(k, d) {
    try { var r = localStorage.getItem(k); return r ? JSON.parse(r) : d; } catch (e) { return d; }
  }
  function saveState(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) {} }
  function togglePreview(id, c) {
    var e = document.getElementById(id); if (!e) return;
    if (c !== undefined) e.textContent = c; e.classList.toggle("open");
  }
  return {showToast, copyText, loadState, saveState, togglePreview};
})();
""".strip()


def esc(text: object) -> str:
    return html.escape("" if text is None else str(text), quote=True)

def tag(label: str, tone: str = "") -> str:
    return f'<span class="{f"tag {esc(tone)}" if tone else "tag"}">{esc(label)}</span>'

def table(headers: Sequence[str], rows: Sequence[Sequence[str]], *, raw_cells: bool = False) -> str:
    ths = "".join(f"<th>{esc(h)}</th>" for h in headers)
    trs = "".join("<tr>" + "".join(f"<td>{c if raw_cells else esc(c)}</td>" for c in r) + "</tr>" for r in rows)
    return f'<table class="hwf-table"><thead><tr>{ths}</tr></thead><tbody>{trs}</tbody></table>'

def card_grid(cards: Sequence[tuple[str, str, str]]) -> str:
    body = "".join(
        f'<div class="card"><div class="metric-label">{esc(l)}</div><div class="metric-val">{esc(v)}</div>'
        f'{f"<div class=metric-label>{esc(n)}</div>" if n else ""}</div>'
        for l, v, n in cards
    )
    return f'<div class="card-grid">{body}</div>'

def flow_svg(steps: Sequence[tuple[str, str]]) -> str:
    if not steps:
        return ""
    pal = {"done": ("#f0fdf4", "#15803d"), "active": ("#eff6ff", "#2563eb"), "todo": ("#f8fafc", "#94a3b8")}
    w, gap = 148, 28
    tw = len(steps) * w + max(0, len(steps) - 1) * gap + 16
    items = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {tw} 60" style="width:100%;max-width:{tw}px">']
    for i, (lbl, st) in enumerate(steps):
        x, (fl, sk) = 8 + i * (w + gap), pal.get(st, pal["todo"])
        items.append(
            f'<rect x="{x}" y="8" width="{w}" height="44" rx="8" fill="{fl}" stroke="{sk}" stroke-width="1.5"/>'
            f'<text x="{x + w // 2}" y="35" text-anchor="middle" font-size="12" fill="#0f172a">{esc(lbl)}</text>'
        )
        if i + 1 < len(steps):
            x1, x2 = x + w + 4, x + w + gap - 4
            items.append(f'<line x1="{x1}" y1="30" x2="{x2}" y2="30" stroke="#94a3b8" stroke-width="1.5"/>')
    return "".join(items) + "</svg>"

def render_page(
    title: str, body_html: str, *, subtitle: str = "", dock_html: str = "", extra_css: str = "", extra_js: str = ""
) -> str:
    sub = f'<div class="sub">{esc(subtitle)}</div>' if subtitle else ""
    dock = f'<div class="dock">{dock_html}</div>' if dock_html else ""
    css, js = BASE_CSS + ("\n" + extra_css if extra_css else ""), BASE_JS + ("\n" + extra_js if extra_js else "")
    return (
        '<!doctype html>\n<html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{esc(title)}</title><style>{css}</style></head>\n"
        f'<body><div class="container"><header class="page-head"><h1>{esc(title)}</h1>{sub}</header>'
        f'{body_html}</div>{dock}<div id="hwf-toast" class="toast"></div><script>{js}</script></body></html>\n'
    )
