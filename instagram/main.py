"""
Instagram-переводчик — webhook-приёмник (FastAPI + uvicorn, порт 8001).

Поток: IG DM → Meta webhook → POST /webhook → (HMAC-проверка) → 200 OK сразу →
фоновая обработка: текст/голос → translation_core → ig_client.send_text.

Эндпоинты:
  GET  /webhook   — верификация Meta (hub.challenge)
  POST /webhook   — приём событий (подпись X-Hub-Signature-256)
  GET  /media/*   — статика исходящего TTS-аудио (этап 2 голоса)
  GET  /health    — healthcheck
"""
import os
import hmac
import time
import hashlib
import logging
import tempfile
import collections

from fastapi import FastAPI, Request, Response
from fastapi.responses import PlainTextResponse, JSONResponse, FileResponse

import config
import translation_core as core
import ig_client

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("ig_translator")

app = FastAPI(title="Instagram Translator")

# ─────────────────────────── Анти-дубль / анти-петля ───────────────────────────
# Meta может ретраить вебхук → дедуп по message.mid (LRU на 2000 id)
_seen_mids = collections.OrderedDict()
_SEEN_MAX = 2000
# Дедуп по тексту в окне 30с (как _is_text_duplicate в Telegram-боте)
_recent_texts = {}   # key=(igsid, text) → ts
_TEXT_WINDOW = 30


def _is_dup_mid(mid: str) -> bool:
    if not mid:
        return False
    if mid in _seen_mids:
        return True
    _seen_mids[mid] = time.time()
    if len(_seen_mids) > _SEEN_MAX:
        _seen_mids.popitem(last=False)
    return False


def _is_dup_text(igsid: str, text: str) -> bool:
    now = time.time()
    # чистим протухшее
    for k, ts in list(_recent_texts.items()):
        if now - ts > _TEXT_WINDOW:
            _recent_texts.pop(k, None)
    key = (igsid, (text or "")[:200])
    if key in _recent_texts:
        return True
    _recent_texts[key] = now
    return False


# ─────────────────────────── Форматирование ответа ───────────────────────────
def _format_reply(translations: dict) -> str:
    """Собирает перевод в plain-text с эмодзи языка (без HTML — IG его не держит)."""
    lines = []
    for lang in ("ru", "en", "id", "th"):
        if lang in translations and translations[lang]:
            emoji = config.LANG_EMOJIS.get(lang, "")
            lines.append(f"{emoji} {translations[lang]}".strip())
    sep = "\n\n" if any("\n" in line for line in lines) else "\n"
    return sep.join(lines)


# ─────────────────────────── Обработка одного сообщения ───────────────────────────
async def _process_messaging_event(event: dict):
    """Обрабатывает один элемент entry[].messaging[]."""
    try:
        sender = (event.get("sender") or {}).get("id")
        message = event.get("message") or {}

        # Пропускаем эхо собственных исходящих (MVP: переводим входящие от собеседника)
        if message.get("is_echo"):
            return
        # Анти-петля: игнорируем сообщения от собственного аккаунта
        if sender and str(sender) == str(config.IG_BUSINESS_ID):
            return

        mid = message.get("mid")
        if _is_dup_mid(mid):
            logger.info(f"dup mid skip: {mid}")
            return

        settings = config.get_chat_settings(sender)
        if not settings.get("enabled_languages"):
            settings = config.DEFAULT_CHAT_SETTINGS.copy()
        targets = settings["enabled_languages"]

        text = (message.get("text") or "").strip()
        attachments = message.get("attachments") or []

        # ── Голосовое (этап 2): транскрибируем входящее audio-вложение ──
        if not text and attachments:
            for att in attachments:
                if att.get("type") == "audio":
                    url = (att.get("payload") or {}).get("url")
                    if not url:
                        continue
                    try:
                        audio_bytes = await ig_client.download_media(url)
                        fd, tmp = tempfile.mkstemp(suffix=".m4a", dir=config.MEDIA_DIR)
                        with os.fdopen(fd, "wb") as f:
                            f.write(audio_bytes)
                        try:
                            text, src = await core.transcribe_audio(tmp)
                        finally:
                            os.unlink(tmp)
                        break
                    except Exception as e:
                        logger.error(f"Ошибка обработки голосового: {e}", exc_info=True)
                        return
            if not text:
                logger.info("Вложение без распознаваемого аудио — пропускаем")
                return
            src = config.normalize_lang_code(core.detect_language(text))
        elif text:
            src = config.normalize_lang_code(core.detect_language(text))
        else:
            return  # ни текста, ни аудио (стикер/реакция и т.п.)

        if _is_dup_text(str(sender), text):
            logger.info("dup text skip (30s window)")
            return

        # ── Перевод ──
        translations = await core.translate_with_gpt(text, src, targets)
        if not translations:
            logger.info(f"Нет перевода (src={src} совпал с targets={targets})")
            return

        reply = _format_reply(translations)
        if reply:
            await ig_client.send_text(sender, reply)

    except Exception as e:
        logger.error(f"Ошибка обработки события: {e}", exc_info=True)


async def _process_webhook_payload(payload: dict):
    """Разбирает Instagram-вебхук: entry[].messaging[]."""
    for entry in payload.get("entry", []):
        for event in entry.get("messaging", []):
            await _process_messaging_event(event)


# ─────────────────────────── Эндпоинты ───────────────────────────
@app.get("/webhook")
async def verify_webhook(request: Request):
    """Верификация Meta: возвращаем hub.challenge если verify_token совпал."""
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")
    if mode == "subscribe" and token == config.IG_VERIFY_TOKEN:
        logger.info("✅ Webhook verified")
        return PlainTextResponse(content=challenge or "", status_code=200)
    logger.warning("❌ Webhook verify failed (token mismatch)")
    return PlainTextResponse(content="forbidden", status_code=403)


def _valid_signature(app_secret: str, raw_body: bytes, header_sig: str) -> bool:
    """Проверка X-Hub-Signature-256 (HMAC-SHA256 от raw body с app secret)."""
    if not header_sig or not header_sig.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header_sig)


@app.post("/webhook")
async def receive_webhook(request: Request):
    """Приём событий: проверяем подпись, отвечаем 200 сразу, обработка — в фоне."""
    raw = await request.body()
    sig = request.headers.get("X-Hub-Signature-256", "")

    if not config.IG_APP_SECRET:
        logger.error("❌ IG_APP_SECRET is not configured; refusing unverified webhook")
        return Response(status_code=503)
    if not _valid_signature(config.IG_APP_SECRET, raw, sig):
        logger.warning("❌ Invalid X-Hub-Signature-256")
        return Response(status_code=403)

    try:
        import json as _json
        payload = _json.loads(raw.decode("utf-8"))
    except Exception as e:
        logger.error(f"Bad webhook body: {e}")
        return Response(status_code=400)

    # Отвечаем 200 немедленно (Meta таймаутит >~5с), обработка асинхронно
    import asyncio
    asyncio.create_task(_process_webhook_payload(payload))
    return JSONResponse(content={"status": "ok"}, status_code=200)


@app.get("/media/{filename}")
async def serve_media(filename: str):
    """Статика исходящего TTS-аудио (этап 2 голоса)."""
    safe = os.path.basename(filename)
    path = os.path.join(config.MEDIA_DIR, safe)
    if os.path.exists(path):
        return FileResponse(path)
    return Response(status_code=404)


@app.get("/health")
async def health():
    missing = config.validate_config()
    return {"status": "ok" if not missing else "degraded", "missing_env": missing}


@app.on_event("startup")
async def _startup():
    missing = config.validate_config()
    if missing:
        logger.warning(f"⚠️ Не заданы переменные окружения: {missing} — webhook-верификация и отправка не заработают")
    else:
        logger.info("🚀 Instagram-переводчик запущен, конфиг полон")
