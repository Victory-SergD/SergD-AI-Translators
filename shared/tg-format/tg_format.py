"""Unified tg-format loader, prompt builder, and per-platform renderer (Python 3.9+ stdlib).

Reads live SKILL.md with a 5-second throttled stat()/mtime check so updates
syncing from Mac take effect without restarting translator bots.
"""
from __future__ import annotations

import hashlib
import html
import importlib.util
import os
import re
import sys
import time
from pathlib import Path

_DEFAULT_SHARED_SKILL = Path(__file__).resolve().with_name("SKILL.md")
_CHECK_INTERVAL_S = 5.0
_CACHE: dict = {
    "checked_at": 0.0,
    "path": None,
    "sig": None,
    "spec": None,
}

_BUILTIN_SPEC = {
    "source": "builtin",
    "sha12": "builtin",
    "paragraph_lines": "2–3",
    "paragraph_chars": 250,
    "target_chars": "900–1500",
    "max_chars": 2000,
    "card_threshold": 600,
    "emoji_range": "1–2",
    "no_greetings": True,
    "no_apologies": True,
    "forbid_headers": True,
    "forbid_blockquotes": True,
    "forbid_tables": True,
}

_FENCE_RE = re.compile(r"(```[\s\S]*?```)")
_MD_LINK_RE = re.compile(r"\[([^\]]+?)\]\(((?:https?|tg)://[^)\s]+?)\)", re.IGNORECASE)
_INLINE_CODE_RE = re.compile(r"(`[^`\n]+`)")
_BARE_URL_RE = re.compile(r"(?:https?|tg)://\S+", re.IGNORECASE)
_URL_TAIL_RE = re.compile(r"[*_~|`.,;:!?)\]»\"']+$")
_HEADER_LINE_RE = re.compile(r"^#{1,6}\s+(.+?)\s*#*$")
_QUOTE_LINE_RE = re.compile(r"^>\s?(.*)$")
_STAR_BULLET_RE = re.compile(r"^\*[ \t]+(.+)$")
_LIST_LINE_RE = re.compile(r"^(?:-\s+|\d+[.)]\s+)")
_SENT_BOUNDARY_RE = re.compile(r"([.!?…]+(?:[»\"')\]*_~`])*)\s+")
_DOTTED_ABBR_RE = re.compile(r"(?:[A-Za-zА-Яа-яЁё]\.){2,}$")
_NON_SPLIT_ABBRS = frozenset({
    "г", "ул", "д", "кв", "стр", "корп", "обл", "см", "им", "руб", "коп", "тыс",
    "млн", "млрд", "др", "пр", "рис", "табл", "ст", "п", "ч", "мин", "сек",
    "mr", "mrs", "ms", "dr", "prof", "st", "ave", "blvd", "rd", "jl", "jln",
    "no", "vs", "etc", "inc", "ltd", "co", "jr", "sr", "approx", "est", "fig",
    "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec",
})
_PRE_CODE_RE = re.compile(r"<pre>\s*<code(?:\s+class=[\"'][^\"']*[\"'])?>([\s\S]*?)</code>\s*</pre>", re.I)
_PRE_ONLY_RE = re.compile(r"<pre>([\s\S]*?)</pre>", re.I)
_PYTHON_DUNDERS = frozenset({
    "init", "main", "name", "pycache", "file", "dir", "dict", "class", "slots",
    "all", "doc", "spec", "path", "version", "module", "package", "loader",
    "cached", "builtins", "debug", "future", "annotations", "bases", "mro",
    "subclasses", "wrapped", "qualname", "str", "repr", "len", "call", "new",
    "del", "eq", "ne", "lt", "le", "gt", "ge", "hash", "bool", "iter", "next",
    "enter", "exit", "aenter", "aexit", "aiter", "anext", "getattr",
    "getattribute", "setattr", "delattr", "getitem", "setitem", "delitem",
    "contains", "copy", "deepcopy", "reduce", "getstate", "setstate",
    "post_init", "init_subclass", "prepare", "match_args", "subclasshook",
    "missing", "format", "bytes", "int", "float", "index", "add", "sub", "mul",
    "truediv", "floordiv", "mod", "pow", "and", "or", "xor", "self", "func",
    "code", "globals", "closure", "defaults", "kwdefaults", "orig_bases",
})


def _is_python_dunder(token: str) -> bool:
    if not token:
        return False
    if token in _PYTHON_DUNDERS:
        return True
    return bool("_" in token and re.fullmatch(r"[a-z0-9_]+", token))


class _DunderGuard:
    """Narrow mdparse._DUNDER so real Python dunders stay literal while __Bohol__/__world__ italicize."""

    def fullmatch(self, s: str) -> bool:
        return _is_python_dunder(s)


def _wrap_md_flank(inner: str, delim: str) -> str:
    if not inner:
        return ""
    lead_len = len(inner) - len(inner.lstrip(" \t\r\n"))
    trail_stripped = inner.rstrip(" \t\r\n")
    trail_len = len(inner) - len(trail_stripped)
    core = inner[lead_len:len(inner) - trail_len] if trail_len else inner[lead_len:]
    if not core:
        return inner
    lead = inner[:lead_len]
    trail = inner[len(inner) - trail_len:] if trail_len else ""
    return f"{lead}{delim}{core}{delim}{trail}"


_HTML_TO_MD = (
    (re.compile(r"<pre>\s*<code(?:\s+class=[\"']language-([A-Za-z0-9_+\-]+)[\"'])?>([\s\S]*?)</code>\s*</pre>", re.I),
     lambda m: f"\n```{m.group(1) or ''}\n{html.unescape(m.group(2)).strip(chr(10))}\n```\n"),
    (re.compile(r"<pre>([\s\S]*?)</pre>", re.I),
     lambda m: f"\n```\n{html.unescape(m.group(1)).strip(chr(10))}\n```\n"),
    (re.compile(r"<code>([\s\S]*?)</code>", re.I),
     lambda m: f"`{html.unescape(m.group(1))}`"),
    (re.compile(r"<a\s+href=[\"']((?:https?|tg)://[^\"'\s]+)[\"'][^>]*>([\s\S]*?)</a>", re.I),
     lambda m: f"[{html.unescape(m.group(2))}]({html.unescape(m.group(1))})"),
    (re.compile(r"<(?:b|strong)>([\s\S]*?)</(?:b|strong)>", re.I),
     lambda m: _wrap_md_flank(html.unescape(m.group(1)), "**")),
    (re.compile(r"<(?:i|em)>([\s\S]*?)</(?:i|em)>", re.I),
     lambda m: _wrap_md_flank(html.unescape(m.group(1)), "__")),
    (re.compile(r"<(?:s|del|strike)>([\s\S]*?)</(?:s|del|strike)>", re.I),
     lambda m: _wrap_md_flank(html.unescape(m.group(1)), "~~")),
    (re.compile(r"<(?:tg-spoiler|span\s+class=[\"']tg-spoiler[\"'])>([\s\S]*?)</(?:tg-spoiler|span)>", re.I),
     lambda m: _wrap_md_flank(html.unescape(m.group(1)), "||")),
)
_MARKER_RE = re.compile(r"⟦TGE([0-9]+)⟧")
_BAD_MARKER_RE = re.compile(r"⟦\s*TGE|TGE\s*[0-9]+\s*⟧", re.IGNORECASE)
_LANG_SAFE_RE = re.compile(r"^[A-Za-z0-9_+\-]{1,32}$")
_WORD_RE = re.compile(r"[\w/\\]", re.UNICODE)


def _load_mdparse():
    here = Path(__file__).resolve().parent
    mod_path = here / "mdparse.py"
    if not mod_path.is_file():
        raise ImportError(f"mdparse.py not found next to {__file__}")
    spec = importlib.util.spec_from_file_location("_tg_format_mdparse", str(mod_path))
    module = importlib.util.module_from_spec(spec)
    sys.modules["_tg_format_mdparse"] = module
    spec.loader.exec_module(module)
    module._DUNDER = _DunderGuard()
    return module


mdparse = _load_mdparse()


def resolve_skill_path() -> Path | None:
    candidates = []
    env_path = (os.getenv("TG_FORMAT_SKILL_PATH") or "").strip()
    if env_path:
        candidates.append(Path(env_path))
    candidates.append(_DEFAULT_SHARED_SKILL)
    candidates.append(Path(__file__).resolve().with_name("SKILL.md"))
    candidates.append(Path.home() / ".claude/skills/tg-format/SKILL.md")
    for p in candidates:
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def _parse_int(text: str, pattern: str, default: int, lo: int = 1, hi: int = 100000) -> int:
    m = re.search(pattern, text, re.IGNORECASE)
    if not m:
        return default
    raw = re.sub(r"[\s\u00a0]", "", m.group(1))
    try:
        val = int(raw)
        return val if lo <= val <= hi else default
    except ValueError:
        return default


def _parse_skill(raw: bytes, source: str) -> dict:
    text = raw.decode("utf-8", errors="replace")
    sha12 = hashlib.sha256(raw).hexdigest()[:12]
    spec = dict(_BUILTIN_SPEC, source=source, sha12=sha12)

    m_lines = re.search(r"абзац[^\n]{0,40}?(\d+\s*[–-]\s*\d+)\s*строк", text, re.IGNORECASE)
    if m_lines:
        spec["paragraph_lines"] = re.sub(r"\s+", "", m_lines.group(1)).replace("-", "–")
    spec["paragraph_chars"] = _parse_int(text, r"абзац[^\n]{0,80}?до\s*~?(\d[\d\s]*)\s*знак", 250, 80, 1000)

    m_target = re.search(r"целевой\s+объ[ёе]м[^\n]{0,40}?до\s*\*?\*?(\d[\d\s]*[–-]\s*\d[\d\s]*)\s*знак", text, re.IGNORECASE)
    if m_target:
        spec["target_chars"] = re.sub(r"[\s\u00a0]+", "", m_target.group(1)).replace("-", "–")
    spec["max_chars"] = _parse_int(text, r"максимум[^\n]{0,60}?~\s*\*?\*?(\d[\d\s]*)\s*знак", 2000, 300, 10000)
    card_match = re.search(
        r"от\s*\*?\*?~?(\d[\d\s]*)[–-]\s*\d[\d\s]*\s*знак[^\n]{0,80}встав|встав[^\n]{0,40}от\s*\*?\*?~?(\d[\d\s]*)[–-]\s*\d[\d\s]*\s*знак",
        text,
        re.IGNORECASE,
    )
    if card_match:
        raw_card = re.sub(r"[\s\u00a0]", "", card_match.group(1) or card_match.group(2))
        try:
            val = int(raw_card)
            if 200 <= val <= 4000:
                spec["card_threshold"] = val
        except ValueError:
            pass

    m_emoji = re.search(r"\*\*(\d+\s*[–-]\s*\d+)\*\*\s*подходящ", text, re.IGNORECASE)
    if m_emoji:
        spec["emoji_range"] = re.sub(r"\s+", "", m_emoji.group(1)).replace("-", "–")

    spec["no_greetings"] = ("3008" in text) or ("без приветстви" in text.lower())
    spec["no_apologies"] = ("2715" in text) or ("без извинени" in text.lower())
    spec["forbid_headers"] = "# Заголовки" in text
    spec["forbid_blockquotes"] = "> Цитаты" in text
    spec["forbid_tables"] = "| a | b |" in text
    return spec


def get_spec(*, force: bool = False, now: float | None = None, log=None) -> dict:
    ts_now = time.monotonic() if now is None else float(now)
    if not force and _CACHE["spec"] is not None and (ts_now - _CACHE["checked_at"]) < _CHECK_INTERVAL_S:
        return _CACHE["spec"]

    _CACHE["checked_at"] = ts_now
    path = resolve_skill_path()
    if path is None:
        if _CACHE["spec"] is None:
            _CACHE["spec"] = dict(_BUILTIN_SPEC)
            _CACHE["path"] = None
            _CACHE["sig"] = None
        return _CACHE["spec"]

    try:
        st = path.stat()
        sig = (st.st_mtime_ns, st.st_size)
        if not force and _CACHE["path"] == str(path) and _CACHE["sig"] == sig and _CACHE["spec"] is not None:
            return _CACHE["spec"]
        raw = path.read_bytes()
        prev_sha = _CACHE["spec"]["sha12"] if _CACHE["spec"] else None
        spec = _parse_skill(raw, str(path))
        _CACHE["path"] = str(path)
        _CACHE["sig"] = sig
        _CACHE["spec"] = spec
        if log and spec["sha12"] != prev_sha:
            log(f"[tg-format] loaded SKILL.md sha12={spec['sha12']} path={path}")
        return spec
    except OSError:
        if _CACHE["spec"] is None:
            _CACHE["spec"] = dict(_BUILTIN_SPEC)
        return _CACHE["spec"]


def build_translation_rules(
    *, emojis: bool = True, preserve_tokens: bool = False, clean_source: bool = False, log=None
) -> str:
    spec = get_spec(log=log)
    max_para = min(spec["paragraph_chars"], 240)
    lines = [
        f"FORMATTING RULES (tg-format v1.3, spec {spec['sha12']}):",
        "- Fidelity first: keep 100% of real facts, numbers, dates, times, names, places, conditions, questions, and intent. Never invent facts, internal jargon, or catchphrases.",
        "- Short single-thought input (<= ~80 chars, 1 short clause/question, not a multi-question voice note): return a natural single-line translation (bold a central time, date, amount, or number if helpful).",
        "- Longer input (> ~80 chars), voice-transcript, or >= 2 sentences/questions/items:",
        "  1. Drop pure spoken filler clutter ('ну, короче, вот, в общем, в итоге, то есть, слушай, и вроде всё, а ну и' / 'so, uh, like, I mean, in the end, basically, that seems to be everything, oh and') AND filler greetings/apologies (rule 3008/2715: do NOT translate casual opening 'ну привет' / 'so hi' before real questions; keep a greeting ONLY if the whole message IS a greeting or wish). Merge repetitive spoken re-phrasings into crisp text while keeping every real fact.",
        "  2. Line 1 (mandatory): start directly with the core point, main plan, or main question in **bold**, followed by ONE blank line (\\n\\n) before details or lists.",
        f"  3. Mobile bubble rhythm: at most 2 short sentences per paragraph ({spec['paragraph_lines']} mobile lines, ~90–160 chars, never exceeding ~{max_para} chars or 3+ sentences in one block), separated by ONE blank line (\\n\\n).",
        "  4. Use lists whenever there are 2+ distinct routes, stages, dates, steps, timeline items, plans, options, conditions, action items, or questions: '- ' bullets for route stops/dates/plans/facts (e.g., '- **Jakarta (from the 11th):** ...'), '1. ...' for sequential actions or questions, with key **dates, times, durations, places, and numbers in bold**.",
        f"  5. Use canonical tg-format syntax ONLY: **bold** (main point, dates, times, numbers), __italic__ (titles/names), `code` (1-2 short codes/IDs), and triple-backtick ``` blocks on their own lines (no **/__/emojis inside ```) for verbatim quotes, addresses, requisites, or copyable templates (especially in messages >= ~{spec['card_threshold']} chars or explicit address/requisites blocks).",
        "  6. Forbidden syntax: NEVER output # headings, > blockquotes, Markdown tables (| a | b |), HTML tags, leading '* ' bullet lists (use '- '), or single *italic* / _italic_ emphasis.",
    ]
    if emojis:
        lines.append(
            f"  7. Emojis: add {spec['emoji_range']} fitting emojis by meaning outside code/links (0 added emojis for conflicts, bad news, outages, or money disputes)."
        )
    else:
        lines.append("  7. Emojis: do NOT add any new emojis.")
    if preserve_tokens:
        lines.append(
            "  8. Inline tokens like ⟦TGE0⟧ stand for custom emoji. Copy each token EXACTLY ONCE in each translation at its matching position. Never alter or spell them out."
        )
    if clean_source:
        lines.append(
            "  9. Clean transcript (\"formatted_source\"): return the input text in its detected original language with pure spoken filler clutter removed (never drop or invent any real fact, number, date, name, or condition). Bold the core point, key dates, and numbers, and format into crisp <= 2-sentence paragraphs or '- ' bullets (0 added emojis in \"formatted_source\")."
        )
    return "\n".join(lines)


def build_summary_prompt(lang: str = "ru", log=None) -> str:
    spec = get_spec(log=log)
    lang_label = {
        "ru": "Russian",
        "en": "English",
        "id": "Indonesian",
        "th": "Thai",
    }.get((lang or "").lower(), lang or "Russian")
    return (
        f"You are an expert editor writing crisp, phone-readable summaries in {lang_label} "
        f"following tg-format (spec {spec['sha12']}).\n"
        "- No greetings, apologies, or meta-intros.\n"
        "- Line 1: **main takeaway or decision in bold**.\n"
        f"- Rhythm: max {spec['paragraph_lines']} short lines (up to ~{spec['paragraph_chars']} chars) per paragraph, "
        f"separated by ONE blank line (\\n\\n). Target length up to {spec['target_chars']} chars (max ~{spec['max_chars']}).\n"
        "- Lists: put concrete actions, deadlines, numbers, or multiple questions in '- ' bullets or '1. ...' numbered lists on separate lines.\n"
        f"- Cards: for verbatim quotes, requisites, addresses, or copyable snippets in messages >= ~{spec['card_threshold']} chars, "
        "put them inside triple-backtick ``` blocks on their own lines (no **, __, or emojis inside ```).\n"
        "- Canonical syntax ONLY: **bold**, __italic__, ~~strike~~, `code`, ```block```, [label](https://...).\n"
        "- Forbidden: NEVER output # headings, > blockquotes, Markdown tables (| a | b |), HTML tags, or single *italic* / _italic_.\n"
        f"- Emojis: add {spec['emoji_range']} fitting emojis outside code/links (0 for conflicts, outages, bad news, or money disputes)."
    )


def _visible_len(text: str) -> int:
    s = _MD_LINK_RE.sub(r"\1", text)
    s = s.replace("**", "").replace("__", "").replace("~~", "").replace("||", "").replace("`", "")
    return len(s)


def _rhythm_protected_spans(line: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for m in _INLINE_CODE_RE.finditer(line):
        spans.append((m.start(), m.end()))
    for m in _MD_LINK_RE.finditer(line):
        spans.append((m.start(), m.end()))
    spans.extend(_bare_url_spans(line))

    def in_spans(pos: int) -> bool:
        return any(a <= pos < b for a, b in spans)

    for delim, dunder_guard in (("**", False), ("__", True), ("~~", False), ("||", False)):
        n = len(delim)
        c = delim[0]
        i = 0
        while i < len(line):
            if line.startswith(delim, i) and not in_spans(i):
                before = line[i - 1] if i > 0 else ""
                if (
                    i + n < len(line)
                    and not line[i + n].isspace()
                    and line[i + n] != c
                    and before != c
                    and not (before and _WORD_RE.match(before))
                ):
                    j = line.find(delim, i + n + 1)
                    found = -1
                    while j != -1:
                        after = line[j + n] if j + n < len(line) else ""
                        if (
                            not line[j - 1].isspace()
                            and line[j - 1] != c
                            and after != c
                            and not (after and _WORD_RE.match(after))
                            and not in_spans(j)
                        ):
                            if not (dunder_guard and _is_python_dunder(line[i + n:j])):
                                found = j
                            break
                        j = line.find(delim, j + 1)
                    if found != -1:
                        spans.append((i, found + n))
                        i = found + n
                        continue
            i += 1
    return spans


def _is_sentence_boundary(line: str, match: re.Match, spans: list[tuple[int, int]]) -> bool:
    start = match.start()
    end = match.end()
    if any(a < end and b > start for a, b in spans):
        return False
    # Check next visible starter char (skip leading formatting delimiters).
    idx = end
    while idx < len(line) and line[idx] in "*_~`«\"'(":
        idx += 1
    if idx >= len(line):
        return False
    nxt = line[idx]
    if not (nxt.isupper() or ord(nxt) > 0x2000):
        return False
    punct = match.group(1)
    if punct.startswith(".") and not punct.startswith(".."):
        before = line[:start]
        if _DOTTED_ABBR_RE.search(before + "."):
            return False
        m_word = re.search(r"([A-Za-zА-Яа-яЁё0-9]+)$", before)
        if m_word:
            tok = m_word.group(1)
            if tok.isdigit() or (len(tok) == 1 and tok.isalpha()) or tok.casefold() in _NON_SPLIT_ABBRS:
                return False
    return True


def _split_long_prose_line(line: str, max_chars: int = 240) -> list[str]:
    if _LIST_LINE_RE.match(line) or _visible_len(line) <= max_chars:
        return [line]
    spans = _rhythm_protected_spans(line)
    sentences: list[str] = []
    cur_start = 0
    for m in _SENT_BOUNDARY_RE.finditer(line):
        if _is_sentence_boundary(line, m, spans):
            chunk = line[cur_start:m.end()].rstrip()
            if chunk:
                sentences.append(chunk)
            cur_start = m.end()
    tail = line[cur_start:].strip()
    if tail:
        sentences.append(tail)
    if len(sentences) <= 1:
        return [line]

    groups: list[str] = []
    cur: list[str] = []
    for sent in sentences:
        if not cur:
            cur.append(sent)
            continue
        candidate = f"{' '.join(cur)} {sent}"
        if len(cur) < 2 and _visible_len(candidate) <= max_chars:
            cur.append(sent)
        else:
            groups.append(" ".join(cur))
            cur = [sent]
    if cur:
        groups.append(" ".join(cur))
    return groups


def enforce_mobile_rhythm(text: str, max_chars: int = 240) -> str:
    """Deterministically break long prose paragraphs (> max_chars visible) into <=2-sentence mobile blocks."""
    if not text:
        return ""
    parts = _FENCE_RE.split(str(text))
    rebuilt: list[str] = []
    for idx, part in enumerate(parts):
        if not part:
            continue
        if idx % 2 == 1:
            rebuilt.append(part)
            continue
        out_lines: list[str] = []
        for line in part.split("\n"):
            if not line.strip() or _LIST_LINE_RE.match(line.strip()):
                out_lines.append(line)
                continue
            chunks = _split_long_prose_line(line.strip(), max_chars=max_chars)
            out_lines.append("\n\n".join(chunks))
        rebuilt.append("\n".join(out_lines))
    return re.sub(r"\n{3,}", "\n\n", "".join(rebuilt))


def _clean_outside_fence(segment: str) -> str:
    raw_lines = segment.split("\n")
    out: list[str] = []
    quote_buf: list[str] = []

    def flush_quote() -> None:
        if not quote_buf:
            return
        body = "\n".join(quote_buf).strip("\n")
        quote_buf.clear()
        if body:
            out.append("")
            out.append("```")
            out.append(body)
            out.append("```")
            out.append("")

    for line in raw_lines:
        q = _QUOTE_LINE_RE.match(line)
        if q:
            quote_buf.append(q.group(1).rstrip())
            continue
        flush_quote()
        s = re.sub(r"[ \t\u00a0]+", " ", line).strip()
        if not s:
            out.append("")
            continue
        h = _HEADER_LINE_RE.match(s)
        if h:
            title = h.group(1).strip()
            if title and not (title.startswith("**") and title.endswith("**")):
                s = f"**{title}**"
            else:
                s = title
        else:
            b = _STAR_BULLET_RE.match(s)
            if b:
                s = f"- {b.group(1)}"
        s = re.sub(r"[ \t]+([,.;:!?])", r"\1", s)
        out.append(s)
    flush_quote()

    joined = "\n".join(out)
    joined = re.sub(r"\n{3,}", "\n\n", joined)
    return enforce_mobile_rhythm(joined, max_chars=240)


def clean_formatted_text(text: str) -> str:
    """Normalize whitespace and ban raw #/> syntax while keeping paragraphs, lists, and fences intact."""
    if not text:
        return ""
    s = str(text).replace("\r\n", "\n").replace("\r", "\n")
    # Preserve fenced code blocks untouched; clean everything outside.
    parts = _FENCE_RE.split(s)
    rebuilt: list[str] = []
    for idx, part in enumerate(parts):
        if not part:
            continue
        if idx % 2 == 1:
            rebuilt.append(part.strip("\n"))
        else:
            rebuilt.append(_clean_outside_fence(part))
    result = "".join(rebuilt)
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result.strip()


def _replace_links_outside_code(text: str, repl) -> str:
    parts = _FENCE_RE.split(text)
    out: list[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            out.append(part)
            continue
        inline_parts = _INLINE_CODE_RE.split(part)
        for j, ip in enumerate(inline_parts):
            if j % 2 == 1:
                out.append(ip)
            else:
                out.append(_MD_LINK_RE.sub(repl, ip))
    return "".join(out)


def _normalize_html_to_canonical(text: str) -> str:
    if "<" not in text:
        return text
    parts = _FENCE_RE.split(text)
    out: list[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            out.append(part)
            continue
        # Protect inline code tokens with placeholders so HTML tags wrapping `code`
        # (e.g. <b>run `ls`</b>) normalize cleanly without touching inside backticks.
        saved: list[str] = []
        sentinel = "\ue000TGC"
        while sentinel in part:
            sentinel += "X"

        def stash(m):
            pos = len(saved)
            saved.append(m.group(0))
            return f"{sentinel}{pos}\ue001"

        cur = _INLINE_CODE_RE.sub(stash, part)
        for rx, rep in _HTML_TO_MD:
            cur = rx.sub(rep, cur)
        for pos, raw_tok in enumerate(saved):
            cur = cur.replace(f"{sentinel}{pos}\ue001", raw_tok)
        out.append(cur)
    return "".join(out)


def strip_plain(text: str, *, keep_link_urls: bool = True) -> str:
    """Return clean plain text preserving paragraph breaks and lists (for IG, TTS, echo checks)."""
    if not text:
        return ""
    s = _normalize_html_to_canonical(str(text).replace("\r\n", "\n").replace("\r", "\n"))
    if keep_link_urls:
        s = _replace_links_outside_code(
            s,
            lambda m: m.group(2) if m.group(1).strip() == m.group(2).strip() else f"{m.group(1)} ({m.group(2)})",
        )
    else:
        s = _replace_links_outside_code(s, lambda m: m.group(1))
    s = clean_formatted_text(s)
    plain, _ = mdparse.parse(s, strict=True)
    return re.sub(r"\n{3,}", "\n\n", plain).strip()


def render_instagram(text: str) -> str:
    return strip_plain(text, keep_link_urls=True)


def render_telegram_entities(text: str, custom_records=()) -> tuple[str, list[dict]]:
    """Parse canonical tg-format markdown into (plain_text, mdparse entity dicts).

    When custom_records is provided, validates and restores each ⟦TGEk⟧ token
    exactly once while adjusting UTF-16 offsets/lengths of formatting entities.
    """
    cleaned = clean_formatted_text(_normalize_html_to_canonical(text or ""))
    plain, ents = mdparse.parse(cleaned, strict=True)
    ents = [dict(e) for e in ents if e.get("length", 0) > 0]
    if not mdparse.nested(ents):
        ents = _filter_nested(ents)

    if not custom_records:
        return plain, ents

    s_plain = mdparse.add_surrogate(plain)
    seen = set()
    matches = list(_MARKER_RE.finditer(s_plain))
    if not matches and custom_records:
        raise ValueError("missing marker")

    # Validate before mutating.
    pos_cursor = 0
    for m in matches:
        gap = s_plain[pos_cursor:m.start()]
        if _BAD_MARKER_RE.search(gap):
            raise ValueError("malformed marker")
        idx = int(m.group(1))
        if idx >= len(custom_records) or idx in seen or m.group(0) != f"⟦TGE{idx}⟧":
            raise ValueError("unexpected marker")
        seen.add(idx)
        pos_cursor = m.end()
    if _BAD_MARKER_RE.search(s_plain[pos_cursor:]) or len(seen) != len(custom_records):
        raise ValueError("missing marker")

    # Replace left-to-right maintaining exact UTF-16 indices in surrogate space.
    shift_acc = 0
    out_chunks: list[str] = []
    last = 0
    custom_ents: list[dict] = []
    for m in matches:
        idx = int(m.group(1))
        symbol, ident = custom_records[idx]
        sym_s = mdparse.add_surrogate(symbol)
        orig_start = m.start()
        orig_end = m.end()
        m_off = orig_start + shift_acc
        m_len = orig_end - orig_start
        s_len = len(sym_s)
        delta = s_len - m_len

        for e in ents:
            es = e["offset"]
            ee = es + e["length"]
            if es >= m_off + m_len:
                e["offset"] += delta
            elif es <= m_off and ee >= m_off + m_len:
                e["length"] += delta
            elif ee <= m_off:
                continue
            else:
                raise ValueError("marker overlaps formatting entity")

        custom_ents.append({
            "type": "custom_emoji",
            "offset": m_off,
            "length": s_len,
            "custom_emoji_id": ident,
        })
        out_chunks.append(s_plain[last:orig_start])
        out_chunks.append(sym_s)
        last = orig_end
        shift_acc += delta

    out_chunks.append(s_plain[last:])
    final_plain = mdparse.del_surrogate("".join(out_chunks))
    all_ents = [e for e in ents + custom_ents if e.get("length", 0) > 0]
    all_ents.sort(key=lambda x: (int(x["offset"]), -int(x["length"])))
    return final_plain, all_ents


def _filter_nested(ents: list[dict]) -> list[dict]:
    kept: list[dict] = []
    stack: list[dict] = []
    for e in sorted(ents, key=lambda x: (int(x["offset"]), -int(x["length"]))):
        while stack and stack[-1]["offset"] + stack[-1]["length"] <= e["offset"]:
            stack.pop()
        if stack and e["offset"] + e["length"] > stack[-1]["offset"] + stack[-1]["length"]:
            continue
        stack.append(e)
        kept.append(e)
    return kept


def _html_tags_for(ent: dict) -> tuple[str, str]:
    kind = ent["type"]
    if kind == "bold":
        return "<b>", "</b>"
    if kind == "italic":
        return "<i>", "</i>"
    if kind == "strikethrough":
        return "<s>", "</s>"
    if kind == "spoiler":
        return "<tg-spoiler>", "</tg-spoiler>"
    if kind == "code":
        return "<code>", "</code>"
    if kind == "pre":
        lang = ent.get("language") or ""
        if lang and _LANG_SAFE_RE.match(lang):
            return f'<pre><code class="language-{html.escape(lang, quote=True)}">', "</code></pre>"
        return "<pre>", "</pre>"
    if kind == "text_link":
        url = html.escape(ent.get("url") or "", quote=True)
        return f'<a href="{url}">', "</a>"
    return "", ""


def render_telegram_html(text: str) -> str:
    """Convert canonical tg-format markdown (or accidental HTML) into balanced, escaped Telegram HTML."""
    if not text:
        return ""
    cleaned = clean_formatted_text(_normalize_html_to_canonical(text))
    plain, ents = mdparse.parse(cleaned, strict=True)
    ents = _filter_nested([e for e in ents if e.get("length", 0) > 0 and _html_tags_for(e)[0]])
    if not ents:
        return html.escape(plain, quote=False)

    s_plain = mdparse.add_surrogate(plain)
    opens: dict[int, list[dict]] = {}
    closes: dict[int, list[dict]] = {}
    for e in sorted(ents, key=lambda x: (int(x["offset"]), -int(x["length"]))):
        start = int(e["offset"])
        end = start + int(e["length"])
        if 0 <= start < end <= len(s_plain):
            opens.setdefault(start, []).append(e)
            closes.setdefault(end, []).insert(0, e)

    points = sorted(set(opens) | set(closes))
    out: list[str] = []
    pos = 0
    for pt in points:
        if pt > pos:
            out.append(html.escape(mdparse.del_surrogate(s_plain[pos:pt]), quote=False))
        for e in closes.get(pt, ()):
            out.append(_html_tags_for(e)[1])
        for e in opens.get(pt, ()):
            out.append(_html_tags_for(e)[0])
        pos = pt
    if pos < len(s_plain):
        out.append(html.escape(mdparse.del_surrogate(s_plain[pos:]), quote=False))
    return "".join(out)


def render_telegram_quote_html(text: str) -> str:
    """Render HTML safe inside Telegram <blockquote expandable> (replaces nested <pre> with <code>)."""
    rendered = render_telegram_html(text)
    rendered = _PRE_CODE_RE.sub(r"<code>\1</code>", rendered)
    rendered = _PRE_ONLY_RE.sub(r"<code>\1</code>", rendered)
    return rendered


def _bare_url_spans(text: str) -> list[tuple[int, int]]:
    if "://" not in text:
        return []
    spans = []
    for m in _BARE_URL_RE.finditer(text):
        tail = _URL_TAIL_RE.search(m.group(0))
        stop = m.end() - (len(tail.group(0)) if tail else 0)
        if stop - m.start() > m.group(0).index("://") + 3:
            spans.append((m.start(), stop))
    return spans


def _protected_spans(text: str) -> list[tuple[int, int]]:
    spans = list(_bare_url_spans(text))
    for m in _INLINE_CODE_RE.finditer(text):
        spans.append((m.start(), m.end()))
    return spans


def _wrap_wa_span(inner: str, out_delim: str) -> str:
    if not out_delim or "\n" not in inner:
        return out_delim + inner + out_delim
    wrapped: list[str] = []
    for line in inner.split("\n"):
        m = re.match(r"^([ \t]*)(.*?)([ \t]*)$", line)
        if not m or not m.group(2):
            wrapped.append(line)
        else:
            wrapped.append(f"{m.group(1)}{out_delim}{m.group(2)}{out_delim}{m.group(3)}")
    return "\n".join(wrapped)


def _wa_convert_flank(
    text: str, delim: str, out_delim: str, *, dunder_guard: bool = False, per_line: bool = False
) -> str:
    n = len(delim)
    c = delim[0]
    spans = _protected_spans(text)

    def in_protected(j: int) -> bool:
        return any(a <= j < b for a, b in spans)

    out: list[str] = []
    i = 0
    while i < len(text):
        if text.startswith(delim, i) and not in_protected(i):
            before = text[i - 1] if i > 0 else ""
            if (
                i + n < len(text)
                and not text[i + n].isspace()
                and text[i + n] != c
                and before != c
                and not (before and _WORD_RE.match(before))
            ):
                j = text.find(delim, i + n + 1)
                found = -1
                while j != -1:
                    after = text[j + n] if j + n < len(text) else ""
                    if (
                        not text[j - 1].isspace()
                        and text[j - 1] != c
                        and after != c
                        and not (after and _WORD_RE.match(after))
                        and not in_protected(j)
                    ):
                        if not (dunder_guard and _is_python_dunder(text[i + n:j])):
                            found = j
                        break
                    j = text.find(delim, j + 1)
                if found != -1:
                    inner = text[i + n:found]
                    out.append(_wrap_wa_span(inner, out_delim) if per_line else out_delim + inner + out_delim)
                    i = found + n
                    continue
        out.append(text[i])
        i += 1
    return "".join(out)


def render_whatsapp(text: str) -> str:
    """Convert canonical tg-format markdown into native WhatsApp formatting."""
    if not text:
        return ""
    cleaned = clean_formatted_text(_normalize_html_to_canonical(text))
    parts = _FENCE_RE.split(cleaned)
    out: list[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            out.append(part)
            continue
        cur = _INLINE_CODE_RE.sub(lambda m: m.group(0), part)
        # Convert links only outside inline code, then convert flanks across inline code.
        inline_parts = _INLINE_CODE_RE.split(cur)
        for j, ip in enumerate(inline_parts):
            if j % 2 == 0:
                inline_parts[j] = _MD_LINK_RE.sub(
                    lambda m: m.group(2) if m.group(1).strip() == m.group(2).strip() else f"{m.group(1)} ({m.group(2)})",
                    ip,
                )
        cur = "".join(inline_parts)
        cur = _wa_convert_flank(cur, "**", "*", per_line=True)
        cur = _wa_convert_flank(cur, "__", "_", dunder_guard=True, per_line=True)
        cur = _wa_convert_flank(cur, "~~", "~", per_line=True)
        cur = _wa_convert_flank(cur, "||", "")
        out.append(cur)
    return re.sub(r"\n{3,}", "\n\n", "".join(out)).strip()
