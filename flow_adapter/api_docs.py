"""Language-parameterized Downstream API Documentation renderer (`?lang=zh` / `?lang=en`).

Serves strictly separated Chinese (`DOWNSTREAM-API-GUIDE-CN.md`) or English
(`DOWNSTREAM-API-GUIDE-EN.md`) documentation based on query parameters (`lang`, `locale`, `hl`),
supporting both a zero-CDN responsive developer portal HTML view and raw Markdown (`?format=md`).
"""
from __future__ import annotations

import html
from pathlib import Path
import re
from typing import Any

from flask import Flask, Response, redirect, request

ROOT = Path(__file__).resolve().parents[1]
TELEGRAM_CONTACT_URL = "https://t.me/vice4piko"
DOC_FILES: dict[str, Path] = {
    "zh": ROOT / "DOWNSTREAM-API-GUIDE-CN.md",
    "en": ROOT / "DOWNSTREAM-API-GUIDE-EN.md",
}

_EN_CODES = frozenset({"en", "en-us", "en_us", "en-gb", "en_gb", "english", "us", "uk"})
_ZH_CODES = frozenset({"zh", "cn", "zh-cn", "zh_cn", "zh-hans", "zh_hans", "zh-tw", "chinese"})


def resolve_doc_lang(args: Any) -> str:
    """Resolve target documentation language (`'zh'` or `'en'`) from URL query args."""
    raw = ""
    for key in ("lang", "locale", "language", "hl"):
        val = args.get(key)
        if val is not None and str(val).strip():
            raw = str(val).strip().lower()
            break
    if raw in _EN_CODES or raw.startswith("en-"):
        return "en"
    if raw in _ZH_CODES or raw.startswith("zh-"):
        return "zh"
    return "zh"


def load_doc_markdown(lang: str) -> str:
    target = DOC_FILES["en" if lang == "en" else "zh"]
    return target.read_text(encoding="utf-8")


def _slugify(text: str, index: int) -> str:
    clean = re.sub(r"`[^`]*`", lambda m: m.group(0)[1:-1], text)
    slug = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", clean.strip().lower()).strip("-")
    return f"sec-{index}-{slug[:48]}" if slug else f"sec-{index}"


def _split_table_cells(row: str) -> list[str]:
    """Split a GFM table row on unescaped `|` outside inline backticks."""
    text = row.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|") and not text.endswith(r"\|"):
        text = text[:-1]
    cells: list[str] = []
    cur: list[str] = []
    in_code = False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "`":
            in_code = not in_code
            cur.append(ch)
        elif ch == "\\" and i + 1 < len(text) and text[i + 1] == "|":
            cur.append("|")
            i += 1
        elif ch == "|" and not in_code:
            cells.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    cells.append("".join(cur).strip())
    return cells


def _render_inline(raw: str) -> str:
    """Render inline code, links, bold, and italics safely."""
    code_tokens: list[str] = []

    def _stash_code(m: re.Match[str]) -> str:
        idx = len(code_tokens)
        code_tokens.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"\x00CODE{idx}\x00"

    work = re.sub(r"`([^`]+)`", _stash_code, raw)
    work = html.escape(work, quote=False)

    # Links [label](url)
    def _link_repl(m: re.Match[str]) -> str:
        label = m.group(1)
        href = html.escape(m.group(2).strip(), quote=True)
        if not href.startswith(("http://", "https://", "#", "/", "mailto:")):
            return label
        ext = ' target="_blank" rel="noopener"' if href.startswith(("http://", "https://")) else ""
        return f'<a href="{href}"{ext}>{label}</a>'

    work = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", _link_repl, work)
    work = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", work)
    work = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", work)

    for idx, token_html in enumerate(code_tokens):
        work = work.replace(f"\x00CODE{idx}\x00", token_html)
    return work


def render_markdown_to_html(md_text: str, *, copy_label: str) -> tuple[str, list[tuple[int, str, str]]]:
    """Convert GFM Markdown to clean HTML + `(level, anchor_id, plain_title)` TOC entries."""
    lines = md_text.splitlines()
    out: list[str] = []
    toc: list[tuple[int, str, str]] = []
    sec_counter = 0
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # 1. Fenced code block
        fence_m = re.match(r"^```([A-Za-z0-9_+-]*)\s*$", stripped)
        if fence_m:
            code_lang = fence_m.group(1).strip() or "text"
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            escaped_code = html.escape("\n".join(code_lines))
            out.append(
                f'<div class="code-card">'
                f'<div class="code-head"><span class="code-lang">{html.escape(code_lang.upper())}</span>'
                f'<button type="button" class="copy-btn" onclick="copyCode(this)">{html.escape(copy_label)}</button></div>'
                f"<pre><code>{escaped_code}</code></pre></div>"
            )
            continue

        # 2. Horizontal rule
        if re.match(r"^-{3,}\s*$", stripped):
            out.append("<hr />")
            i += 1
            continue

        # 3. Heading
        head_m = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if head_m:
            level = len(head_m.group(1))
            raw_title = head_m.group(2).strip()
            sec_counter += 1
            anchor = _slugify(raw_title, sec_counter)
            plain_title = re.sub(r"[`*_]", "", raw_title)
            if level in (2, 3):
                toc.append((level, anchor, plain_title))
            out.append(f'<h{level} id="{anchor}">{_render_inline(raw_title)}</h{level}>')
            i += 1
            continue

        # 4. GFM Pipe Table
        if (
            "|" in stripped
            and i + 1 < n
            and re.match(r"^\|?\s*:?-{2,}:?(?:\s*\|\s*:?-{2,}:?)+\s*\|?\s*$", lines[i + 1].strip())
        ):
            headers = _split_table_cells(stripped)
            i += 2
            rows: list[list[str]] = []
            while i < n and "|" in lines[i].strip() and lines[i].strip():
                rows.append(_split_table_cells(lines[i].strip()))
                i += 1
            th_html = "".join(f"<th>{_render_inline(h)}</th>" for h in headers)
            body_rows: list[str] = []
            for r in rows:
                padded = r + [""] * max(0, len(headers) - len(r))
                tds = "".join(f"<td>{_render_inline(c)}</td>" for c in padded[: len(headers)])
                body_rows.append(f"<tr>{tds}</tr>")
            out.append(
                f'<div class="table-wrap"><table><thead><tr>{th_html}</tr></thead>'
                f"<tbody>{''.join(body_rows)}</tbody></table></div>"
            )
            continue

        # 5. Blockquote
        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                q_lines.append(re.sub(r"^>\s?", "", lines[i].strip()))
                i += 1
            out.append(f"<blockquote><p>{'<br />'.join(_render_inline(x) for x in q_lines)}</p></blockquote>")
            continue

        # 6. Unordered or Ordered Lists
        ul_m = re.match(r"^[-*]\s+(.+)$", stripped)
        ol_m = re.match(r"^\d+\.\s+(.+)$", stripped)
        if ul_m or ol_m:
            is_ordered = bool(ol_m)
            tag = "ol" if is_ordered else "ul"
            item_re = re.compile(r"^\s*\d+\.\s+(.+)$" if is_ordered else r"^\s*[-*]\s+(.+)$")
            items_html: list[str] = []
            while i < n:
                cur_line = lines[i]
                m_item = item_re.match(cur_line)
                if not m_item:
                    break
                item_parts = [_render_inline(m_item.group(1).strip())]
                i += 1
                # Indented sub-bullets or continuation lines
                sub_bullets: list[str] = []
                while i < n and lines[i].startswith(("  ", "\t")) and lines[i].strip():
                    sub_s = lines[i].strip()
                    sub_m = re.match(r"^[-*]\s+(.+)$", sub_s)
                    if sub_m:
                        sub_bullets.append(f"<li>{_render_inline(sub_m.group(1).strip())}</li>")
                    else:
                        item_parts.append(_render_inline(sub_s))
                    i += 1
                sub_html = f"<ul>{''.join(sub_bullets)}</ul>" if sub_bullets else ""
                items_html.append(f"<li>{'<br />'.join(item_parts)}{sub_html}</li>")
            out.append(f"<{tag}>{''.join(items_html)}</{tag}>")
            continue

        # 7. Paragraph
        p_lines: list[str] = []
        while (
            i < n
            and lines[i].strip()
            and not lines[i].strip().startswith(("```", "#", ">", "---"))
            and not re.match(r"^(?:[-*]|\d+\.)\s+", lines[i].strip())
        ):
            p_lines.append(_render_inline(lines[i].strip()))
            i += 1
        if p_lines:
            out.append(f"<p>{'<br />'.join(p_lines)}</p>")
        else:
            i += 1

    return "\n".join(out), toc


def build_docs_page_html(lang: str) -> str:
    is_en = lang == "en"
    md_text = load_doc_markdown("en" if is_en else "zh")
    ui = (
        {
            "html_lang": "en",
            "page_title": "Flow Video Generation API Documentation",
            "badge": "Developer Reference",
            "toc_title": "ON THIS PAGE",
            "copy": "Copy",
            "copied": "Copied!",
            "raw_md": "Raw Markdown",
            "dl_md": "Download .md",
            "tg_label": "Telegram",
            "other_label": "简体中文",
            "other_href": "?lang=zh",
            "raw_href": "?lang=en&format=md",
            "dl_href": "?lang=en&format=md&download=1",
        }
        if is_en
        else {
            "html_lang": "zh-CN",
            "page_title": "Flow 视频生成 API 接入文档",
            "badge": "开发者接入手册",
            "toc_title": "文档目录",
            "copy": "复制代码",
            "copied": "已复制",
            "raw_md": "纯文本 Markdown",
            "dl_md": "下载 .md",
            "tg_label": "Telegram 联系",
            "other_label": "English",
            "other_href": "?lang=en",
            "raw_href": "?lang=zh&format=md",
            "dl_href": "?lang=zh&format=md&download=1",
        }
    )

    body_html, toc = render_markdown_to_html(md_text, copy_label=ui["copy"])
    toc_links = "\n".join(
        f'<a class="toc-link toc-h{lvl}" href="#{anchor}">{html.escape(title)}</a>'
        for lvl, anchor, title in toc
    )

    return f"""<!DOCTYPE html>
<html lang="{ui['html_lang']}">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(ui['page_title'])}</title>
  <style>
    :root {{
      --bg: #0b1120;
      --panel: #111827;
      --card: #172033;
      --border: #25324c;
      --text: #e2e8f0;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --accent-soft: rgba(56, 189, 248, 0.12);
      --code-bg: #070b14;
    }}
    * {{ box-sizing: border-box; }}
    html {{ scroll-behavior: smooth; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.68;
      font-size: 15px;
    }}
    .topbar {{
      position: sticky;
      top: 0;
      z-index: 30;
      background: rgba(11, 17, 32, 0.9);
      backdrop-filter: blur(12px);
      border-bottom: 1px solid var(--border);
      padding: 12px 24px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
    }}
    .brand {{
      display: flex;
      align-items: center;
      gap: 10px;
      font-weight: 700;
      font-size: 16px;
      color: #f8fafc;
    }}
    .pill {{
      font-size: 11.5px;
      font-weight: 600;
      padding: 2px 9px;
      border-radius: 999px;
      background: var(--accent-soft);
      color: var(--accent);
      border: 1px solid rgba(56, 189, 248, 0.28);
    }}
    .top-actions {{
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }}
    .btn {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 6px 12px;
      border-radius: 7px;
      font-size: 13px;
      font-weight: 500;
      text-decoration: none;
      color: var(--text);
      background: var(--card);
      border: 1px solid var(--border);
      transition: all 0.15s ease;
    }}
    .btn:hover {{
      border-color: var(--accent);
      color: #fff;
    }}
    .btn-lang {{
      background: var(--accent-soft);
      border-color: rgba(56, 189, 248, 0.4);
      color: var(--accent);
      font-weight: 600;
    }}
    .btn-tg {{
      background: rgba(34, 158, 217, 0.18);
      border-color: rgba(34, 158, 217, 0.55);
      color: #38bdf8;
      font-weight: 600;
    }}
    .btn-tg:hover {{
      background: #229ed9;
      border-color: #229ed9;
      color: #ffffff;
    }}
    .btn-tg svg {{
      width: 15px;
      height: 15px;
      fill: currentColor;
      flex-shrink: 0;
    }}
    .layout {{
      max-width: 1320px;
      margin: 0 auto;
      display: grid;
      grid-template-columns: 270px minmax(0, 1fr);
      gap: 36px;
      padding: 28px 24px 72px;
    }}
    .sidebar {{
      position: sticky;
      top: 76px;
      align-self: start;
      max-height: calc(100vh - 96px);
      overflow-y: auto;
      padding-right: 10px;
    }}
    .toc-header {{
      font-size: 11.5px;
      font-weight: 700;
      letter-spacing: 0.08em;
      color: var(--muted);
      margin-bottom: 10px;
    }}
    .toc-link {{
      display: block;
      text-decoration: none;
      color: var(--muted);
      font-size: 13px;
      padding: 5px 8px;
      border-radius: 6px;
      line-height: 1.4;
      margin-bottom: 2px;
    }}
    .toc-link:hover {{
      color: #fff;
      background: rgba(255, 255, 255, 0.05);
    }}
    .toc-h3 {{
      padding-left: 20px;
      font-size: 12.5px;
    }}
    .doc-body {{
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 34px 40px;
      min-width: 0;
    }}
    h1 {{ font-size: 28px; margin: 0 0 18px; color: #f8fafc; line-height: 1.3; }}
    h2 {{
      font-size: 21px;
      margin: 38px 0 14px;
      padding-bottom: 10px;
      border-bottom: 1px solid var(--border);
      color: #f1f5f9;
      scroll-margin-top: 84px;
    }}
    h3 {{ font-size: 17px; margin: 26px 0 10px; color: #e2e8f0; scroll-margin-top: 84px; }}
    h4 {{ font-size: 15px; margin: 18px 0 8px; color: #cbd5e1; }}
    p {{ margin: 10px 0 14px; color: #cbd5e1; }}
    ul, ol {{ margin: 10px 0 16px; padding-left: 22px; color: #cbd5e1; }}
    li {{ margin: 6px 0; }}
    hr {{ border: 0; border-top: 1px solid var(--border); margin: 28px 0; }}
    a {{ color: var(--accent); text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    code {{
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 13px;
      background: rgba(15, 23, 42, 0.85);
      border: 1px solid #26344f;
      padding: 1.5px 6px;
      border-radius: 5px;
      color: #7dd3fc;
    }}
    .code-card {{
      margin: 14px 0 20px;
      border: 1px solid var(--border);
      border-radius: 10px;
      overflow: hidden;
      background: var(--code-bg);
    }}
    .code-head {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding: 7px 14px;
      background: #10192b;
      border-bottom: 1px solid var(--border);
    }}
    .code-lang {{ font-size: 11.5px; font-weight: 600; color: var(--muted); letter-spacing: 0.05em; }}
    .copy-btn {{
      cursor: pointer;
      background: var(--card);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 5px;
      padding: 3px 10px;
      font-size: 12px;
    }}
    .copy-btn:hover {{ border-color: var(--accent); color: #fff; }}
    pre {{
      margin: 0;
      padding: 14px 16px;
      overflow-x: auto;
      font-size: 13px;
      line-height: 1.55;
    }}
    pre code {{
      background: transparent;
      border: 0;
      padding: 0;
      color: #e2e8f0;
    }}
    .table-wrap {{
      overflow-x: auto;
      margin: 14px 0 22px;
      border: 1px solid var(--border);
      border-radius: 10px;
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 13.5px;
    }}
    th, td {{
      text-align: left;
      padding: 10px 13px;
      border-bottom: 1px solid var(--border);
      vertical-align: top;
    }}
    th {{
      background: #152036;
      color: #f1f5f9;
      font-weight: 600;
      white-space: nowrap;
    }}
    tr:last-child td {{ border-bottom: 0; }}
    blockquote {{
      margin: 14px 0;
      padding: 10px 16px;
      border-left: 3px solid var(--accent);
      background: rgba(56, 189, 248, 0.07);
      border-radius: 0 8px 8px 0;
    }}
    @media (max-width: 960px) {{
      .layout {{ grid-template-columns: 1fr; padding: 16px; }}
      .sidebar {{ display: none; }}
      .doc-body {{ padding: 20px 18px; }}
    }}
  </style>
</head>
<body>
  <header class="topbar">
    <div class="brand">
      <span>Flow Video API</span>
      <span class="pill">{html.escape(ui['badge'])}</span>
    </div>
    <div class="top-actions">
      <a class="btn btn-tg" href="{TELEGRAM_CONTACT_URL}" target="_blank" rel="noopener noreferrer" title="@vice4piko">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M11.944 0A12 12 0 0 0 0 12a12 12 0 0 0 12 12 12 12 0 0 0 12-12A12 12 0 0 0 12 0a12 12 0 0 0-.056 0zm4.962 7.224c.1-.002.321.023.465.14a.506.506 0 0 1 .171.325c.016.093.036.306.02.472-.18 1.898-.962 6.502-1.36 8.627-.168.9-.499 1.201-.82 1.23-.696.065-1.225-.46-1.9-.902-1.056-.693-1.653-1.124-2.678-1.8-1.185-.78-.417-1.21.258-1.91.177-.184 3.247-2.977 3.307-3.23.007-.032.014-.15-.056-.212s-.174-.041-.249-.024c-.106.024-1.793 1.14-5.061 3.345-.48.33-.913.49-1.302.48-.428-.008-1.252-.241-1.865-.44-.752-.245-1.349-.374-1.297-.789.027-.216.325-.437.893-.663 3.498-1.524 5.83-2.529 6.998-3.014 3.332-1.386 4.025-1.627 4.476-1.635z"/></svg>
        <span>{html.escape(ui['tg_label'])}</span>
      </a>
      <a class="btn" href="{ui['raw_href']}" target="_blank">{html.escape(ui['raw_md'])}</a>
      <a class="btn" href="{ui['dl_href']}">{html.escape(ui['dl_md'])}</a>
      <a class="btn btn-lang" href="{ui['other_href']}">🌐 {html.escape(ui['other_label'])}</a>
    </div>
  </header>
  <div class="layout">
    <aside class="sidebar">
      <div class="toc-header">{html.escape(ui['toc_title'])}</div>
      {toc_links}
    </aside>
    <main class="doc-body">
      {body_html}
    </main>
  </div>
  <script>
    function copyCode(btn) {{
      const pre = btn.closest('.code-card').querySelector('pre');
      if (!pre) return;
      const orig = btn.textContent;
      navigator.clipboard.writeText(pre.innerText).then(() => {{
        btn.textContent = {ui['copied']!r};
        setTimeout(() => {{ btn.textContent = orig; }}, 1500);
      }});
    }}
  </script>
</body>
</html>"""


def serve_api_docs_response() -> Response:
    lang = resolve_doc_lang(request.args)
    fmt = str(request.args.get("format") or "").strip().lower()
    raw_flag = str(request.args.get("raw") or "").strip().lower() in {"1", "true", "yes"}
    dl_flag = str(request.args.get("download") or "").strip().lower() in {"1", "true", "yes"}

    if fmt in {"md", "markdown", "raw"} or raw_flag or dl_flag:
        md_content = load_doc_markdown(lang)
        resp = Response(md_content, mimetype="text/markdown; charset=utf-8")
        if dl_flag:
            fname = "flow-downstream-api-guide-en.md" if lang == "en" else "flow-downstream-api-guide-zh.md"
            resp.headers["Content-Disposition"] = f'attachment; filename="{fname}"'
        return resp

    page_html = build_docs_page_html(lang)
    return Response(page_html, mimetype="text/html; charset=utf-8")


def register_docs_routes(app: Flask, *, redirect_root_to_en: bool = False) -> None:
    if redirect_root_to_en:
        @app.get("/")
        def flow_root_redirect_to_en_docs():
            return redirect("/docs?lang=en", code=302)

    @app.get("/docs")
    @app.get("/docs/")
    @app.get("/api-docs")
    @app.get("/api-docs/")
    def flow_downstream_api_docs() -> Response:
        return serve_api_docs_response()
