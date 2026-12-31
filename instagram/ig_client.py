"""
IG send-модуль — отправка ответов и работа с медиа через Instagram Graph API
(graph.instagram.com, Instagram Login).

Аналог Baileys/Telegram транспортного слоя, но для Instagram Direct:
  - send_text()      отправка текста (лимит IG ~1000 символов → бьём на части, БЕЗ HTML)
  - download_media() скачивание входящего голосового по временному payload.url
  - send_audio()     отправка аудио-ответа (этап 2 голоса; нужен публичный URL + m4a)
"""
import logging
import httpx

import config

logger = logging.getLogger(__name__)

IG_TEXT_LIMIT = 1000  # лимит длины текстового DM в Instagram
_API_BASE = f"https://{config.IG_GRAPH_HOST}/{config.IG_API_VERSION}"


def _messages_url() -> str:
    return f"{_API_BASE}/me/messages"


def _auth_headers() -> dict:
    return {
        "Authorization": f"Bearer {config.IG_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }


def split_text(text: str, limit: int = IG_TEXT_LIMIT) -> list:
    """Бьёт длинный текст на части ≤limit по границам строк/предложений (без HTML).
    Instagram не поддерживает разметку, поэтому просто чистое разбиение."""
    text = (text or "").strip()
    if len(text) <= limit:
        return [text] if text else []

    parts, buf = [], ""
    # сначала по абзацам, потом по предложениям, потом жёстко по словам
    for chunk in text.split("\n"):
        if len(chunk) > limit:
            words = chunk.split(" ")
            for w in words:
                if len(buf) + len(w) + 1 > limit:
                    if buf:
                        parts.append(buf.strip())
                    buf = w
                else:
                    buf = f"{buf} {w}".strip()
        else:
            if len(buf) + len(chunk) + 1 > limit:
                parts.append(buf.strip())
                buf = chunk
            else:
                buf = f"{buf}\n{chunk}".strip()
    if buf.strip():
        parts.append(buf.strip())
    return [p for p in parts if p]


async def send_text(recipient_igsid: str, text: str) -> bool:
    """Отправляет текстовый ответ в Direct. Длинный текст бьёт на части.
    Возвращает True если все части ушли успешно."""
    parts = split_text(text)
    if not parts:
        return True

    ok_all = True
    async with httpx.AsyncClient(timeout=30.0) as client:
        for i, part in enumerate(parts, 1):
            body = {"recipient": {"id": str(recipient_igsid)},
                    "message": {"text": part}}
            try:
                resp = await client.post(_messages_url(), headers=_auth_headers(), json=body)
                if resp.status_code == 200:
                    logger.info(f"→ IG send_text part {i}/{len(parts)} ok ({len(part)} симв) → {recipient_igsid}")
                else:
                    ok_all = False
                    logger.error(f"IG send_text part {i} HTTP {resp.status_code}: {resp.text[:300]}")
            except Exception as e:
                ok_all = False
                logger.error(f"IG send_text part {i} ошибка: {e}", exc_info=True)
    return ok_all


async def send_audio(recipient_igsid: str, audio_url: str) -> bool:
    """Отправляет аудио-ответ (attachment type=audio с публичным URL).
    ⚠️ Этап 2 голоса: audio_url должен быть публично доступен по HTTPS и в формате
    m4a/aac/wav (НЕ mp3). Перекодировка делается в main.py перед вызовом."""
    body = {
        "recipient": {"id": str(recipient_igsid)},
        "message": {"attachment": {"type": "audio", "payload": {"url": audio_url}}},
    }
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(_messages_url(), headers=_auth_headers(), json=body)
            if resp.status_code == 200:
                logger.info(f"→ IG send_audio ok → {recipient_igsid} ({audio_url})")
                return True
            logger.error(f"IG send_audio HTTP {resp.status_code}: {resp.text[:300]}")
            return False
    except Exception as e:
        logger.error(f"IG send_audio ошибка: {e}", exc_info=True)
        return False


async def download_media(url: str) -> bytes:
    """Качает входящее медиа (голосовое) по временному payload.url.
    URL живёт недолго — качать сразу при получении вебхука."""
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.content


async def get_sender_name(igsid: str) -> str:
    """(опционально) Имя собеседника по IGSID — для логов. Не критично для перевода."""
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"{_API_BASE}/{igsid}",
                headers=_auth_headers(),
                params={"fields": "name,username"},
            )
            if resp.status_code == 200:
                d = resp.json()
                return d.get("username") or d.get("name") or igsid
    except Exception as e:
        logger.debug(f"get_sender_name({igsid}) failed: {e}")
    return str(igsid)
