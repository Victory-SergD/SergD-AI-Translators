---
name: tg-format
description: Phone-first formatting specification for AI messenger translators (Telegram, WhatsApp, Instagram Direct). Turns dense AI outputs and voice transcripts into clean, scannable mobile messages without walls of text, using strict Markdown entities and copyable cards.
---

# Phone-First Messenger Formatting (`tg-format`)

This specification defines how the translator bots (and any AI assistant adopting this skill) format translations, voice transcripts, and summaries so they read effortlessly on a phone screen in **5 seconds**.

## Core Readability Principles

1. **Direct start — без приветствий и без извинений:** Never invent filler greetings, meta-intros ("Here is your translation:"), or apologies. Lead with the speaker's core point or main question in **bold** when a message spans multiple blocks.
2. **Preserve 100% of facts:** Keep every number, date, deadline, proper name, URL, and question intact. For long voice transcripts, drop pure spoken filler clutter ("um", "uh", "like", "you know" / "ну", "короче", "вот", "в общем") without changing meaning or tone.
3. **Short-message fast path:** When the input is a single short thought (`<= ~140` chars, 1 sentence or question), return a natural one-line translation without forced headings or bullet lists.
4. **Phone rhythm:** абзац — **2–3 строки (до ~250 знаков)**, separated by one blank line (`\n\n`). Never emit a dense wall of 4+ sentences.
   - Целевой объём развёрнутого сообщения или резюме — **до 900–1500 знаков** (one mobile screen).
   - Максимум для сложной сводки — **~2000 знаков**.
5. **Key facts pop visually:** Wrap key dates, times, amounts, deadlines, and the opening takeaway in **bold**; titles and proper terms in `__italic__`; 1–2 short codes/IDs in inline `` `code` ``.
6. **Lists for 2+ items:** Whenever there are 2+ distinct questions, options, steps, or action items, put them in a numbered list (`1. ...`, `2. ...`) or `- ` bullets on separate lines.
7. **Copyable cards (```` ``` ````) for dense blocks:** In longer messages (**от ~600–700 знаков**), put verbatim quotes, addresses, requisites, commands, or ready-to-forward templates inside triple-backtick ```` ``` ```` blocks on their own lines (with zero formatting or emojis inside the block).
8. **Balanced emojis:** Add **1–2** подходящих по смыслу эмодзи outside code blocks and links. Add **0** extra emojis on conflicts, bad news, outages, or money disputes.

## Canonical Syntax (`mdparse` Strict Mode)

| Input syntax | Telegram (UTF-16 entities) | WhatsApp | Instagram Direct | TTS / Plain |
|---|---|---|---|---|
| `**text**` | **bold** | `*text*` | `text` | `text` |
| `__text__` | _italic_ | `_text_` | `text` | `text` |
| `~~text~~` | ~~strikethrough~~ | `~text~` | `text` | `text` |
| `\|\|text\|\|` | spoiler | `text` | `text` | `text` |
| `` `code` `` | monospace | `` `code` `` | `code` | `code` |
| ```` ```block``` ```` | copyable card | ```` ```block``` ```` | clean paragraph | spoken text |
| `[label](https://...)` | clickable link | `label (https://...)` | `label (https://...)` | `label` |

### Forbidden Syntax (Never Output)

- `# Заголовки` — use a **Bold subheading:** on its own line instead.
- `> Цитаты` — use a triple-backtick ```` ``` ```` card instead.
- Markdown tables (`| a | b |`) — use a numbered list or a compact ```` ``` ```` block instead.
- Raw HTML tags (`<b>`, `<i>`, `<pre>`) — use canonical Markdown tokens above.
- Single `*italic*` or `_italic_` — use `__double underscores__` for italic so Python identifiers like `my_var` and `__init__` stay literal.

## Hot-Reload Behavior

Both Python (`tg_format.py`) and Node.js (`tg_format.js`) check `SKILL.md` modification time at most once every **5 seconds**. Edits to this file apply automatically to all running translators without restarting any service.
