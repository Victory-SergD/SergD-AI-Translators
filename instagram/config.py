"""
Конфигурация Instagram-переводчика.

Все секреты загружаются исключительно из переменных окружения (.env). Языковые константы и режимы перенесены
один-в-один из translator_bot_server.py, чтобы поведение перевода совпадало.
"""
import os
import json
import logging
import tempfile
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

# ─────────────────────────── Секреты / окружение ───────────────────────────
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
ASSEMBLYAI_API_KEY = os.getenv("ASSEMBLYAI_API_KEY", "")

# Instagram Graph API (graph.instagram.com, Instagram Login)
IG_APP_ID = os.getenv("IG_APP_ID", "")
IG_APP_SECRET = os.getenv("IG_APP_SECRET", "")          # для HMAC-проверки вебхука + обмена токенов
IG_BUSINESS_ID = os.getenv("IG_BUSINESS_ID", "")        # наш IG ID — фильтр собственных сообщений
IG_ACCESS_TOKEN = os.getenv("IG_ACCESS_TOKEN", "")      # long-lived (60 дней)
IG_VERIFY_TOKEN = os.getenv("IG_VERIFY_TOKEN", "")      # для GET-верификации вебхука
IG_API_VERSION = os.getenv("IG_API_VERSION", "v23.0")
IG_GRAPH_HOST = os.getenv("IG_GRAPH_HOST", "graph.instagram.com")

# Публичный базовый URL (для отдачи исходящего TTS-аудио, этап 2 голоса)
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://ig.example.com")

# Модели (нестандартные имена — проверить доступность под OPENAI_API_KEY!)
TRANSLATE_MODEL = os.getenv("TRANSLATE_MODEL", "gpt-4o-mini")
TTS_MODEL = os.getenv("TTS_MODEL", "gpt-4o-mini-tts")
STT_FALLBACK_MODEL = os.getenv("STT_FALLBACK_MODEL", "whisper-1")

# ─────────────────────────── Пути / хранилище ───────────────────────────
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(BASE_DIR, "ig_chat_settings.json")
MEDIA_DIR = os.path.join(BASE_DIR, "media")   # исходящее TTS-аудио под публичным URL
os.makedirs(MEDIA_DIR, exist_ok=True)

# ─────────────────────────── Режимы / языки (из Telegram-бота) ───────────────────────────
MODE_TRANSLATE = "translate"
MODE_SUMMARIZE = "summarize"
MODE_BOTH = "both"

LANG_EMOJIS = {
    "ru": "🇷🇺", "en": "🇬🇧", "id": "🇮🇩", "th": "🇹🇭",
    "russian": "🇷🇺", "english": "🇬🇧", "indonesian": "🇮🇩", "thai": "🇹🇭",
}

LANG_NORMALIZE = {
    "ru": "ru", "en": "en", "id": "id", "th": "th",
    "russian": "ru", "english": "en", "indonesian": "id", "thai": "th",
}

VOICES = {"ru": "onyx", "id": "onyx", "en": "onyx", "th": "onyx"}

TTS_INSTRUCTIONS = {
    "ru": "Speak clearly in Russian with native pronunciation.",
    "id": "Speak clearly in Indonesian (Bahasa Indonesia) with native pronunciation.",
    "en": "Speak clearly in English with native pronunciation.",
    "th": "Speak clearly in Thai (ภาษาไทย) with native pronunciation.",
}

# По умолчанию для нового диалога: перевод ru↔en, без TTS (MVP — только текст)
DEFAULT_CHAT_SETTINGS = {
    "enabled_languages": ["ru", "en"],
    "mode": MODE_TRANSLATE,
    "tts_enabled": False,
}


def normalize_lang_code(lang_code: str) -> str:
    """Нормализует код языка к стандартному (ru/en/id/th)."""
    return LANG_NORMALIZE.get(lang_code, lang_code)


# ─────────────────────────── Per-chat настройки (атомарная запись) ───────────────────────────
def load_chat_settings() -> dict:
    try:
        if os.path.exists(SETTINGS_FILE):
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        return {}
    except (FileNotFoundError, json.JSONDecodeError) as e:
        logger.error(f"Ошибка загрузки настроек: {e}", exc_info=True)
        return {}


def save_chat_settings(settings: dict) -> None:
    """Атомарная запись (tmp + os.replace) — защита от гонок при конкуренции вебхуков
    (в Telegram-боте была обычная запись, тут вебхуки могут прилетать параллельно)."""
    try:
        fd, tmp = tempfile.mkstemp(dir=BASE_DIR, prefix=".ig_settings_", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(settings, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SETTINGS_FILE)
    except Exception as e:
        logger.error(f"Ошибка сохранения настроек: {e}", exc_info=True)


def get_chat_settings(chat_id) -> dict:
    """Настройки конкретного диалога (ключ — IGSID собеседника) или дефолт."""
    settings = load_chat_settings()
    return settings.get(str(chat_id), DEFAULT_CHAT_SETTINGS.copy())


def set_chat_settings(chat_id, chat_settings: dict) -> None:
    settings = load_chat_settings()
    settings[str(chat_id)] = chat_settings
    save_chat_settings(settings)


def validate_config() -> list:
    """Возвращает список отсутствующих обязательных переменных (для старта/healthcheck)."""
    required = {
        "OPENAI_API_KEY": OPENAI_API_KEY,
        "IG_APP_SECRET": IG_APP_SECRET,
        "IG_ACCESS_TOKEN": IG_ACCESS_TOKEN,
        "IG_VERIFY_TOKEN": IG_VERIFY_TOKEN,
        "IG_BUSINESS_ID": IG_BUSINESS_ID,
    }
    return [k for k, v in required.items() if not v]
