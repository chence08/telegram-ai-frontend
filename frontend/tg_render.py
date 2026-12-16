"""Markdown -> Telegram HTML, built on markdown-it tokens so tags are always balanced.

Telegram's HTML subset: b, i, s, u, code, pre (> code class="language-x"), a href, blockquote [expandable].
pre/code hold no other tags, blockquotes don't nest, links hold no code. Limits are counted in UTF-16 units of
the visible text, so everything here measures with vis_len().
"""

from __future__ import annotations

import html
import re

from markdown_it import MarkdownIt

MD = MarkdownIt("commonmark", {"html": False}).enable("table").enable("strikethrough")
PAGE = 3800  # visible UTF-16 units per final message (Telegram's hard limit is 4096)
DRAFT = 3400  # visible units shown in a live draft
_SAFE_SCHEMES = ("http://", "https://", "tg://", "mailto:")


def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def esc_attr(s: str) -> str:
    return esc(s).replace('"', "&quot;")


def u16(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def vis_len(h: str) -> int:
    """Length Telegram counts: the text after entities parsing, in UTF-16 code units."""
    return u16(html.unescape(re.sub(r"<[^>]*>", "", h)))


def strip_tags(h: str) -> str:
    return html.unescape(re.sub(r"<[^>]*>", "", h))


# ------------------------------------------------------------------------------------------- inline
_STYLE = {"strong": "b", "em": "i", "s": "s"}


def _inline(children) -> str:
    out: list[str] = []
    links: list[bool] = []
    depth = {"b": 0, "i": 0, "s": 0}  # a tag nested in itself is emitted once
    for c in children or []:
        t = c.type
        kind, _, edge = t.rpartition("_")
        if kind in _STYLE and edge in ("open", "close"):
            tag = _STYLE[kind]
            if edge == "open":
                depth[tag] += 1
                if depth[tag] == 1:
                    out.append(f"<{tag}>")
            else:
                depth[tag] -= 1
                if depth[tag] == 0:
                    out.append(f"</{tag}>")
        elif t == "text":
            out.append(esc(c.content))
        elif t in ("softbreak", "hardbreak"):
            out.append("\n")
        elif t == "code_inline":
            out.append(esc(c.content) if any(links) else f"<code>{esc(c.content)}</code>")
        elif t == "link_open":
            href = c.attrGet("href") or ""
            ok = href.startswith(_SAFE_SCHEMES) and not any(links)
            links.append(ok)
            if ok:
                out.append(f'<a href="{esc_attr(href)}">')
        elif t == "link_close":
            if links and links.pop():
                out.append("</a>")
        elif t == "image":
            out.append(esc(c.content or "image"))
        else:
            out.append(esc(c.content or ""))
    return "".join(out)


def _plain_inline(children) -> str:
    return "".join(
        c.content if c.type in ("text", "code_inline") else "\n" if "break" in c.type else ""
        for c in children or []
    )


def _table(tokens, i: int) -> tuple[str, int]:
    """Render a GitHub table as an aligned monospace block (phones can't show real tables)."""
    rows: list[list[str]] = []
    row: list[str] | None = None
    header_rows = 0
    in_head = False
    while i < len(tokens) and tokens[i].type != "table_close":
        t = tokens[i]
        if t.type == "thead_open":
            in_head = True
        elif t.type == "thead_close":
            in_head = False
        elif t.type == "tr_open":
            row = []
        elif t.type == "tr_close":
            rows.append(row or [])
            header_rows += in_head
        elif t.type == "inline" and row is not None:
            row.append(_plain_inline(t.children).strip())
        i += 1
    n = max((len(r) for r in rows), default=0)
    widths = [max((len(r[k]) if k < len(r) else 0) for r in rows) for k in range(n)]
    # A single wide cell must not pad every other row out to thousands of spaces.
    widths = [min(w, 64) for w in widths]
    lines = []
    for ri, r in enumerate(rows):
        lines.append(" │ ".join((r[k] if k < len(r) else "").ljust(widths[k]) for k in range(n)).rstrip())
        if ri == header_rows - 1:
            lines.append("─┼─".join("─" * w for w in widths))
    return f"<pre>{esc(chr(10).join(lines))}</pre>\n\n", i


def render(md: str) -> str:
    """Markdown source (complete or still streaming) -> Telegram HTML."""
    tokens = MD.parse(md)
    out: list[str] = []
    lists: list[list] = []
    quote = 0
    i = 0
    while i < len(tokens):
        t = tokens[i]
        typ = t.type
        if typ == "heading_open":
            out.append("<b>")
        elif typ == "heading_close":
            out.append("</b>\n\n")
        elif typ == "paragraph_close":
            out.append("\n" if t.hidden else "\n\n")
        elif typ == "inline":
            out.append(_inline(t.children))
        elif typ == "bullet_list_open":
            lists.append(["ul", 0])
        elif typ == "ordered_list_open":
            lists.append(["ol", int(t.attrGet("start") or 1) - 1])
        elif typ in ("bullet_list_close", "ordered_list_close"):
            lists.pop()
            if not lists:
                out.append("\n")
        elif typ == "list_item_open":
            depth = len(lists) - 1
            kind = lists[-1]
            if kind[0] == "ol":
                kind[1] += 1
                marker = f"{kind[1]}."
            else:
                marker = "•◦▪"[depth % 3]
            out.append("    " * depth + marker + " ")
        elif typ == "list_item_close":
            if out and not out[-1].endswith("\n"):
                out.append("\n")
        elif typ in ("fence", "code_block"):
            lang = (
                re.sub(r"[^\w+#.-]", "", (t.info or "").split()[0])
                if typ == "fence" and t.info.strip()
                else ""
            )
            code = esc(t.content.rstrip("\n"))
            out.append(
                f'<pre><code class="language-{lang}">{code}</code></pre>\n\n'
                if lang
                else f"<pre>{code}</pre>\n\n"
            )
        elif typ == "blockquote_open":
            if quote == 0:
                out.append("<blockquote>")
            quote += 1
        elif typ == "blockquote_close":
            quote -= 1
            if quote == 0:
                while out and out[-1].endswith("\n"):
                    out[-1] = out[-1].rstrip("\n")
                    if not out[-1]:
                        out.pop()
                out.append("</blockquote>\n\n")
        elif typ == "hr":
            out.append("──────────\n\n")
        elif typ == "table_open":
            s, i = _table(tokens, i + 1)
            out.append(s)
        elif typ == "html_block":
            out.append(esc(t.content))
        i += 1
    return re.sub(r"\n{3,}", "\n\n", "".join(out)).strip()


# ------------------------------------------------------------------------------------------- paging
def _blocks(md: str) -> list[tuple[int, int]]:
    """Line ranges [start, end) of the top-level Markdown blocks."""
    return [tuple(t.map) for t in MD.parse(md) if t.level == 0 and t.nesting >= 0 and t.map]


_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")


def _split_big(src: str, limit: int) -> list[str]:
    """Split one oversized block by lines; code fences are closed and reopened around each piece."""
    lines = src.rstrip("\n").split("\n")
    opener = closer = None
    m = _FENCE.match(lines[0]) if lines else None
    if m:
        opener, closer = lines[0], m.group(1)
        lines = lines[1:]
        if lines and _FENCE.match(lines[-1]) and lines[-1].strip().startswith(closer[0] * 3):
            lines = lines[:-1]
    budget = max(2, limit - 40)
    parts, cur, size = [], [], 0
    for ln in lines:
        while u16(ln) > budget:  # a single enormous line: hard split
            if cur:
                parts.append(cur)
                cur, size = [], 0
            segment = ln[:budget].encode("utf-16-le")[: 2 * budget].decode("utf-16-le", "ignore")
            parts.append([segment])
            ln = ln[len(segment) :]
        if size + u16(ln) + 1 > budget and cur:
            parts.append(cur)
            cur, size = [], 0
        cur.append(ln)
        size += u16(ln) + 1
    if cur:
        parts.append(cur)
    if opener:
        return [f"{opener}\n" + "\n".join(p) + f"\n{closer}" for p in parts]
    return ["\n".join(p) for p in parts]


def paginate(md: str, limit: int = PAGE) -> list[str]:
    """Split Markdown into pages whose rendered HTML fits one Telegram message each."""
    md = md.strip("\n")
    if not md:
        return []
    if vis_len(render(md)) <= limit:
        return [md]
    lines = md.split("\n")
    pieces: list[str] = []
    for a, b in _blocks(md):
        block = "\n".join(lines[a:b])
        if vis_len(render(block)) > limit:
            pieces.extend(_split_big(block, limit))
        else:
            pieces.append(block)
    pages, cur = [], ""
    for p in pieces:
        cand = f"{cur}\n\n{p}" if cur else p
        if cur and vis_len(render(cand)) > limit:
            pages.append(cur)
            cur = p
        else:
            cur = cand
    if cur:
        pages.append(cur)
    return pages


def stable_prefix(md: str) -> int:
    """Char offset where the last top-level block starts: everything before it can no longer change."""
    bl = _blocks(md)
    if len(bl) < 2:
        return 0
    start_line = bl[-1][0]
    return sum(len(x) + 1 for x in md.split("\n")[:start_line])


def tail(md: str, limit: int = DRAFT) -> str:
    """The end of a long streaming answer, cut on a line boundary, with an open code fence reopened."""
    if vis_len(render(md)) <= limit:
        return md
    suffix = md.encode("utf-16-le")[-2 * int(limit * 0.85) :].decode("utf-16-le", "ignore")
    cut = len(md) - len(suffix)
    nl = md.find("\n", cut)
    cut = nl + 1 if nl != -1 else cut
    fence = None
    for ln in md[:cut].split("\n"):
        m = _FENCE.match(ln)
        if not m:
            continue
        if fence is None:
            fence = (m.group(1), ln)
        elif m.group(1)[0] == fence[0][0] and len(m.group(1)) >= len(fence[0]) and not m.group(2).strip():
            fence = None
    body = md[cut:]
    return ("…\n" + (fence[1] + "\n" if fence else "") + body) if body else md[-200:]


def text_pages(text: str, limit: int = 3500) -> list[str]:
    """Lossless UTF-16-aware cuts, preferring paragraphs, lines and words."""
    if limit < 2:
        raise ValueError("A page must hold at least one Unicode scalar.")
    pages = []
    start = 0
    while start < len(text):
        part = text[start : start + limit]
        if u16(part) > limit:
            part = part.encode("utf-16-le")[: 2 * limit].decode("utf-16-le", "ignore")
        if start + len(part) < len(text):
            for sep in ("\n\n", "\n", " "):
                cut = part.rfind(sep, len(part) * 3 // 5)
                if cut >= 0:
                    part = part[: cut + len(sep)]
                    break
        pages.append(part)
        start += len(part)
    return pages


def answer_pages(md: str, limit: int = 3500) -> list[str]:
    """Render once so list numbering and tables cannot grow after the split.

    The renderer emits a limited HTML vocabulary, with every literal angle bracket
    escaped. Track that vocabulary across boundaries and restore formatting on
    each page. The visible payload can be reassembled without losing a character.
    """
    source = render(md)
    visible = strip_tags(source)
    if not visible.strip():
        visible = md if md.strip() else "No text returned."
        source = esc(visible)
    if u16(visible) <= limit and source.count("<") <= 160:
        return [source]
    stops = iter(len(s) for s in text_pages(visible, limit))
    left = next(stops)
    pages, opened, emitted, buf = [], [], [], []
    entities = 0

    def flush():
        nonlocal entities
        if buf:
            pages.append("".join(buf) + "".join(close for _, close in reversed(emitted)))
            buf.clear()
        emitted.clear()
        entities = 0

    for match in re.finditer(r"<[^>]*>|[^<]+", source):
        token = match.group()
        if token.startswith("</"):
            opened.pop()
            continue
        if token.startswith("<"):
            name = token[1:-1].split()[0]
            opened.append((token, f"</{name}>"))
            continue
        text = html.unescape(token)
        pos = 0
        while pos < len(text):
            if not left:
                flush()
                left = next(stops)
            if entities + len(opened) > 85:
                flush()
            common = 0
            for a, b in zip(opened, emitted):
                if a != b:
                    break
                common += 1
            buf.extend(end for _, end in reversed(emitted[common:]))
            buf.extend(begin for begin, _ in opened[common:])
            entities += len(opened) - common
            emitted[:] = opened
            n = min(left, len(text) - pos)
            buf.append(esc(text[pos : pos + n]))
            pos += n
            left -= n
    flush()
    return pages
