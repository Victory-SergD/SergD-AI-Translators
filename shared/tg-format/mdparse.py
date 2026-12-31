"""Strict Markdown -> (plain text, UTF-16 entity dicts) parser for Telegram Bot API and MTProto.

Supported syntax: **bold**, __italic__, ~~strikethrough~~, ||spoiler||,
`inline code`, ```code block``` (optional language tag), [label](https://...).
Inside code/pre blocks, Markdown parsing is disabled. Offsets and lengths are
measured in UTF-16 code units as required by both Telegram Bot API and MTProto.

With strict=True, accidental markers in plain text remain literal:
- **, __, ~~, || only open before non-space and close after non-space
- markers inside words/paths (my__var__name, 2**10, ~/a/~~b~~/) stay literal
- delimiter runs longer than the marker (***, ____) stay literal
- ASCII __dunder__ tokens (__init__, __pycache__) stay literal
- bare URLs (https://..., tg://...) are preserved verbatim
- ```lang\\n...``` stores the language tag on the entity instead of the body
"""

from __future__ import annotations

import re
import struct

DELIMS = {"```": "pre", "**": "bold", "__": "italic", "~~": "strikethrough", "||": "spoiler", "`": "code"}
_DELIM_RX = re.compile("|".join(re.escape(d) for d in sorted(DELIMS, key=len, reverse=True)))
_URL_RX = re.compile(r"\[([^\]]+?)\]\(([^)\s]+?)\)")
_URL_OK = re.compile(r"^(https?://|tg://)[^\s]+$", re.IGNORECASE)
_FLANK = ("**", "__", "~~", "||")  # strict: require non-space inside both edges
_WORD = re.compile(r"[\w/\\]")  # strict: adjacent word/path chars prevent delimiter pairing
_DUNDER = re.compile(r"[A-Za-z0-9_]+")  # strict: __name__ ASCII tokens stay literal
_BARE_URL = re.compile(r"(?:https?|tg)://\S+", re.IGNORECASE)  # strict: keep bare URLs literal
_URL_TAIL = re.compile(r"[*_~|`.,;:!?)\]»\"']+$")  # trailing punctuation/markers stripped from bare URLs
_FENCE_HEAD = re.compile(r"([A-Za-z0-9_+\-]{1,32})?\n")  # strict: optional ```lang header


def add_surrogate(text: str) -> str:
    """Convert non-BMP characters to UTF-16 surrogate pairs so string indices equal UTF-16 offsets."""
    return "".join("".join(chr(y) for y in struct.unpack("<HH", ch.encode("utf-16le"))) if ord(ch) > 0xFFFF else ch
                   for ch in text)


def del_surrogate(text: str) -> str:
    return text.encode("utf-16", "surrogatepass").decode("utf-16")


def utf16_len(text: str) -> int:
    return len((text or "").encode("utf-16-le")) // 2


def parse(message: str, *, strict: bool = False) -> tuple[str, list[dict]]:
    """Return (plain_text, [{"type", "offset", "length", "url"?, "language"?}]) in appearance order."""
    msg = add_surrogate(message or "")
    ents: list[dict] = []
    i = 0
    while i < len(msg):
        if strict:
            b = _bare_at(msg, i)
            if b:
                i = b  # preserve bare URLs verbatim (e.g. https://example.com/__init__.py)
                continue
        m = _DELIM_RX.match(msg, i)
        if m:
            delim = m.group(0)
            end = _closer(msg, i, delim) if strict else msg.find(delim, i + len(delim) + 1)
            if end == -1 and strict and delim in _FLANK:
                i += len(delim)  # keep literal runs intact (e.g. ***)
                continue
            if end != -1:
                msg = msg[:i] + msg[i + len(delim):end] + msg[end + len(delim):]
                for e in ents:  # shrink outer entities covering removed delimiter chars
                    if e["offset"] + e["length"] > i:
                        if e["offset"] <= i and e["offset"] + e["length"] >= end + len(delim):
                            e["length"] -= len(delim) * 2
                        else:
                            e["length"] -= len(delim)
                kind = DELIMS[delim]
                e = {"type": kind, "offset": i, "length": end - i - len(delim)}
                if kind == "pre":
                    e["language"] = ""
                ents.append(e)
                if kind == "pre" and strict:
                    msg, cut = _fence(msg, ents, e)
                    end -= cut
                if kind in ("code", "pre"):
                    i = end - len(delim)  # disable nested formatting inside code blocks
                continue
        u = _URL_RX.match(msg, i)
        if u and _URL_OK.match(u.group(2)):
            msg = msg[:u.start()] + u.group(1) + msg[u.end():]
            cut = u.end() - u.start() - len(u.group(1))
            for e in ents:
                if e["offset"] + e["length"] > u.start():
                    e["length"] -= cut
            ents.append({"type": "text_link", "offset": u.start(), "length": len(u.group(1)),
                         "url": del_surrogate(u.group(2))})
            i += len(u.group(1))
            continue
        i += 1
    msg, ents = _strip(msg, ents)
    return del_surrogate(msg), [e for e in ents if e["length"] > 0]


def _bare_end(u: re.Match) -> int:
    """Return end index of bare URL without trailing punctuation, or 0 if only scheme remains."""
    tail = _URL_TAIL.search(u.group(0))
    stop = u.end() - (len(tail.group(0)) if tail else 0)
    return stop if stop - u.start() > u.group(0).index("://") + 3 else 0


def _bare_spans(msg: str) -> list[tuple[int, int]]:
    """Return [start, end) spans of bare URLs in strict mode."""
    if "://" not in msg:
        return []
    return [(u.start(), b) for u in _BARE_URL.finditer(msg) if (b := _bare_end(u))]


def _bare_at(msg: str, i: int) -> int:
    """If a bare URL starts at index i, return its end index; otherwise 0."""
    u = _BARE_URL.match(msg, i) if msg[i] in "htHT" else None
    return _bare_end(u) if u else 0


def _closer(msg: str, i: int, delim: str) -> int:
    """Find matching closing delimiter index in strict mode, or -1 if literal."""
    n = len(delim)
    spans = _bare_spans(msg)

    def in_url(j: int) -> bool:
        return any(a <= j < b for a, b in spans)

    if delim not in _FLANK:
        j = msg.find(delim, i + n + 1)
        while j != -1 and in_url(j):
            j = msg.find(delim, j + 1)
        return j
    c = delim[0]
    before = msg[i - 1] if i > 0 else ""
    if (i + n >= len(msg) or msg[i + n].isspace() or msg[i + n] == c or before == c
            or (before and _WORD.match(before))):
        return -1
    j = msg.find(delim, i + n + 1)
    while j != -1:
        after = msg[j + n] if j + n < len(msg) else ""
        if (not msg[j - 1].isspace() and msg[j - 1] != c and after != c and not (after and _WORD.match(after))
                and not in_url(j)):
            if delim == "__" and _DUNDER.fullmatch(msg[i + n:j]):
                return -1  # keep literal identifiers such as __init__
            return j
        j = msg.find(delim, j + 1)
    return -1


def _fence(msg: str, ents: list[dict], e: dict) -> tuple[str, int]:
    """Extract ```lang header and trim edge newlines from a strict fenced code block."""
    i, cut = e["offset"], 0
    body = msg[i:i + e["length"]]
    h = _FENCE_HEAD.match(body)
    if h and h.end() < len(body):
        e["language"] = h.group(1) or ""
        cut = h.end()
    if body.endswith("\n") and len(body) - cut > 1:
        tail = 1
    else:
        tail = 0
    if not cut and not tail:
        return msg, 0
    stop = i + e["length"]
    msg = msg[:i] + msg[i + cut:stop - tail] + msg[stop:]
    for x in ents:
        if x is e or (x["offset"] <= i < x["offset"] + x["length"]):
            x["length"] -= cut + tail
    return msg, cut + tail


def nested(ents: list[dict]) -> bool:
    """Return True if entities are cleanly nested or disjoint (no overlapping crossings)."""
    stack: list[dict] = []
    for e in sorted(ents, key=lambda x: (int(x["offset"]), -int(x["length"]))):
        while stack and stack[-1]["offset"] + stack[-1]["length"] <= e["offset"]:
            stack.pop()
        if stack and e["offset"] + e["length"] > stack[-1]["offset"] + stack[-1]["length"]:
            return False
        stack.append(e)
    return True


def bot_entities(ents: list[dict]) -> list[dict]:
    """Convert mdparse entities to Bot API dicts, omitting custom_emoji entities."""
    out = []
    for e in ents:
        if e.get("type") == "custom_emoji":
            continue
        x = {"type": e["type"], "offset": int(e["offset"]), "length": int(e["length"])}
        if e["type"] == "text_link":
            x["url"] = e["url"]
        if e["type"] == "pre" and e.get("language"):
            x["language"] = e["language"]
        out.append(x)
    return out


def _strip(msg: str, ents: list[dict]) -> tuple[str, list[dict]]:
    """Trim leading/trailing whitespace and shift/clamp entity offsets accordingly."""
    lead = len(msg) - len(msg.lstrip())
    if lead:
        msg = msg[lead:]
        for e in ents:
            start, stop = max(0, e["offset"] - lead), max(0, e["offset"] + e["length"] - lead)
            e["offset"], e["length"] = start, stop - start
    msg = msg.rstrip()
    for e in ents:
        e["length"] = max(0, min(e["offset"] + e["length"], len(msg)) - e["offset"])
    return msg, ents


def shift(entities: list[dict], by: int) -> list[dict]:
    return [{**e, "offset": int(e["offset"]) + by} for e in entities]
