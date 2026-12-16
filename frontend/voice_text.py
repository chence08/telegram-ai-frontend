"""Extract a brief, speakable answer without altering the Telegram text reply."""

import html
import re

from tool_protocol import has_protocol

from tg_render import MD

_FOOTER = re.compile(r"(?m)^(?:Tools called · [^\n]+|Tool access unavailable for this service or model\.)$")
_TOOL_TAG = re.compile(r"<\s*/?\s*(?:tool_calls?|function_calls?|invoke|untrusted_\w+)\b", re.I)
_URL = re.compile(r"(?:[a-z][a-z0-9+.-]{1,15}://|www\.|mailto:)[^\s<>，。！？、；：（）【】]+", re.I)
_END = re.compile(r"(?:[。！？]+|[.!?]+(?=[”’\"')\]]*(?:\s|$)))[”’\"')\]」』]*")


def _without_url(match):
    # Preserve punctuation adjacent to a bare link.
    url = match.group()
    tail = url[len(url.rstrip(".,!?;:")) :]
    return (")" if url.count(")") > url.count("(") else "") + tail


def _inline(tokens):
    parts = []
    struck = False
    for child in tokens:
        if child.type in ("s_open", "s_close"):
            struck = child.type == "s_open"
        elif not struck and child.type in ("text", "code_inline"):
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append(" ")
    text = _URL.sub(_without_url, "".join(parts))
    text = re.sub(
        r"</?(?:b|i|strong|em|br|p|u|code|pre|blockquote|a)(?:\s+[^<>]*)?/?>", " ", text, flags=re.I
    )
    text = re.sub(r"\(\s*\)|（\s*）", "", text)
    return re.sub(r"\s+([.,!?;:，。！？；：])", r"\1", " ".join(text.split())).strip()


def _unsafe(text):
    decoded = html.unescape(text)
    return has_protocol(decoded) or _TOOL_TAG.search(decoded)


def spoken_text(answer: str, language: str) -> str:
    """Read prose only, fail closed on leaked tool syntax, and bound synthesis time."""
    if not answer or _unsafe(answer):
        return ""
    zh = language.lower().startswith("zh")
    stop, space, limit = ("。", "", 260) if zh else (".", " ", 600)
    cue = "请查看文字回复。" if zh else "See the text reply for details."
    blocks = []
    table = False
    prose = _FOOTER.sub("", answer)
    for token in MD.parse(prose):
        if token.type in ("table_open", "table_close"):
            table = token.type == "table_open"
        elif token.type == "inline" and not table:
            text = _inline(token.children or [])
            if _unsafe(text):
                return ""
            if any(c.isalnum() for c in text):
                if not text.endswith(tuple(".!?。！？…:：;；,，”’」』")):
                    text += stop
                blocks.append(text)
    text = space.join(blocks)
    if not text:
        return cue if prose.strip() else ""
    if len(text) <= limit:
        return text
    budget = limit - len(space) - len(cue)
    last = max((m.end() for m in _END.finditer(text) if m.end() <= budget), default=0)
    if last:
        return text[:last] + space + cue
    # A single long sentence may have no full stop. Prefer a clause, then a whole word.
    prefix = text[: budget - 1]
    cuts = [m.start() for m in re.finditer(r"[,;，；、]", prefix)]
    if cuts:
        prefix = prefix[: cuts[-1]]
    elif not zh:
        prefix = prefix.rpartition(" ")[0]
    return prefix.rstrip() + "…" + space + cue if prefix.strip() else cue
