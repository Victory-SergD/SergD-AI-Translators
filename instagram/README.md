# 🚧 Instagram Direct AI Translator (`instagram/`) — В разработке

> **Статус: В разработке (Work in Progress / Public Preview).**
> Каркас FastAPI webhook, HMAC-SHA256 проверка подписи Meta, ядро перевода и интеграция `shared/tg-format/` готовы и покрыты модульными тестами. В работе: **исходящие голосовые (`MP3 → m4a` + HTTPS URL)** и **финальный проход Meta App Review**.

Официальный путь через **Instagram API with Instagram Login** (`graph.instagram.com`) — без эмуляции браузера и риска блокировки, для **Professional / Business** аккаунтов.

## Что уже готово

- ✅ `GET /webhook` (верификация Meta `hub.challenge`) и `POST /webhook` (проверка `X-Hub-Signature-256` HMAC-SHA256, немедленный `200 OK`, обработка в фоне).
- ✅ Дедупликация по `message.mid` (LRU 2000) и по тексту (`30 с`), фильтр эха и анти-петля по `IG_BUSINESS_ID`.
- ✅ Перевод входящего текста и расшифровка входящих голосовых вложений (`AssemblyAI` + `OpenAI` fallback).
- ✅ Форматирование [`shared/tg-format/`](../shared/tg-format/) (`render_instagram` сохраняет чистые абзацы и списки без сырой разметки).
- ⏳ Исходящие голосовые ответы (`ffmpeg MP3 → m4a` + раздача через `PUBLIC_BASE_URL/media/...`).
- ⏳ Боевая приёмка после прохождения **Meta App Review**.

## Локальный запуск (предпросмотр)

```bash
cd instagram
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
uvicorn main:app --host 127.0.0.1 --port 8001
```

Пробросьте домен через Cloudflare Tunnel / Nginx на `https://ig.example.com` и укажите в Meta App → Webhooks:
- **Callback URL:** `https://ig.example.com/webhook`
- **Verify Token:** значение `IG_VERIFY_TOKEN` из `.env`
- **Подписка:** объект `instagram`, поле `messages`

## Ограничения официального API Meta

- Окно ответа **24 часа** с момента последнего сообщения собеседника.
- Бот не может инициировать переписку первым.
- Для работы с внешними пользователями вне dev-режима нужен **App Review** в Meta.

## Тесты

```bash
python3 -IB -m unittest discover -s tests -v
```
