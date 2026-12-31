"""Offline unit tests for Instagram Direct translator (WIP preview)."""
from __future__ import annotations

import hashlib
import hmac
import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path

IG_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(IG_DIR))
sys.path.insert(0, str(IG_DIR.parent / "shared" / "tg-format"))

if importlib.util.find_spec("dotenv") is None:
    _dotenv = types.ModuleType("dotenv")
    _dotenv.load_dotenv = lambda *a, **kw: False
    sys.modules["dotenv"] = _dotenv
if importlib.util.find_spec("httpx") is None:
    _httpx = types.ModuleType("httpx")
    _httpx.AsyncClient = object
    sys.modules["httpx"] = _httpx

import config  # noqa: E402
import ig_client  # noqa: E402
import tg_format  # noqa: E402


class InstagramUnitTests(unittest.TestCase):
    def test_split_text_under_ig_limit(self):
        sample = ("Hello from Instagram Direct. " * 60).strip()
        parts = ig_client.split_text(sample, limit=1000)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(0 < len(p) <= 1000 for p in parts))

    def test_render_instagram_strips_markdown(self):
        out = tg_format.render_instagram("**Main point**\n\n1. First\n2. Second")
        self.assertNotIn("**", out)
        self.assertIn("Main point\n\n1. First", out)

    def test_config_has_public_example_url(self):
        self.assertEqual(config.PUBLIC_BASE_URL, "https://ig.example.com")

    def test_webhook_signature_helper_when_fastapi_installed(self):
        if importlib.util.find_spec("fastapi") is None:
            self.skipTest("fastapi not installed in system python")
        import main as ig_main

        secret = "unit-test-secret"
        body = b'{"entry":[]}'
        good = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        self.assertTrue(ig_main._valid_signature(secret, body, good))
        self.assertFalse(ig_main._valid_signature(secret, body, "sha256=deadbeef"))


if __name__ == "__main__":
    unittest.main()
