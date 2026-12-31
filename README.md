<div align="center">

<h1>🌐 SergD AI Translators</h1>

<p>
  <b>Личные ИИ-переводчики текста и голосовых для Telegram, WhatsApp и Instagram Direct</b><br/>
  с единым движком мобильного форматирования <code>tg-format</code> — без «стены текста», браузеров и облачного мусора.
</p>

<p>
  <img src="https://img.shields.io/badge/Telegram-Bot%20%2B%20Business-26A5E4?style=flat-square&logo=telegram&logoColor=white" alt="Telegram" />
  <img src="https://img.shields.io/badge/WhatsApp-Baileys%20v7%20(no%20browser)-25D366?style=flat-square&logo=whatsapp&logoColor=white" alt="WhatsApp" />
  <img src="https://img.shields.io/badge/Instagram%20Direct-WIP%20%2F%20Graph%20API-E4405F?style=flat-square&logo=instagram&logoColor=white" alt="Instagram" />
  <img src="https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python" />
  <img src="https://img.shields.io/badge/Node.js-20+-339933?style=flat-square&logo=nodedotjs&logoColor=white" alt="Node.js" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-black?style=flat-square" alt="MIT" /></a>
</p>

</div>

> **English summary:** Self-hosted AI messenger translators for **Telegram** (voice, video notes, text, Business Mode), **WhatsApp** (Baileys v7 WebSocket, zero Chromium, autonomous 3-minute QR Web UI), and **Instagram Direct** (*work in progress*, official Meta Graph API). All three share [`shared/tg-format/`](./shared/tg-format/) — a phone-first formatting specification and hot-reload engine (also usable as a Claude Code / AI skill) that turns raw transcripts and AI replies into crisp, scannable mobile messages. No secrets or personal configs included — bring your own API keys and run anywhere.

---

## 📦 Что внутри (статус)

| Модуль | Платформа | Статус | Главное |
|---|---|---|---|
| [`telegram/`](./telegram) | **Telegram** (личные, группы, Business) | ✅ **Готово** | Голос + видеокружочки + текст + резюме + TTS + защита от дублей + UTF-16 `MessageEntity` |
| [`whatsapp/`](./whatsapp) | **WhatsApp** (`Baileys v7`) | ✅ **Готово** | Без браузера (~100 МБ RAM), автономный QR на `3 мин`, веб-панель управления чатами, `@lid`-связки, `TTS` |
| [`shared/tg-format/`](./shared/tg-format) | **Единый скилл оформления** (Python + Node.js) | ✅ **Готово** | Живой `SKILL.md` (hot-reload каждые `5 с`), строгий `mdparse`, адаптеры под TG / WA / IG / TTS |
| [`instagram/`](./instagram) | **Instagram Direct** (`graph.instagram.com`) | 🚧 **В разработке** | Готов FastAPI webhook + HMAC + перевод текста и входящего аудио; в работе — голос наружу и App Review |

---

## ✨ Зачем и как это работает в жизни

1. **Общение без языкового барьера прямо в своих чатах:** входящие сообщения собеседника (текст, голосовые, кружочки) переводятся на **русский**, а ваши ответы на русском — на **язык чата** (`EN`, `ID`, `TH`, `ZH`, `DE`, `ES`, `FR`, `TR`, `JA`, `KO` и др.).
2. **Двойной контур распознавания речи (STT):** быстрый `gpt-4o-mini-transcribe` (или любой OpenAI-совместимый STT-адрес) + автоматический резерв **AssemblyAI** (`universal-3-pro` + `universal-2`) для длинных и шумных записей.
3. **Читается с телефона за 5 секунд (`tg-format`):** ИИ не лепит «простыню текста» — все три переводчика автоматически подтягивают правила из [`shared/tg-format/SKILL.md`](./shared/tg-format/SKILL.md): главная мысль **жирным** с первой строки, абзацы по 2–3 строки, нумерованные списки для нескольких вопросов, аккуратные карточки ```` ``` ```` для цитат/реквизитов и чистый текст без звёздочек перед озвучкой (`gpt-4o-mini-tts`).
4. **Безопасный и лёгкий self-hosted:** никаких внешних баз, никаких чужих серверов и никакого Chromium. Ключи живут только в вашем локальном `.env`, веб-панель WhatsApp по умолчанию слушает строго `127.0.0.1` и поддерживает опциональный пароль (`WA_UI_PASSWORD`).

---

## 🏗 Архитектура

```text
SergD-AI-Translators/
├── shared/tg-format/        ← Единый SKILL.md + mdparse.py + tg_format.py + tg_format.js
│   ├── hot-reload (5 s)     ← Правки SKILL.md подхватываются без перезапуска ботов
│   ├── Telegram             ← Нативные UTF-16 MessageEntity / HTML + plain TTS
│   ├── WhatsApp             ← *bold* / _italic_ / ~strike~ / ```card``` + plain TTS
│   └── Instagram [WIP]      ← Чистые абзацы и списки без сырых маркеров
├── telegram/                ← python-telegram-bot + OpenAI + AssemblyAI + receipt ledger
├── whatsapp/                ← @whiskeysockets/baileys v7 + 3-min QR Web UI + optional Basic Auth
└── instagram/               ← FastAPI + Meta Graph API webhook [в разработке]
```

---

## 🚀 Быстрый старт за 5 минут

### Что понадобится
- **Ключ OpenAI** (`OPENAI_API_KEY`) — для перевода, первичного STT и озвучки `TTS`. По желанию можно указать любой OpenAI-совместимый шлюз через `OPENAI_BASE_URL`.
- **Ключ AssemblyAI** (`ASSEMBLYAI_API_KEY` / `ASSEMBLYAI_KEY`) — *опционально*, как резерв для длинных или шумных голосовых.
- Для **Telegram** — токен бота от [@BotFather](https://t.me/BotFather) и установленный `ffmpeg`.
- Для **WhatsApp** — только Node.js `>= 20` и телефон для разового сканирования QR-кода.

### 1. Клонировать репозиторий

```bash
git clone https://github.com/Victory-SergD/SergD-AI-Translators.git
cd SergD-AI-Translators
```

### 2. Запустить Telegram-переводчик

```bash
cd telegram
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env    # впишите TELEGRAM_BOT_TOKEN и OPENAI_API_KEY
python translator_bot_server.py
```

Подробности, команды и `systemd`-юнит → [`telegram/README.md`](./telegram/README.md).

### 3. Запустить WhatsApp-переводчик + QR-панель

```bash
cd whatsapp
npm install
cp .env.example .env    # впишите OPENAI_API_KEY (и WA_UI_PASSWORD при желании)
npm start
```

Если запускаете на сервере, откройте веб-панель безопасно через SSH-туннель:

```bash
ssh -L 8791:127.0.0.1:8791 user@your-server
```

Затем перейдите на `http://127.0.0.1:8791`, нажмите **«Показать QR-код»** и отсканируйте из WhatsApp (*Связанные устройства*). Подробности → [`whatsapp/README.md`](./whatsapp/README.md).

### 4. Подключить `tg-format` как скилл (опционально)

```bash
mkdir -p ~/.claude/skills/tg-format
cp shared/tg-format/SKILL.md ~/.claude/skills/tg-format/SKILL.md
```

### 5. Docker Compose (альтернатива)

После заполнения `telegram/.env` и `whatsapp/.env`:

```bash
docker compose -f docker-compose.example.yml up -d
```

---

## 💬 Частые команды в чатах

- **WhatsApp:** `#translate en` (или `id`, `th`, `zh`, `de`, `es`…), `#tts on`, `#tts off`, `#status`, `#stop`.
- **Telegram:** `/settings`, `/settings_langs_ru_en`, `/settings_mode_both`, `/tts_on`, `/text_on`, `/help`.

---

## 🧪 Проверка и безопасность

```bash
python3 -IB shared/tg-format/test_tg_format.py
node --test shared/tg-format/test_tg_format.js
cd whatsapp && npm test
python3 -IB -m unittest discover -s ../telegram/tests -v
python3 -IB -m unittest discover -s ../instagram/tests -v
```

- Репозиторий опубликован с **чистой историей**: внутри нет ключей, токенов, личных конфигов, адресов серверов и сессий мессенджеров.
- `.gitignore` заранее блокирует `.env`, `.baileys_auth*/`, `*settings.json`, `contacts_cache.json`, `.translation-receipts/`, `logs/` и ключи.
- Если нашли проблему или хотите доработать модуль **Instagram Direct** — открывайте Issue или Pull Request.

---

## 👨‍💻 Об авторе

**SergD (Сергей Дышкант)** — Senior DevOps & AI/ML Engineer, Full-Stack Developer. Живу на **Бали** (`Indonesia`), создаю практичные AI-инструменты, облачную инфраструктуру и системы бизнес-автоматизации.

- Open-source инициативы: [`@Victory-SergD`](https://github.com/Victory-SergD)
- Основное портфолио (45+ репозиториев): [`@wsgp2`](https://github.com/wsgp2)
- Telegram: [`@sergei_dyshkant`](https://t.me/sergei_dyshkant)
- Канал: [`@SergD_leads`](https://t.me/SergD_leads)

---

## 📄 Лицензия

[MIT](./LICENSE) © 2026 Sergei Dyshkant (SergD)
