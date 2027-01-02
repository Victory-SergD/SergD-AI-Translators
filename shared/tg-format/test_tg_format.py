"""Offline unit tests for shared tg_format.py. Run with python3 -IB test_tg_format.py."""
from __future__ import annotations

import os
import runpy
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import tg_format  # noqa: E402


class TgFormatTests(unittest.TestCase):
    def setUp(self):
        self._old_env = os.environ.get("TG_FORMAT_SKILL_PATH")
        tg_format._CACHE.update(checked_at=0.0, path=None, sig=None, spec=None)

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("TG_FORMAT_SKILL_PATH", None)
        else:
            os.environ["TG_FORMAT_SKILL_PATH"] = self._old_env
        tg_format._CACHE.update(checked_at=0.0, path=None, sig=None, spec=None)

    def test_skill_parse_and_hot_reload(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "SKILL.md"
            p.write_text(
                "абзац — **2–3 строки (до ~240 знаков)**, целевой объём — **до 900–1 500 знаков**, "
                "максимум — **~2 000 знаков**. вставк от **~600–700 знаков**. ставь **1–2** подходящих. "
                "Без приветствия (3008) и без извинений (2715). # Заголовки > Цитаты | a | b |",
                encoding="utf-8",
            )
            os.environ["TG_FORMAT_SKILL_PATH"] = str(p)
            logs = []
            spec1 = tg_format.get_spec(force=True, now=100.0, log=logs.append)
            self.assertEqual(spec1["paragraph_lines"], "2–3")
            self.assertEqual(spec1["paragraph_chars"], 240)
            self.assertEqual(spec1["card_threshold"], 600)
            self.assertEqual(spec1["emoji_range"], "1–2")
            self.assertEqual(len(logs), 1)

            # Within 5s throttle, stale cached spec is returned even if file changes
            p.write_text(
                "абзац — **1–2 строки (до ~180 знаков)**, целевой объём — **до 700–1 100 знаков**, "
                "максимум — **~1 500 знаков**. вставк от **~500–600 знаков**. ставь **0–1** подходящих.",
                encoding="utf-8",
            )
            st = p.stat()
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
            spec_throttled = tg_format.get_spec(now=102.0, log=logs.append)
            self.assertEqual(spec_throttled["sha12"], spec1["sha12"])
            self.assertEqual(len(logs), 1)

            # After 5s throttle, new mtime reloads automatically
            spec2 = tg_format.get_spec(now=106.0, log=logs.append)
            self.assertNotEqual(spec2["sha12"], spec1["sha12"])
            self.assertEqual(spec2["paragraph_lines"], "1–2")
            self.assertEqual(spec2["paragraph_chars"], 180)
            self.assertEqual(spec2["card_threshold"], 500)
            self.assertEqual(len(logs), 2)

            rules = tg_format.build_translation_rules(emojis=True)
            self.assertIn(spec2["sha12"], rules)
            self.assertIn("1–2 mobile lines", rules)
            self.assertIn("add 0–1 fitting emojis", rules)
            self.assertIn("~180", rules)
            self.assertIn("~500", rules)
            self.assertIn("~80 chars", rules)
            self.assertIn("Line 1 (mandatory)", rules)
            self.assertIn("3008", rules)

    def test_bohol_rental_voice_and_short_one_liner(self):
        sample = (
            "**When will I be able to pick up the car?**\n\n"
            "Not now, only **tonight** — right?\n\n"
            "1. What exact time can I get in and drive it?\n"
            "2. Where exactly should I pick it up? 🚗"
        )
        plain, ents = tg_format.render_telegram_entities(sample)
        self.assertIn("\n\n", plain)
        self.assertIn("1. What exact time", plain)
        self.assertNotIn("**", plain)
        self.assertEqual(ents[0]["type"], "bold")
        self.assertEqual(
            plain.encode("utf-16-le")[ents[0]["offset"] * 2 : (ents[0]["offset"] + ents[0]["length"]) * 2].decode("utf-16-le"),
            "When will I be able to pick up the car?",
        )

        html_out = tg_format.render_telegram_html(sample)
        self.assertIn("<b>When will I be able to pick up the car?</b>", html_out)
        self.assertIn("<b>tonight</b>", html_out)
        self.assertIn("\n\n1. What exact time", html_out)

        wa_out = tg_format.render_whatsapp(sample)
        self.assertIn("*When will I be able to pick up the car?*", wa_out)
        self.assertIn("*tonight*", wa_out)
        self.assertNotIn("**", wa_out)

        ig_out = tg_format.render_instagram(sample)
        self.assertNotIn("**", ig_out)
        self.assertIn("\n\n1. What exact time", ig_out)
        self.assertIn("🚗", ig_out)

        short = "Ничего, мы можем поменять машину **сегодня вечером**? 🚗"
        self.assertEqual(tg_format.render_whatsapp(short), "Ничего, мы можем поменять машину *сегодня вечером*? 🚗")
        self.assertEqual(tg_format.render_instagram(short), "Ничего, мы можем поменять машину сегодня вечером? 🚗")

    def test_custom_emoji_utf16_inside_bold_and_surrogates(self):
        text = "😀 **Привет ⟦TGE0⟧ мир** и ⟦TGE1⟧!"
        records = (("🥳", "111"), ("🦊", "222"))
        plain, ents = tg_format.render_telegram_entities(text, records)
        self.assertEqual(plain, "😀 Привет 🥳 мир и 🦊!")
        enc = plain.encode("utf-16-le")
        found = {
            e.get("custom_emoji_id", e["type"]): enc[e["offset"] * 2 : (e["offset"] + e["length"]) * 2].decode("utf-16-le")
            for e in ents
        }
        self.assertEqual(found["bold"], "Привет 🥳 мир")
        self.assertEqual(found["111"], "🥳")
        self.assertEqual(found["222"], "🦊")

        # Duplicate / missing / malformed marker must fail closed
        for bad in ("**Привет**", "⟦TGE0⟧ ⟦TGE0⟧ ⟦TGE1⟧", "⟦TGE0⟧ ⟦TGE2⟧"):
            with self.assertRaises(ValueError):
                tg_format.render_telegram_entities(bad, records)

    def test_headers_blockquotes_urls_dunders_and_html_escaping(self):
        raw = (
            "# Заголовок\n"
            "> Цитата <tag> & __init__\n"
            "См. https://example.com/__init__.py и my__var и [сайт](https://x.ru/a).\n"
            "```\n**не жирный** <a&b>\n```"
        )
        cleaned = tg_format.clean_formatted_text(raw)
        self.assertIn("**Заголовок**", cleaned)
        self.assertIn("```\nЦитата <tag> & __init__\n```", cleaned)
        self.assertIn("```\n**не жирный** <a&b>\n```", cleaned)

        html_out = tg_format.render_telegram_html(raw)
        self.assertIn("<b>Заголовок</b>", html_out)
        self.assertIn("<pre>Цитата &lt;tag&gt; &amp; __init__</pre>", html_out)
        self.assertIn("<pre>**не жирный** &lt;a&amp;b&gt;</pre>", html_out)
        self.assertIn("https://example.com/__init__.py", html_out)
        self.assertIn("my__var", html_out)
        self.assertIn('<a href="https://x.ru/a">сайт</a>', html_out)

        wa_out = tg_format.render_whatsapp(raw)
        self.assertIn("*Заголовок*", wa_out)
        self.assertIn("```\nЦитата <tag> & __init__\n```", wa_out)
        self.assertIn("https://example.com/__init__.py", wa_out)
        self.assertIn("my__var", wa_out)
        self.assertIn("сайт (https://x.ru/a)", wa_out)
        self.assertIn("```\n**не жирный** <a&b>\n```", wa_out)

    def test_accidental_html_normalized_and_live_skill_readable(self):
        accidental = "<b>Важно</b>\n\n<i>Деталь</i>\n- 1\n- 2"
        self.assertEqual(tg_format.render_whatsapp(accidental), "*Важно*\n\n_Деталь_\n- 1\n- 2")
        self.assertEqual(tg_format.render_telegram_html(accidental), "<b>Важно</b>\n\n<i>Деталь</i>\n- 1\n- 2")

        # Regression tests for reviewer blockers 2a/2b/2c & 3:
        self.assertEqual(tg_format.render_telegram_html("<b>a &amp; b</b>"), "<b>a &amp; b</b>")
        self.assertEqual(tg_format.render_whatsapp("<b>a &amp; b</b>"), "*a & b*")
        self.assertEqual(tg_format.render_telegram_html("<b>run `ls`</b>"), "<b>run <code>ls</code></b>")
        self.assertEqual(tg_format.render_whatsapp("<b>run `ls`</b>"), "*run `ls`*")
        self.assertEqual(tg_format.render_whatsapp("**run `ls`**"), "*run `ls`*")
        self.assertEqual(tg_format.render_telegram_html("<b>Important: </b>text"), "<b>Important:</b> text")
        self.assertEqual(tg_format.render_whatsapp("<b>Important: </b>text"), "*Important:* text")
        self.assertEqual(
            tg_format.render_telegram_html("__Bohol__, __Grab__, <i>world</i>, __init__"),
            "<i>Bohol</i>, <i>Grab</i>, <i>world</i>, __init__",
        )
        self.assertEqual(
            tg_format.render_whatsapp("__Bohol__, __Grab__, <i>world</i>, __init__"),
            "_Bohol_, _Grab_, _world_, __init__",
        )
        self.assertEqual(
            tg_format.render_instagram("__Bohol__ &amp; __init__"),
            "Bohol &amp; __init__",
        )
        # Regression tests for WhatsApp multiline formatting and leading '* ' bullets:
        self.assertEqual(tg_format.render_whatsapp("**line 1\nline 2**"), "*line 1*\n*line 2*")
        self.assertEqual(tg_format.render_whatsapp("* bullet with **bold**"), "- bullet with *bold*")

        # Live Mac SKILL.md parses cleanly if present
        live_skill = Path.home() / ".claude/skills/tg-format/SKILL.md"
        if live_skill.is_file():
            os.environ["TG_FORMAT_SKILL_PATH"] = str(live_skill)
            spec = tg_format.get_spec(force=True)
            self.assertNotEqual(spec["sha12"], "builtin")
            self.assertEqual(spec["paragraph_lines"], "2–3")
            self.assertEqual(spec["paragraph_chars"], 250)

    def test_v13_mobile_rhythm_splitter_abbreviations_and_quote_html(self):
        # Long 5-sentence 337-char paragraph splits into <=2 sentences and <=240 chars
        wall = (
            "I wouldn't have flown to Bali otherwise; some friends are nearby, and there'll be photos—dozens of them. "
            "Then on the 11th, we'll go to Jakarta to extend the documents and get the Indonesian paperwork sorted out. "
            "We also need to get a one-year visa for Russia. "
            "That seems to be everything. "
            "Oh, and after that, I don't know where I'm going."
        )
        split = tg_format.clean_formatted_text(wall)
        blocks = split.split("\n\n")
        self.assertGreaterEqual(len(blocks), 3)
        for b in blocks:
            self.assertLessEqual(len(b), 240)
        self.assertEqual(split.replace("\n\n", " "), wall)

        # Abbreviations, bold spans, and long URLs MUST NOT break mid-span
        abbr = (
            "Встретимся в г. Москва, ул. Ленина, д. 5. "
            "Адрес на карте [очень длинная ссылка](https://example.com/a/b/c/d/e/f/g/h/i/j/k/l/m/n/o/p/q/r/s/t/u/v/w/x/y/z) и "
            "**Bold one. Bold two.** Следующее предложение длинное, чтобы точно перевалить за двести сорок символов и проверить разбиение на мобильном экране. "
            "Jl. Raya 10. Next line stays intact and concise."
        )
        cleaned_abbr = tg_format.clean_formatted_text(abbr)
        self.assertIn("г. Москва, ул. Ленина, д. 5.", cleaned_abbr)
        self.assertIn("**Bold one. Bold two.**", cleaned_abbr)
        self.assertIn("Jl. Raya 10. Next line stays intact", cleaned_abbr)
        # Verify HTML rendering and plain_ref stay consistent
        plain_ref = tg_format.strip_plain(cleaned_abbr, keep_link_urls=False)
        self.assertIn("Bold one. Bold two.", plain_ref)

        # clean_source=True and render_telegram_quote_html (<pre> -> <code>)
        rules_src = tg_format.build_translation_rules(emojis=True, clean_source=True)
        self.assertIn("formatted_source", rules_src)
        self.assertIn("routes, stages, dates, steps", rules_src)
        q_html = tg_format.render_telegram_quote_html("**Итог**\n\n```\nJl. Raya <1>\n```")
        self.assertNotIn("<pre>", q_html)
        self.assertIn("<b>Итог</b>", q_html)
        self.assertIn("<code>Jl. Raya &lt;1&gt;</code>", q_html)


if __name__ == "__main__":
    unittest.main()
