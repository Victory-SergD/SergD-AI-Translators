'use strict';

/**
 * Unified tg-format loader, prompt builder, and WhatsApp/TTS renderer (Node.js stdlib only).
 * Mirrors tg_format.py with 5s throttled stat()/mtime hot-reload of SKILL.md.
 */
const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');

const DEFAULT_SHARED_SKILL = path.join(__dirname, 'SKILL.md');
const CHECK_INTERVAL_MS = 5000;

const BUILTIN_SPEC = Object.freeze({
  source: 'builtin',
  sha12: 'builtin',
  paragraphLines: '2–3',
  paragraphChars: 250,
  targetChars: '900–1500',
  maxChars: 2000,
  cardThreshold: 600,
  emojiRange: '1–2',
  noGreetings: true,
  noApologies: true,
  forbidHeaders: true,
  forbidBlockquotes: true,
  forbidTables: true,
});

const cache = {
  checkedAt: 0,
  filePath: null,
  sig: null,
  spec: null,
};

const FENCE_RE = /(```[\s\S]*?```)/g;
const INLINE_CODE_RE = /(`[^`\n]+`)/g;
const MD_LINK_RE = /\[([^\]]+?)\]\(((?:https?|tg):\/\/[^)\s]+?)\)/gi;
const BARE_URL_RE = /(?:https?|tg):\/\/\S+/gi;
const URL_TAIL_RE = /[*_~|`.,;:!?)\]»"']+$/;
const HEADER_LINE_RE = /^#{1,6}\s+(.+?)\s*#*$/;
const QUOTE_LINE_RE = /^>\s?(.*)$/;
const STAR_BULLET_RE = /^\*[ \t]+(.+)$/;
const LIST_LINE_RE = /^(?:-\s+|\d+[.)]\s+)/;
const SENT_BOUNDARY_RE = /([.!?…]+(?:[»"')\]*_~`])*)\s+/g;
const DOTTED_ABBR_RE = /(?:[A-Za-zА-Яа-яЁё]\.){2,}$/;
const NON_SPLIT_ABBRS = new Set([
  'г', 'ул', 'д', 'кв', 'стр', 'корп', 'обл', 'см', 'им', 'руб', 'коп', 'тыс',
  'млн', 'млрд', 'др', 'пр', 'рис', 'табл', 'ст', 'п', 'ч', 'мин', 'сек',
  'mr', 'mrs', 'ms', 'dr', 'prof', 'st', 'ave', 'blvd', 'rd', 'jl', 'jln',
  'no', 'vs', 'etc', 'inc', 'ltd', 'co', 'jr', 'sr', 'approx', 'est', 'fig',
  'jan', 'feb', 'mar', 'apr', 'jun', 'jul', 'aug', 'sep', 'sept', 'oct', 'nov', 'dec',
]);
const WORD_RE = /[\p{L}\p{N}_/\\]/u;
const PYTHON_DUNDERS = new Set([
  'init', 'main', 'name', 'pycache', 'file', 'dir', 'dict', 'class', 'slots',
  'all', 'doc', 'spec', 'path', 'version', 'module', 'package', 'loader',
  'cached', 'builtins', 'debug', 'future', 'annotations', 'bases', 'mro',
  'subclasses', 'wrapped', 'qualname', 'str', 'repr', 'len', 'call', 'new',
  'del', 'eq', 'ne', 'lt', 'le', 'gt', 'ge', 'hash', 'bool', 'iter', 'next',
  'enter', 'exit', 'aenter', 'aexit', 'aiter', 'anext', 'getattr',
  'getattribute', 'setattr', 'delattr', 'getitem', 'setitem', 'delitem',
  'contains', 'copy', 'deepcopy', 'reduce', 'getstate', 'setstate',
  'post_init', 'init_subclass', 'prepare', 'match_args', 'subclasshook',
  'missing', 'format', 'bytes', 'int', 'float', 'index', 'add', 'sub', 'mul',
  'truediv', 'floordiv', 'mod', 'pow', 'and', 'or', 'xor', 'self', 'func',
  'code', 'globals', 'closure', 'defaults', 'kwdefaults', 'orig_bases',
]);

function isPythonDunder(token) {
  if (!token) return false;
  if (PYTHON_DUNDERS.has(token)) return true;
  return token.includes('_') && /^[a-z0-9_]+$/.test(token);
}

function unescapeHtml(str) {
  if (!str || !str.includes('&')) return str || '';
  return str
    .replace(/&#(\d+);/g, (_, d) => {
      const code = Number(d);
      return Number.isInteger(code) && code >= 0 && code <= 0x10ffff ? String.fromCodePoint(code) : _;
    })
    .replace(/&#x([0-9a-f]+);/gi, (_, h) => {
      const code = parseInt(h, 16);
      return Number.isInteger(code) && code >= 0 && code <= 0x10ffff ? String.fromCodePoint(code) : _;
    })
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&apos;/g, "'")
    .replace(/&amp;/g, '&');
}

function wrapMdFlank(inner, delim) {
  if (!inner) return '';
  const m = /^([ \t\r\n]*)([\s\S]*?)([ \t\r\n]*)$/.exec(inner);
  if (!m || !m[2]) return inner;
  return `${m[1]}${delim}${m[2]}${delim}${m[3]}`;
}

function resolveSkillPath() {
  const candidates = [];
  const envPath = String(process.env.TG_FORMAT_SKILL_PATH || '').trim();
  if (envPath) candidates.push(envPath);
  candidates.push(DEFAULT_SHARED_SKILL);
  candidates.push(path.join(__dirname, 'SKILL.md'));
  candidates.push(path.join(os.homedir(), '.claude', 'skills', 'tg-format', 'SKILL.md'));
  for (const p of candidates) {
    try {
      if (fs.statSync(p).isFile()) return p;
    } catch (_) {}
  }
  return null;
}

function parseIntParam(text, re, fallback, lo = 1, hi = 100000) {
  const m = re.exec(text);
  if (!m) return fallback;
  const val = Number(m[1].replace(/[\s\u00a0]/g, ''));
  return Number.isInteger(val) && val >= lo && val <= hi ? val : fallback;
}

function parseSkill(buf, source) {
  const text = buf.toString('utf8');
  const sha12 = crypto.createHash('sha256').update(buf).digest('hex').slice(0, 12);
  const spec = { ...BUILTIN_SPEC, source, sha12 };

  const mLines = /абзац[^\n]{0,40}?(\d+\s*[–-]\s*\d+)\s*строк/i.exec(text);
  if (mLines) spec.paragraphLines = mLines[1].replace(/\s+/g, '').replace('-', '–');
  spec.paragraphChars = parseIntParam(text, /абзац[^\n]{0,80}?до\s*~?(\d[\d\s]*)\s*знак/i, 250, 80, 1000);

  const mTarget = /целевой\s+объ[ёе]м[^\n]{0,40}?до\s*\*?\*?(\d[\d\s]*[–-]\s*\d[\d\s]*)\s*знак/i.exec(text);
  if (mTarget) spec.targetChars = mTarget[1].replace(/[\s\u00a0]+/g, '').replace('-', '–');
  spec.maxChars = parseIntParam(text, /максимум[^\n]{0,60}?~\s*\*?\*?(\d[\d\s]*)\s*знак/i, 2000, 300, 10000);
  const mCard = /от\s*\*?\*?~?(\d[\d\s]*)[–-]\s*\d[\d\s]*\s*знак[^\n]{0,80}встав|встав[^\n]{0,40}от\s*\*?\*?~?(\d[\d\s]*)[–-]\s*\d[\d\s]*\s*знак/i.exec(text);
  if (mCard) {
    const val = Number((mCard[1] || mCard[2]).replace(/[\s\u00a0]/g, ''));
    if (Number.isInteger(val) && val >= 200 && val <= 4000) spec.cardThreshold = val;
  }

  const mEmoji = /\*\*(\d+\s*[–-]\s*\d+)\*\*\s*подходящ/i.exec(text);
  if (mEmoji) spec.emojiRange = mEmoji[1].replace(/\s+/g, '').replace('-', '–');

  spec.noGreetings = text.includes('3008') || /без приветстви/i.test(text);
  spec.noApologies = text.includes('2715') || /без извинени/i.test(text);
  spec.forbidHeaders = text.includes('# Заголовки');
  spec.forbidBlockquotes = text.includes('> Цитаты');
  spec.forbidTables = text.includes('| a | b |');
  return spec;
}

function getSpec({ force = false, now = Date.now(), log = null } = {}) {
  if (!force && cache.spec && now - cache.checkedAt < CHECK_INTERVAL_MS) {
    return cache.spec;
  }
  cache.checkedAt = now;
  const filePath = resolveSkillPath();
  if (!filePath) {
    if (!cache.spec) {
      cache.spec = { ...BUILTIN_SPEC };
      cache.filePath = null;
      cache.sig = null;
    }
    return cache.spec;
  }
  try {
    const st = fs.statSync(filePath);
    const sig = `${st.mtimeMs}:${st.size}`;
    if (!force && cache.filePath === filePath && cache.sig === sig && cache.spec) {
      return cache.spec;
    }
    const buf = fs.readFileSync(filePath);
    const prevSha = cache.spec ? cache.spec.sha12 : null;
    const spec = parseSkill(buf, filePath);
    cache.filePath = filePath;
    cache.sig = sig;
    cache.spec = spec;
    if (typeof log === 'function' && spec.sha12 !== prevSha) {
      log(`[tg-format] loaded SKILL.md sha12=${spec.sha12} path=${filePath}`);
    }
    return spec;
  } catch (_) {
    if (!cache.spec) cache.spec = { ...BUILTIN_SPEC };
    return cache.spec;
  }
}

function buildTranslationRules({ emojis = true, preserveTokens = false, cleanSource = false, log = null } = {}) {
  const spec = getSpec({ log });
  const maxPara = Math.min(spec.paragraphChars, 240);
  const lines = [
    `FORMATTING RULES (tg-format v1.3, spec ${spec.sha12}):`,
    '- Fidelity first: keep 100% of real facts, numbers, dates, times, names, places, conditions, questions, and intent. Never invent facts, internal jargon, or catchphrases.',
    '- Short single-thought input (<= ~80 chars, 1 short clause/question, not a multi-question voice note): return a natural single-line translation (bold a central time, date, amount, or number if helpful).',
    '- Longer input (> ~80 chars), voice-transcript, or >= 2 sentences/questions/items:',
    '  1. Drop pure spoken filler clutter (\'ну, короче, вот, в общем, в итоге, то есть, слушай, и вроде всё, а ну и\' / \'so, uh, like, I mean, in the end, basically, that seems to be everything, oh and\') AND filler greetings/apologies (rule 3008/2715: do NOT translate casual opening \'ну привет\' / \'so hi\' before real questions; keep a greeting ONLY if the whole message IS a greeting or wish). Merge repetitive spoken re-phrasings into crisp text while keeping every real fact.',
    '  2. Line 1 (mandatory): start directly with the core point, main plan, or main question in **bold**, followed by ONE blank line (\\n\\n) before details or lists.',
    `  3. Mobile bubble rhythm: at most 2 short sentences per paragraph (${spec.paragraphLines} mobile lines, ~90–160 chars, never exceeding ~${maxPara} chars or 3+ sentences in one block), separated by ONE blank line (\\n\\n).`,
    '  4. Use lists whenever there are 2+ distinct routes, stages, dates, steps, timeline items, plans, options, conditions, action items, or questions: \'- \' bullets for route stops/dates/plans/facts (e.g., \'- **Jakarta (from the 11th):** ...\'), \'1. ...\' for sequential actions or questions, with key **dates, times, durations, places, and numbers in bold**.',
    `  5. Use canonical tg-format syntax ONLY: **bold** (main point, dates, times, numbers), __italic__ (titles/names), \`code\` (1-2 short codes/IDs), and triple-backtick \`\`\` blocks on their own lines (no **/__/emojis inside \`\`\`) for verbatim quotes, addresses, requisites, or copyable templates (especially in messages >= ~${spec.cardThreshold} chars or explicit address/requisites blocks).`,
    '  6. Forbidden syntax: NEVER output # headings, > blockquotes, Markdown tables (| a | b |), HTML tags, leading \'* \' bullet lists (use \'- \'), or single *italic* / _italic_ emphasis.',
  ];
  if (emojis) {
    lines.push(
      `  7. Emojis: add ${spec.emojiRange} fitting emojis by meaning outside code/links (0 added emojis for conflicts, bad news, outages, or money disputes).`,
    );
  } else {
    lines.push('  7. Emojis: do NOT add any new emojis.');
  }
  if (preserveTokens) {
    lines.push(
      '  8. Inline tokens like ⟦TGE0⟧ stand for custom emoji. Copy each token EXACTLY ONCE in each translation at its matching position. Never alter or spell them out.',
    );
  }
  if (cleanSource) {
    lines.push(
      '  9. Clean transcript ("formatted_source"): return the input text in its detected original language with pure spoken filler clutter removed (never drop or invent any real fact, number, date, name, or condition). Bold the core point, key dates, and numbers, and format into crisp <= 2-sentence paragraphs or \'- \' bullets (0 added emojis in "formatted_source").',
    );
  }
  return lines.join('\n');
}

function visibleLen(text) {
  return String(text || '')
    .replace(MD_LINK_RE, '$1')
    .replace(/\*\*|__|~~|\|\||`/g, '')
    .length;
}

function rhythmProtectedSpans(line) {
  const spans = protectedSpans(line);
  const inSpans = (pos) => spans.some(([a, b]) => a <= pos && pos < b);
  for (const [delim, dunderGuard] of [['**', false], ['__', true], ['~~', false], ['||', false]]) {
    const n = delim.length;
    const ch = delim[0];
    let i = 0;
    while (i < line.length) {
      if (line.startsWith(delim, i) && !inSpans(i)) {
        const before = i > 0 ? line[i - 1] : '';
        const next = i + n < line.length ? line[i + n] : '';
        if (next && !/\s/.test(next) && next !== ch && before !== ch && !(before && WORD_RE.test(before))) {
          let j = line.indexOf(delim, i + n + 1);
          let found = -1;
          while (j !== -1) {
            const prev = line[j - 1];
            const after = j + n < line.length ? line[j + n] : '';
            if (!/\s/.test(prev) && prev !== ch && after !== ch && !(after && WORD_RE.test(after)) && !inSpans(j)) {
              if (!(dunderGuard && isPythonDunder(line.slice(i + n, j)))) {
                found = j;
              }
              break;
            }
            j = line.indexOf(delim, j + 1);
          }
          if (found !== -1) {
            spans.push([i, found + n]);
            i = found + n;
            continue;
          }
        }
      }
      i += 1;
    }
  }
  return spans;
}

function isSentenceBoundary(line, match, spans) {
  const start = match.index;
  const end = start + match[0].length;
  if (spans.some(([a, b]) => a < end && b > start)) return false;
  let idx = end;
  while (idx < line.length && '*_~`«"\'('.includes(line[idx])) idx += 1;
  if (idx >= line.length) return false;
  const nxt = line[idx];
  const isUpper = /\p{Lu}/u.test(nxt);
  if (!isUpper && nxt.codePointAt(0) <= 0x2000) return false;
  const punct = match[1];
  if (punct.startsWith('.') && !punct.startsWith('..')) {
    const before = line.slice(0, start);
    if (DOTTED_ABBR_RE.test(`${before}.`)) return false;
    const mWord = /([A-Za-zА-Яа-яЁё0-9]+)$/.exec(before);
    if (mWord) {
      const tok = mWord[1];
      if (/^\d+$/.test(tok) || (tok.length === 1 && /\p{L}/u.test(tok)) || NON_SPLIT_ABBRS.has(tok.toLowerCase())) {
        return false;
      }
    }
  }
  return true;
}

function splitLongProseLine(line, maxChars = 240) {
  if (LIST_LINE_RE.test(line) || visibleLen(line) <= maxChars) return [line];
  const spans = rhythmProtectedSpans(line);
  const sentences = [];
  let curStart = 0;
  SENT_BOUNDARY_RE.lastIndex = 0;
  let m;
  while ((m = SENT_BOUNDARY_RE.exec(line)) !== null) {
    if (isSentenceBoundary(line, m, spans)) {
      const chunk = line.slice(curStart, m.index + m[0].length).replace(/\s+$/, '');
      if (chunk) sentences.push(chunk);
      curStart = m.index + m[0].length;
    }
  }
  const tail = line.slice(curStart).trim();
  if (tail) sentences.push(tail);
  if (sentences.length <= 1) return [line];

  const groups = [];
  let cur = [];
  for (const sent of sentences) {
    if (!cur.length) {
      cur.push(sent);
      continue;
    }
    const candidate = `${cur.join(' ')} ${sent}`;
    if (cur.length < 2 && visibleLen(candidate) <= maxChars) {
      cur.push(sent);
    } else {
      groups.push(cur.join(' '));
      cur = [sent];
    }
  }
  if (cur.length) groups.push(cur.join(' '));
  return groups;
}

function enforceMobileRhythm(text, maxChars = 240) {
  if (!text) return '';
  const parts = String(text).split(FENCE_RE);
  const rebuilt = [];
  for (let i = 0; i < parts.length; i++) {
    const part = parts[i];
    if (!part) continue;
    if (i % 2 === 1) {
      rebuilt.push(part);
      continue;
    }
    const outLines = part.split('\n').map((line) => {
      const trimmed = line.trim();
      if (!trimmed || LIST_LINE_RE.test(trimmed)) return line;
      return splitLongProseLine(trimmed, maxChars).join('\n\n');
    });
    rebuilt.push(outLines.join('\n'));
  }
  return rebuilt.join('').replace(/\n{3,}/g, '\n\n');
}

function cleanOutsideFence(segment) {
  const lines = segment.split('\n');
  const out = [];
  let quoteBuf = [];

  const flushQuote = () => {
    if (!quoteBuf.length) return;
    const body = quoteBuf.join('\n').replace(/^\n+|\n+$/g, '');
    quoteBuf = [];
    if (body) {
      out.push('', '```', body, '```', '');
    }
  };

  for (const line of lines) {
    const q = QUOTE_LINE_RE.exec(line);
    if (q) {
      quoteBuf.push(q[1].replace(/\s+$/, ''));
      continue;
    }
    flushQuote();
    let s = line.replace(/[ \t\u00a0]+/g, ' ').trim();
    if (!s) {
      out.push('');
      continue;
    }
    const h = HEADER_LINE_RE.exec(s);
    if (h) {
      const title = h[1].trim();
      s = title && !(title.startsWith('**') && title.endsWith('**')) ? `**${title}**` : title;
    } else {
      const b = STAR_BULLET_RE.exec(s);
      if (b) s = `- ${b[1]}`;
    }
    s = s.replace(/[ \t]+([,.;:!?])/g, '$1');
    out.push(s);
  }
  flushQuote();
  return enforceMobileRhythm(out.join('\n').replace(/\n{3,}/g, '\n\n'), 240);
}

function cleanFormattedText(text) {
  if (!text) return '';
  const s = String(text).replace(/\r\n/g, '\n').replace(/\r/g, '\n');
  const parts = s.split(FENCE_RE);
  const out = [];
  for (let i = 0; i < parts.length; i++) {
    const part = parts[i];
    if (!part) continue;
    if (i % 2 === 1) {
      out.push(part.replace(/^\n+|\n+$/g, ''));
    } else {
      out.push(cleanOutsideFence(part));
    }
  }
  return out.join('').replace(/\n{3,}/g, '\n\n').trim();
}

function bareUrlSpans(text) {
  if (!text.includes('://')) return [];
  const spans = [];
  BARE_URL_RE.lastIndex = 0;
  let m;
  while ((m = BARE_URL_RE.exec(text)) !== null) {
    const tail = URL_TAIL_RE.exec(m[0]);
    const stop = m.index + m[0].length - (tail ? tail[0].length : 0);
    if (stop - m.index > m[0].indexOf('://') + 3) {
      spans.push([m.index, stop]);
    }
  }
  return spans;
}

function protectedSpans(text) {
  const spans = bareUrlSpans(text);
  INLINE_CODE_RE.lastIndex = 0;
  let m;
  while ((m = INLINE_CODE_RE.exec(text)) !== null) {
    spans.push([m.index, m.index + m[0].length]);
  }
  return spans;
}

function wrapWhatsAppSpan(inner, outDelim) {
  if (!outDelim || !inner.includes('\n')) {
    return outDelim + inner + outDelim;
  }
  return inner.split('\n').map((line) => {
    const m = /^([ \t]*)(.*?)([ \t]*)$/.exec(line);
    if (!m || !m[2]) return line;
    return `${m[1]}${outDelim}${m[2]}${outDelim}${m[3]}`;
  }).join('\n');
}

function convertFlank(text, delim, outDelim, { dunderGuard = false, perLine = false } = {}) {
  const n = delim.length;
  const ch = delim[0];
  const spans = protectedSpans(text);
  const inProtected = (j) => spans.some(([a, b]) => a <= j && j < b);

  let out = '';
  let i = 0;
  while (i < text.length) {
    if (text.startsWith(delim, i) && !inProtected(i)) {
      const before = i > 0 ? text[i - 1] : '';
      const next = i + n < text.length ? text[i + n] : '';
      if (next && !/\s/.test(next) && next !== ch && before !== ch && !(before && WORD_RE.test(before))) {
        let j = text.indexOf(delim, i + n + 1);
        let found = -1;
        while (j !== -1) {
          const prev = text[j - 1];
          const after = j + n < text.length ? text[j + n] : '';
          if (!/\s/.test(prev) && prev !== ch && after !== ch && !(after && WORD_RE.test(after)) && !inProtected(j)) {
            if (!(dunderGuard && isPythonDunder(text.slice(i + n, j)))) {
              found = j;
            }
            break;
          }
          j = text.indexOf(delim, j + 1);
        }
        if (found !== -1) {
          const inner = text.slice(i + n, found);
          out += perLine ? wrapWhatsAppSpan(inner, outDelim) : outDelim + inner + outDelim;
          i = found + n;
          continue;
        }
      }
    }
    out += text[i];
    i += 1;
  }
  return out;
}

function normalizeHtmlToCanonical(text) {
  if (!text || !text.includes('<')) return text || '';
  const parts = text.split(FENCE_RE);
  return parts.map((part, idx) => {
    if (idx % 2 === 1) return part;
    const saved = [];
    let sentinel = '\ue000TGC';
    while (part.includes(sentinel)) sentinel += 'X';
    let cur = part.replace(INLINE_CODE_RE, (tok) => {
      const pos = saved.length;
      saved.push(tok);
      return `${sentinel}${pos}\ue001`;
    });
    cur = cur
      .replace(/<pre>\s*<code(?:\s+class=["']language-([A-Za-z0-9_+-]+)["'])?>([\s\S]*?)<\/code>\s*<\/pre>/gi,
        (_, lang, body) => `\n\`\`\`${lang || ''}\n${unescapeHtml(body).replace(/^\n+|\n+$/g, '')}\n\`\`\`\n`)
      .replace(/<pre>([\s\S]*?)<\/pre>/gi,
        (_, body) => `\n\`\`\`\n${unescapeHtml(body).replace(/^\n+|\n+$/g, '')}\n\`\`\`\n`)
      .replace(/<code>([\s\S]*?)<\/code>/gi, (_, body) => `\`${unescapeHtml(body)}\``)
      .replace(/<a\s+href=["']((?:https?|tg):\/\/[^"'\s]+)["'][^>]*>([\s\S]*?)<\/a>/gi,
        (_, url, label) => `[${unescapeHtml(label)}](${unescapeHtml(url)})`)
      .replace(/<(?:b|strong)>([\s\S]*?)<\/(?:b|strong)>/gi, (_, body) => wrapMdFlank(unescapeHtml(body), '**'))
      .replace(/<(?:i|em)>([\s\S]*?)<\/(?:i|em)>/gi, (_, body) => wrapMdFlank(unescapeHtml(body), '__'))
      .replace(/<(?:s|del|strike)>([\s\S]*?)<\/(?:s|del|strike)>/gi, (_, body) => wrapMdFlank(unescapeHtml(body), '~~'))
      .replace(/<(?:tg-spoiler|span\s+class=["']tg-spoiler["'])>([\s\S]*?)<\/(?:tg-spoiler|span)>/gi,
        (_, body) => wrapMdFlank(unescapeHtml(body), '||'));
    for (let pos = 0; pos < saved.length; pos++) {
      cur = cur.replace(`${sentinel}${pos}\ue001`, saved[pos]);
    }
    return cur;
  }).join('');
}

function renderWhatsApp(text) {
  if (!text) return '';
  const cleaned = cleanFormattedText(normalizeHtmlToCanonical(text));
  const parts = cleaned.split(FENCE_RE);
  const converted = parts.map((part, idx) => {
    if (idx % 2 === 1) return part;
    const inlineParts = part.split(INLINE_CODE_RE);
    let cur = inlineParts.map((ip, j) => (
      j % 2 === 1 ? ip : ip.replace(MD_LINK_RE, (_, label, url) => (label.trim() === url.trim() ? url : `${label} (${url})`))
    )).join('');
    cur = convertFlank(cur, '**', '*', { perLine: true });
    cur = convertFlank(cur, '__', '_', { dunderGuard: true, perLine: true });
    cur = convertFlank(cur, '~~', '~', { perLine: true });
    cur = convertFlank(cur, '||', '');
    return cur;
  }).join('');
  return converted.replace(/\n{3,}/g, '\n\n').trim();
}

function stripForTts(text) {
  if (!text) return '';
  const cleaned = cleanFormattedText(normalizeHtmlToCanonical(text));
  const parts = cleaned.split(FENCE_RE);
  const out = parts.map((part, idx) => {
    if (idx % 2 === 1) {
      return part.replace(/^```[A-Za-z0-9_+-]*\n?/, '').replace(/\n?```$/, '').trim();
    }
    const inlineParts = part.split(INLINE_CODE_RE);
    let cur = inlineParts.map((ip, j) => (j % 2 === 1 ? ip : ip.replace(MD_LINK_RE, '$1'))).join('');
    cur = convertFlank(cur, '**', '');
    cur = convertFlank(cur, '__', '', { dunderGuard: true });
    cur = convertFlank(cur, '~~', '');
    cur = convertFlank(cur, '||', '');
    cur = convertFlank(cur, '*', '');
    cur = convertFlank(cur, '_', '', { dunderGuard: true });
    cur = convertFlank(cur, '~', '');
    return cur.split(INLINE_CODE_RE).map((ip, j) => (j % 2 === 1 ? ip.slice(1, -1) : ip)).join('');
  }).join('');
  return out.replace(/\n{3,}/g, '\n\n').trim();
}

module.exports = {
  resolveSkillPath,
  getSpec,
  buildTranslationRules,
  enforceMobileRhythm,
  cleanFormattedText,
  renderWhatsApp,
  stripForTts,
};
