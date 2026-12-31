# shared/tg-format — Phone-First Formatting Engine & AI Skill

Reusable formatting specification (`SKILL.md`) and lightweight zero-dependency loaders/renderers in **Python** and **Node.js** that keep AI translations, voice transcripts, and summaries scannable on mobile screens.

## Files

- `SKILL.md` — single source of truth for readability rules (short paragraphs, bold lead line, numbered lists, copyable ```` ``` ```` cards, forbidden syntax). Hot-reloaded every **5 seconds** without restarting running bots.
- `mdparse.py` — strict Markdown → UTF-16 Telegram `MessageEntity` parser.
- `tg_format.py` — Python loader, prompt builders (`build_translation_rules`, `build_summary_prompt`), and renderers (`render_telegram_entities`, `render_telegram_html`, `render_whatsapp`, `render_instagram`, `strip_plain`).
- `tg_format.js` — Node.js equivalent (`getSpec`, `buildTranslationRules`, `cleanFormattedText`, `renderWhatsApp`, `stripForTts`).
- `test_tg_format.py` / `test_tg_format.js` — offline unit tests.

## Use as a Claude Code / Agent Skill

```bash
mkdir -p ~/.claude/skills/tg-format
cp shared/tg-format/SKILL.md ~/.claude/skills/tg-format/SKILL.md
```

Point running translators to the same live file via environment variable:

```env
TG_FORMAT_SKILL_PATH=/path/to/SKILL.md
```

## Run Tests

```bash
python3 -IB shared/tg-format/test_tg_format.py
node --test shared/tg-format/test_tg_format.js
```
