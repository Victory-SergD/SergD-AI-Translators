"""Offline unit tests for Telegram translator helpers & crash-safe ledger."""
from __future__ import annotations

import logging
import os
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path

TG_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TG_DIR))
sys.path.insert(0, str(TG_DIR.parent / "shared" / "tg-format"))

import translation_once  # noqa: E402
import tg_format  # noqa: E402
from utils.text_splitter import ensure_telegram_limits  # noqa: E402


class TelegramUnitTests(unittest.IsolatedAsyncioTestCase):
    async def test_receipt_ledger_auto_init_and_dedup(self):
        with tempfile.TemporaryDirectory() as td:
            old_root = translation_once.ROOT
            translation_once.ROOT = Path(td) / ".translation-receipts"
            try:
                log = logging.getLogger("test-tg-once")
                msg = types.SimpleNamespace(
                    chat=types.SimpleNamespace(id=123456),
                    message_id=42,
                    business_connection_id=None,
                    date=datetime.fromtimestamp(int(time.time()), tz=timezone.utc),
                )
                tok = await translation_once.begin(msg, False, log)
                self.assertIsNotNone(tok)
                # Duplicate unconfirmed attempt must fail closed
                dup = await translation_once.begin(msg, False, log)
                self.assertIsNone(dup)
                # Confirm receipt and ensure duplicate is cleanly skipped
                ok = await translation_once.verified(tok, log, route="voice")
                self.assertTrue(ok)
                dup2 = await translation_once.begin(msg, False, log)
                self.assertIsNone(dup2)
            finally:
                translation_once.ROOT = old_root

    def test_text_splitter_respects_limit(self):
        long_text = "\n\n".join([f"Paragraph {i}: " + ("word " * 120) for i in range(10)])
        parts = ensure_telegram_limits(long_text, max_length=4096)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p) <= 4096 for p in parts))

    def test_tg_format_loads_local_public_skill(self):
        old_env = os.environ.pop("TG_FORMAT_SKILL_PATH", None)
        tg_format._CACHE.update(checked_at=0.0, path=None, sig=None, spec=None)
        try:
            spec = tg_format.get_spec(force=True)
            self.assertNotEqual(spec["sha12"], "builtin")
            self.assertTrue(spec["source"].endswith("SKILL.md"))
        finally:
            if old_env is not None:
                os.environ["TG_FORMAT_SKILL_PATH"] = old_env
            tg_format._CACHE.update(checked_at=0.0, path=None, sig=None, spec=None)


if __name__ == "__main__":
    unittest.main()
