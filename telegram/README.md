# Telegram AI Translator (`telegram/`)

Полнофункциональный бот-переводчик для **Telegram** (личные чаты, группы, **Telegram Business Mode**): переводит голосовые, видеокружочки, аудиодокументы и текстовые сообщения, умеет делать резюме длинных голосовых, озвучивать переводы (`TTS`) и оформлять ответы по единому стандарту [`shared/tg-format/`](../shared/tg-format/).

## Возможности

- **Голос и видеокружочки:** основное распознавание — OpenAI `gpt-4o-mini-transcribe` (или любой OpenAI-совместимый `STT_BASE_URL` / `STT_API_KEY`), резерв для длинных или сложных записей — AssemblyAI (`universal-3-pro` + `universal-2`).
- **Перевод и резюме:** режимы `translate`, `summarize`, `both`, языки `ru`, `en`, `id`, `th`. При временных сбоях `5xx`/`503` работает автоматический бэкофф и переход на запасную модель (`TRANSLATE_FALLBACK_MODEL`).
- **Текст + Telegram Business:** опциональный автоперевод текстовых сообщений с поддержкой кастомных эмодзи (UTF-16 `MessageEntity`), ответов с цитированием и редактирования собственных сообщений владельца (`OWNER_ID`).
- **Защита от дублей (crash-safe):** `.translation-receipts/` гарантирует однократную обработку каждого входящего сообщения (инициализируется автоматически при первом запуске).
- **Форматирование `tg-format`:** без «стены текста» — короткие абзацы, жирный главный тезис, нумерованные списки и чистый plain-text перед TTS.

## Быстрый старт

**Требования:** Python 3.11+, `ffmpeg` (для проверки аудиопотока `ffprobe`), токен `@BotFather`, ключ OpenAI (ключ AssemblyAI — опционален).

```bash
cd telegram
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Заполните TELEGRAM_BOT_TOKEN и OPENAI_API_KEY
nano .env

python translator_bot_server.py
```

## Команды

| Команда | Описание |
|---|---|
| `/start`, `/help` | Справка и статус |
| `/settings` | Текущие настройки чата |
| `/settings_langs_ru_en` | Языковая пара `RU ↔ EN` (также `ru_id`, `en_id`, `ru_th`, `en_th`, `id_th`) |
| `/settings_mode_translate` | Только перевод (также `summarize`, `both`) |
| `/tts_on` / `/tts_off` | Озвучка перевода голосовым сообщением (`gpt-4o-mini-tts`) |
| `/text_on` / `/text_off` | Включить / выключить перевод текстовых сообщений |
| `/stats`, `/balance` | Статистика и баланс (доступно только `OWNER_USERNAME` / `OWNER_ID`) |

### Запуск через `systemd`

Скопируйте `systemd/telegram-translator.service.example` в `/etc/systemd/system/telegram-translator.service`, подставьте свой путь, затем:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now telegram-translator
sudo journalctl -u telegram-translator -f
```
