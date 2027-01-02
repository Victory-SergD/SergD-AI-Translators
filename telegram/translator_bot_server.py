import os
import logging
import asyncio
from contextvars import ContextVar
import shutil
import sys
from types import ModuleType

"""
Монки-патч для решения проблемы с библиотекой python-telegram-bot версии 22+
Проблема: не хватает функций de_json_optional, de_list_optional, parse_sequence_arg
в модуле telegram._utils.argumentparsing
"""

# Создаем фейковые функции, которых не хватает
def de_json_optional(data, cls=None, bot=None):
    """Monkey patch для de_json_optional
    
    Args:
        data: JSON данные
        cls: Класс для десериализации
        bot: Экземпляр бота
    """
    if data is None:
        return None
    if cls is None:
        return data
    return cls.de_json(data, bot)

def de_list_optional(data, cls, bot=None):
    """Monkey patch для de_list_optional"""
    if data is None:
        return None
    return [cls.de_json(d, bot) for d in data]

def parse_sequence_arg(arg):
    """Monkey patch для parse_sequence_arg"""
    if arg is None:
        return ()
    if isinstance(arg, (list, tuple, set)):
        return tuple(arg)
    return (arg,)

def de_json_decrypted_optional(data, cls=None, bot=None):
    """Monkey patch для de_json_decrypted_optional"""
    if data is None:
        return None
    if cls is None:
        return data
    return cls.de_json_decrypted(data, bot)

def de_list_decrypted_optional(data, cls, bot=None):
    """Monkey patch для de_list_decrypted_optional"""
    if data is None:
        return None
    return [cls.de_json_decrypted(d, bot) for d in data]
    
def none_or(value, default):
    """Monkey patch для none_or"""
    return default if value is None else value

def parse_lpo_and_dwpp(limit=None, parse_order=None, disable_web_page_preview=None, link_preview_options=None):
    """Monkey patch для parse_lpo_and_dwpp"""
 # Совместимость с устаревшим и новым API
    result = {}
    if disable_web_page_preview is not None or link_preview_options is not None:
        result['link_preview_options'] = link_preview_options or {'is_disabled': bool(disable_web_page_preview)}

    if limit is not None:
        result['limit'] = limit

    if parse_order is not None:
        result['parse_order'] = bool(parse_order)
        
    return result

# Создаем фейковый модуль с нужными функциями
module = ModuleType('telegram._utils.argumentparsing')
module.de_json_optional = de_json_optional
module.de_list_optional = de_list_optional
module.parse_sequence_arg = parse_sequence_arg
module.de_json_decrypted_optional = de_json_decrypted_optional
module.de_list_decrypted_optional = de_list_decrypted_optional
module.none_or = none_or
module.parse_lpo_and_dwpp = parse_lpo_and_dwpp

# Добавляем фейковый модуль в sys.modules
# Это сделает его доступным при импорте
sys.modules['telegram._utils.argumentparsing'] = module
print("🔧 Монки-патч для python-telegram-bot установлен")

import telegram
import openai
import os
import sys
import time
import threading
import uuid
from datetime import datetime
from pathlib import Path
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes
from telegram.constants import ChatType
from telegram.error import BadRequest, NetworkError
from openai import OpenAI
from dotenv import load_dotenv
import tempfile
import json
import re
import html
from utils.media_probe import has_audio_stream
from utils.text_splitter import ensure_telegram_limits


def _load_tg_format():
    import importlib.util
    from pathlib import Path
    candidates = []
    env_dir = (os.getenv('TG_FORMAT_DIR') or '').strip()
    if env_dir:
        candidates.append(Path(env_dir) / 'tg_format.py')
    here = Path(__file__).resolve().parent
    candidates.extend([
        here.parent / 'shared' / 'tg_format' / 'tg_format.py',
        here.parent / 'shared' / 'tg-format' / 'tg_format.py',
        here / 'tg_format.py',
    ])
    for p in candidates:
        if p.is_file():
            spec = importlib.util.spec_from_file_location('_shared_tg_format', str(p))
            mod = importlib.util.module_from_spec(spec)
            sys.modules['_shared_tg_format'] = mod
            spec.loader.exec_module(mod)
            return mod
    raise ImportError('shared tg_format.py not found')


tg_format = _load_tg_format()


def _tg_render_entities(value: str, custom_records=()):
    plain, ent_dicts = tg_format.render_telegram_entities(value, custom_records)
    entities = []
    for d in ent_dicts:
        kw = {'type': d['type'], 'offset': int(d['offset']), 'length': int(d['length'])}
        if d['type'] == 'custom_emoji':
            kw['custom_emoji_id'] = d['custom_emoji_id']
        elif d['type'] == 'text_link':
            kw['url'] = d['url']
        elif d['type'] == 'pre' and d.get('language'):
            kw['language'] = d['language']
        entities.append(telegram.MessageEntity(**kw))
    return plain, entities

# Загружаем переменные окружения
load_dotenv()

# Настройка логирования
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO,
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(os.getenv('BOT_LOG_FILE', str(Path(__file__).resolve().parent / 'bot.log')))
    ]
)
logger = logging.getLogger(__name__)
# httpx на INFO печатал в лог каждый запрос с URL вида api.telegram.org/bot<ТОКЕН>/… —
# токен бота утекал в файл лога. Ошибки (4xx/5xx) httpx всё равно поднимает исключениями.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger.info('🚀 Бот запускается...')

# Глобальные флаги
disable_message_deletion = True  # Отключаем удаление сообщений, чтобы избежать повторных отправок

# Инициализация OpenAI
# переезд на шлюз OpenAI-compatible gateway. Адрес SDK берёт из OPENAI_BASE_URL (.env), модели — из env.
# Таймаут и ретраи заданы явно: дефолт SDK — 600 с × 3 попытки, а клиент синхронный и блокирует весь бот.
openai_client = OpenAI(api_key=os.getenv('OPENAI_API_KEY') or 'missing-openai-key', timeout=60.0, max_retries=1)
TRANSLATE_MODEL = os.getenv('TRANSLATE_MODEL', 'gpt-4o-mini')
SUMMARY_MODEL = os.getenv('SUMMARY_MODEL', TRANSLATE_MODEL)
# распознавание — STT_MODEL через шлюз (gpt-4o-mini-transcribe: CER 0.07 против 0.22 у AssemblyAI,
# 0/6 выдумок на тишине, ~1.3 с). Резерв — AssemblyAI (независимый поставщик). whisper-1 убран: на тишине выдумывал
# текст 6/6, через шлюз самый дорогой. Пустое STT_MODEL= в .env — сразу AssemblyAI.
STT_MODEL = os.getenv('STT_MODEL', 'gpt-4o-mini-transcribe')
# Лимиты модели (лимиты модели): ответ молча обрезается на 2048 токенах (~8 мин русской речи, HTTP 200);
# запись длиннее 1500 с — 400 после 30–70 с ожидания. Такие записи расшифровывает AssemblyAI.
STT_TRUNCATED_TOKENS = int(os.getenv('STT_TRUNCATED_TOKENS', '2000'))
STT_PRIMARY_MAX_SECONDS = int(os.getenv('STT_PRIMARY_MAX_SECONDS', '1400'))
ASSEMBLYAI_API_KEY = os.getenv('ASSEMBLYAI_API_KEY', '').strip()  # optional AssemblyAI fallback key
if not ASSEMBLYAI_API_KEY:
    logger.warning("ASSEMBLYAI_API_KEY не задан в .env — резерв распознавания речи (AssemblyAI) отключён")
TTS_MODEL = os.getenv('TTS_MODEL', 'gpt-4o-mini-tts')
# запасная модель на случай деградации канала основной. Пустое значение в .env —
# запасной нет. Модели luna в запасные не годятся: в группе default на этом ключе отвечали 12–35 с.
TRANSLATE_FALLBACK_MODEL = os.getenv('TRANSLATE_FALLBACK_MODEL', 'gpt-4o-mini')
SUMMARY_FALLBACK_MODEL = os.getenv('SUMMARY_FALLBACK_MODEL', TRANSLATE_FALLBACK_MODEL)
_chat_client = openai_client.with_options(max_retries=0)  # повтор делает _chat_with_fallback — уже на запасной модели
# (режим минимальных размышлений для запасной модели): gemini-3.6-flash по умолчанию тратит 420–650 токенов
# на размышления и отвечает 3,7–5,1 с (до 13 с); с reasoning_effort=low/minimal — 1,6–2,3 с. Параметр уходит
# ТОЛЬКО в вызовы запасной модели, основная не меняется. Пусто (по умолчанию) — запрос прежний байт в байт.
# Допустимо: minimal, low, medium, high; иное — одно предупреждение при старте и пусто.
_REASONING_EFFORTS = ('none', 'minimal', 'low', 'medium', 'high')


def _env_reasoning_effort(name: str, role: str = 'запасной') -> str:
    raw = (os.getenv(name) or '').strip()
    if not raw:
        return ''
    if raw.lower() in _REASONING_EFFORTS:
        # одна INFO-строка при старте — подтверждение, что параметр включился (удобно проверять в логах)
        logger.info(f"{name}={raw.lower()}: {role} модели перевода и резюме шлю reasoning_effort={raw.lower()}")
        return raw.lower()
    logger.warning(f"{name}={raw[:20]!r} в .env — не из {'/'.join(_REASONING_EFFORTS)}, параметр не передаю")
    return ''


LLM_REASONING_EFFORT = _env_reasoning_effort('LLM_REASONING_EFFORT', 'основной')
LLM_FALLBACK_REASONING_EFFORT = _env_reasoning_effort('LLM_FALLBACK_REASONING_EFFORT', 'запасной')
_reasoning_rejected = set()  # модели, которым шлюз отказал в reasoning_effort (400): больше не шлём до рестарта
_reasoning_rejected_lock = threading.Lock()


# счётчики подряд идущих сбоев основных моделей. Каждый переход в резерв — WARNING, а log monitor
# на WARNING не реагирует: при стойком отказе основной (белый список моделей у ключа, отключённая модель, 403 только
# на audio) деградация была бы незаметна. На N-м сбое подряд — одна строка ERROR (её видит log monitor), дальше — не
# чаще раза в FAIL_ALERT_REPEAT_S, пока сбои идут; успех основной сбрасывает счётчик (INFO). Счётчики — в памяти
# процесса, рестарт их обнуляет. Порог 0 — без ERROR-строк. Поведение для людей не меняется: это только лог.
def _env_alert_threshold(name: str, default: int = 5) -> int:
    raw = (os.getenv(name) or '').strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        logger.warning(f"{name}={raw[:20]!r} в .env — не целое число, беру {default}")
        return default


STT_PRIMARY_FAIL_ALERT = _env_alert_threshold('STT_PRIMARY_FAIL_ALERT')      # сбоев основной STT подряд до ERROR
TRANSLATE_FALLBACK_ALERT = _env_alert_threshold('TRANSLATE_FALLBACK_ALERT')  # переходов LLM на запасную подряд до ERROR
FAIL_ALERT_REPEAT_S = 6 * 3600  # повтор ERROR, пока сбои продолжаются


def _ru_count(n: int, forms) -> str:
    """Число с существительным: forms = (1, 2–4, 5+) — «1 сбой», «2 сбоя», «5 сбоев». Формат строки лога."""
    n10, n100 = n % 10, n % 100
    if n10 == 1 and n100 != 11:
        return f"{n} {forms[0]}"
    if 2 <= n10 <= 4 and not 12 <= n100 <= 14:
        return f"{n} {forms[1]}"
    return f"{n} {forms[2]}"


def _fail_brief(e) -> str:
    """Последний сбой для ERROR-строки: HTTP-код, класс исключения, код шлюза. Текст исключения не пишется —
    шлюз может повторить в нём часть ключа; код шлюза — только если похож на код (model_not_found, …)."""
    name = type(e).__name__
    if isinstance(e, openai.APIStatusError):
        code = getattr(e, 'code', None)
        safe = isinstance(code, str) and re.fullmatch(r'[a-z][a-z0-9_.-]{0,39}', code) and not code.startswith('sk-')
        return f"HTTP {e.status_code} {name}" + (f" ({code})" if safe else "")
    if isinstance(e, openai.APITimeoutError):
        return f"нет ответа ({name})"
    if isinstance(e, openai.APIConnectionError):
        return f"нет связи со шлюзом ({name})"
    return name


class _FailStreak:
    """Сбои основной модели подряд. fail() — сбой (N-й подряд → ERROR, затем не чаще раза в FAIL_ALERT_REPEAT_S),
    ok() — основная ответила (счётчик в 0, INFO «восстановилась», если сбои были). Счётчик — только наблюдение:
    его собственный сбой не мешает переводу."""

    def __init__(self, threshold, degraded, recovered, clock=time.monotonic):
        self.threshold = threshold  # 0 и меньше — ERROR-строк нет
        self.degraded = degraded    # (n, последний сбой, note) → текст ERROR
        self.recovered = recovered  # (n) → текст INFO
        self.clock = clock
        self.n = 0
        self.alerted_at = None
        self.note = ''
 # LLM-вызовы идут в потоках (asyncio.to_thread) — счётчик меняется под замком
        self._lock = threading.Lock()

    def fail(self, e, note=''):
        try:
            with self._lock:
                self.n += 1
                self.note = note or self.note
                if self.threshold <= 0 or self.n < self.threshold:
                    return
                now = self.clock()
                if self.alerted_at is None or now - self.alerted_at >= FAIL_ALERT_REPEAT_S:
                    self.alerted_at = now
                    logger.error(self.degraded(self.n, _fail_brief(e), self.note))
        except Exception as x:
            logger.warning(f"счётчик сбоев не обновлён ({type(x).__name__})")

    def ok(self):
        with self._lock:
            try:
                if self.n:
                    logger.info(self.recovered(self.n))
            except Exception as x:
                logger.warning(f"счётчик сбоев не обновлён ({type(x).__name__})")
            self.n, self.alerted_at = 0, None


_stt_streak = _FailStreak(
    STT_PRIMARY_FAIL_ALERT,
    lambda n, last, note: (f"[stt] основная STT деградировала: {_ru_count(n, ('сбой', 'сбоя', 'сбоев'))} подряд, "
                           f"последний: {last}; модель {STT_MODEL}, голосовые расшифровывает AssemblyAI"),
    lambda n: f"[stt] основная STT восстановилась после {_ru_count(n, ('сбоя', 'сбоев', 'сбоев'))} подряд ({STT_MODEL})")
_llm_streaks = {}  # основная модель → _FailStreak (перевод и резюме с одной основной считаются вместе)
_llm_streaks_lock = threading.Lock()  # _llm_streak вызывается из потоков to_thread


def _llm_streak(model):
    with _llm_streaks_lock:
        return _llm_streak_unlocked(model)


def _llm_streak_unlocked(model):
    st = _llm_streaks.get(model)
    if st is None:
        st = _llm_streaks[model] = _FailStreak(
            TRANSLATE_FALLBACK_ALERT,
            lambda n, last, note: (f"[llm] основная модель {model} деградировала: "
                                   f"{_ru_count(n, ('переход', 'перехода', 'переходов'))} подряд на запасную {note}, "
                                   f"последний: {last}"),
            lambda n: (f"[llm] основная модель {model} восстановилась после "
                       f"{_ru_count(n, ('перехода', 'переходов', 'переходов'))} подряд на запасную"))
    return st


_llm_sleep = time.sleep
_HTTP_503_BACKOFF_S = (1.5, 3.0)


def _is_http_503(exc) -> bool:
    return isinstance(exc, openai.InternalServerError) and getattr(exc, 'status_code', None) == 503


def _fallback_with_503_backoff(fallback, kwargs):
    try:
        return _fallback_create(fallback, kwargs)
    except openai.InternalServerError as ef:
        if not _is_http_503(ef):
            raise
        logger.warning(f"  [llm] {fallback}: HTTP 503 на запасной — пауза {_HTTP_503_BACKOFF_S[0]} с и повтор")
        _llm_sleep(_HTTP_503_BACKOFF_S[0])
        return _fallback_create(fallback, kwargs)


def _chat_with_fallback(model, fallback, **kwargs):
    """Попытка основной модели; при HTTP 503 шлюза — пауза 1.5 с и повтор основной, затем пауза 3.0 с и запасная.
    При прочих 5xx/таймауте/обрыве связи — переход на запасную (с паузой 1.5 с при HTTP 503 на запасной).
    4xx (400/401/403 баланс/429) — не повод: запасная упадёт так же или скроет проблему. Строка в логе — WARNING
    без слова «error» (log monitor); если упадёт и запасная, вызывающий напишет свою ERROR-строку.
    переходы на запасную считаются подряд — на TRANSLATE_FALLBACK_ALERT-м ERROR «основная модель деградировала»."""
    try:
        try:
            response = _primary_create(model, kwargs)
        except openai.InternalServerError as e0:
            if not _is_http_503(e0):
                raise
            logger.warning(f"  [llm] {model}: HTTP 503 — пауза {_HTTP_503_BACKOFF_S[0]} с и повтор основной модели")
            _llm_sleep(_HTTP_503_BACKOFF_S[0])
            response = _primary_create(model, kwargs)
    except (openai.APIConnectionError, openai.InternalServerError) as e:  # APITimeoutError — подкласс APIConnectionError
        is_503 = _is_http_503(e)
        if not fallback or fallback == model:
            if is_503:
                logger.warning(f"  [llm] {model}: повторный HTTP 503 — пауза {_HTTP_503_BACKOFF_S[1]} с и финальная попытка")
                _llm_sleep(_HTTP_503_BACKOFF_S[1])
                response = _primary_create(model, kwargs)
            else:
                raise
        elif is_503:
            logger.warning(f"  [llm] {model}: повторный HTTP 503 — пауза {_HTTP_503_BACKOFF_S[1]} с и повтор на запасной модели {fallback}")
            _llm_sleep(_HTTP_503_BACKOFF_S[1])
            _llm_streak(model).fail(e, note=fallback)
            return _fallback_with_503_backoff(fallback, kwargs)
        else:
            if isinstance(e, openai.APITimeoutError):
                why = f"нет ответа за {kwargs.get('timeout')} с"
            elif isinstance(e, openai.InternalServerError):
                why = f"HTTP {e.status_code}"
            else:
                why = "нет связи со шлюзом"
            logger.warning(f"  [llm] {model}: {why} — повторяю на запасной модели {fallback}")
            _llm_streak(model).fail(e, note=fallback)
            return _fallback_with_503_backoff(fallback, kwargs)
    st = _llm_streaks.get(model)  # dict.get атомарен; сам счётчик — под своим замком
    if st is not None:
        st.ok()
 # ответ без текста или отказ модели — один повтор на запасной.
 # Раньше content=None падал в json.loads, и сообщение молча оставалось без перевода.
    empty = _empty_reply(response)
    if empty and fallback and fallback != model:
        logger.warning(f"  [llm] {model}: пустой ответ ({empty}) — повторяю на запасной модели {fallback}")
        response = _fallback_create(fallback, kwargs)
        again = _empty_reply(response)
        if again:
            logger.warning(f"  [llm] {fallback}: запасная тоже без текста ({again})")
    elif empty:
        logger.warning(f"  [llm] {model}: пустой ответ ({empty}), запасной модели нет")
    return response


def _model_create(model, effort, kwargs):
    """Вызов LLM-модели с опциональным reasoning_effort (kwargs вызывающего не меняются; явный reasoning_effort
    в kwargs главнее). Если шлюз отверг параметр (HTTP 400 про reasoning/thinking) — один повтор без него, WARNING,
    и до рестарта этой модели параметр больше не шлём. Иные 400 пробрасываются без повтора."""
    with _reasoning_rejected_lock:
        rejected = model in _reasoning_rejected
    if not effort or 'reasoning_effort' in kwargs or rejected:
        return _chat_client.chat.completions.create(model=model, **kwargs)
    try:
        return _chat_client.chat.completions.create(model=model, **{**kwargs, 'reasoning_effort': effort})
    except openai.BadRequestError as e:
        about = f"{getattr(e, 'param', '') or ''} {getattr(e, 'code', '') or ''} {e}".lower()
        if 'reasoning' not in about and 'thinking' not in about:
            raise
        with _reasoning_rejected_lock:
            _reasoning_rejected.add(model)
        logger.warning(f"  [llm] {model}: шлюз отверг reasoning_effort={effort} (HTTP 400) — повторяю без него, "
                       f"дальше этой модели параметр не шлём")
        return _chat_client.chat.completions.create(model=model, **kwargs)


def _primary_create(model, kwargs):
    return _model_create(model, LLM_REASONING_EFFORT, kwargs)


def _fallback_create(fallback, kwargs):
    return _model_create(fallback, LLM_FALLBACK_REASONING_EFFORT, kwargs)


def _empty_reply(response):
    """Почему в ответе нет текста: строка с причиной, иначе None. Обрыв по длине (finish_reason=length)
    с непустым текстом — не сюда: его обрабатывает вызывающий. Сама проверка никогда не бросает."""
    try:
        choices = getattr(response, 'choices', None) or []
        if not choices:
            return "нет choices"
        choice = choices[0]
        msg = getattr(choice, 'message', None)
        finish = getattr(choice, 'finish_reason', None)
        refusal = getattr(msg, 'refusal', None) if msg is not None else None
        if refusal:
            return f"отказ модели, finish_reason={finish}"
        content = getattr(msg, 'content', None) if msg is not None else None
        if not isinstance(content, str) or not content.strip():
            return f"content пуст, finish_reason={finish}"
        if finish == 'content_filter':
            return "finish_reason=content_filter"
        return None
    except Exception as x:
        logger.warning(f"  [llm] проверка ответа не удалась ({type(x).__name__})")
        return None


def _llm_json(content):
    """JSON из ответа модели: как есть, иначе первый {...} (модель могла обернуть ответ в ```json)."""
    try:
        return json.loads(content, strict=False)
    except (json.JSONDecodeError, TypeError):
        m = re.search(r'\{.*\}', content or '', re.S)
        if not m:
            raise
        return json.loads(m.group(0), strict=False)

# Константы
# Идентификаторы владельца бота
OWNER_USERNAME = os.getenv("OWNER_USERNAME", "").strip().lstrip("@")  # Optional owner username
OWNER_ID = os.getenv('OWNER_ID')  # Числовой ID владельца бота

# Пути к файлам настроек и статистики
SETTINGS_FILE = os.getenv('SETTINGS_FILE', str(Path(__file__).resolve().parent / 'chat_settings.json'))
STATS_FILE = os.getenv('STATS_FILE', str(Path(__file__).resolve().parent / 'usage_stats.json'))

# Режимы работы бота
MODE_TRANSLATE = "translate"    # Только перевод
MODE_SUMMARIZE = "summarize"    # Только саммаризация
MODE_BOTH = "both"              # И перевод, и саммаризация

LANG_EMOJIS = {
    "ru": "🇷🇺",
    "en": "🇬🇧",
    "id": "🇮🇩",
    "th": "🇹🇭",
    "russian": "🇷🇺",
    "english": "🇬🇧",
    "indonesian": "🇮🇩",
    "thai": "🇹🇭",
}

LANG_NORMALIZE = {
    "ru": "ru",
    "en": "en",
    "id": "id",
    "th": "th",
    "russian": "ru",
    "english": "en",
    "indonesian": "id",
    "thai": "th",
}

def normalize_lang_code(lang_code):
    """Нормализует код языка к стандартному формату (ru, en, id)"""
    if lang_code in LANG_NORMALIZE:
        return LANG_NORMALIZE[lang_code]
    return lang_code

VOICES = {
    'ru': 'onyx',
    'id': 'onyx',
    'en': 'onyx',
    'th': 'onyx'
}

# Инструкции для gpt-4o-mini-tts по языкам
TTS_INSTRUCTIONS = {
    'ru': 'Speak clearly in Russian with native pronunciation.',
    'id': 'Speak clearly in Indonesian (Bahasa Indonesia) with native pronunciation.',
    'en': 'Speak clearly in English with native pronunciation.',
    'th': 'Speak clearly in Thai (ภาษาไทย) with native pronunciation.',
}

# Структура настроек по умолчанию для нового чата
DEFAULT_CHAT_SETTINGS = {
    "enabled_languages": ["ru", "en"],  # Языки, для которых активен перевод
    "mode": MODE_TRANSLATE,             # Режим работы бота (по умолчанию - только перевод)
    "tts_enabled": False,               # Генерация аудио отключена по умолчанию
    "text_translate": False             # Перевод текстовых сообщений отключён по умолчанию
}

# Загрузка настроек чатов
def load_chat_settings():
    """Загружает настройки чатов из JSON-файла"""
    try:
        if os.path.exists(SETTINGS_FILE):
            with open(SETTINGS_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        return {}
    except (FileNotFoundError, json.JSONDecodeError) as e:
        logger.error(f"Ошибка загрузки настроек: {str(e)}", exc_info=True)
        return {}

# Сохранение настроек чатов
def save_chat_settings(settings):
    """Сохраняет настройки чатов в JSON-файл"""
    try:
        with open(SETTINGS_FILE, 'w', encoding='utf-8') as f:
            json.dump(settings, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"Ошибка сохранения настроек: {str(e)}", exc_info=True)

# Загрузка статистики использования
def load_usage_stats():
    """Загружает статистику использования из JSON-файла"""
    try:
        if os.path.exists(STATS_FILE):
            with open(STATS_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        return {"users": {}, "chats": {}, "daily_usage": {}}
    except (FileNotFoundError, json.JSONDecodeError) as e:
        logger.error(f"Ошибка загрузки статистики: {str(e)}", exc_info=True)
        return {"users": {}, "chats": {}, "daily_usage": {}}

# Сохранение статистики использования
def save_usage_stats(stats):
    """Сохраняет статистику использования в JSON-файл"""
    try:
        with open(STATS_FILE, 'w', encoding='utf-8') as f:
            json.dump(stats, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"Ошибка сохранения статистики: {str(e)}", exc_info=True)

# Максимальная длина сообщения в Telegram
SPLIT_MAX_MESSAGE_LENGTH = 3000  # Используем значение меньше 4096 для безопасности
SPLIT_MAX_PART_LENGTH = SPLIT_MAX_MESSAGE_LENGTH - 20  # Учитываем место для маркера части и запас


def _biz_kwargs(business_connection_id):
    """параметры отправки в чат бизнес-аккаунта. Без business_connection_id бот писал в СВОЙ
    чат с человеком: «Message to be replied not found» / «bot can't initiate conversation» — разбитые ответы
    в бизнес-чаты не доходили. allow_sending_without_reply — исходное сообщение могли удалить."""
    return {"business_connection_id": business_connection_id or None, "allow_sending_without_reply": True}


def _split_message_parts(message_text, parse_mode=None) -> list:
    """Тексты частей для отправки (с маркером «(Часть i/n)», если частей больше одной) с учетом HTML-форматирования.
    вынесено из send_split_message без изменения логики — части нужны _send_result
    (первая часть правкой «Обрабатываю…»)."""
    MAX_PART_LENGTH = SPLIT_MAX_PART_LENGTH

 # Если сообщение меньше максимальной длины, отправляем как есть
    if len(message_text) <= MAX_PART_LENGTH:
        return [message_text]

 # Проверяем, нужно ли обрабатывать HTML-форматирование
    is_html = parse_mode == 'HTML'
    
 # Если сообщение слишком длинное, разделяем его на части
    parts = []
    
 # Для HTML-форматированного текста используем специальную логику разделения
    if is_html:
        logger.info("Обнаружено HTML-форматирование, используем корректное разделение")
        
 # Функция для проверки незакрытых HTML-тегов
        def ensure_html_tags_closed(text):
            # Список распространенных HTML-тегов в Telegram (стек в порядке документа)
            tag_rx = re.compile(r"<(/?)(blockquote|b|i|s|tg-spoiler|code|pre|a)(?=[>\s])([^>]*)>", re.I)
            stack = []
            for m in tag_rx.finditer(text):
                is_close = bool(m.group(1))
                tag = m.group(2).lower()
                attrs = m.group(3) or ''
                if is_close:
                    for idx in range(len(stack) - 1, -1, -1):
                        if stack[idx][0] == tag:
                            del stack[idx]
                            break
                else:
                    reopen = ('blockquote expandable' if tag == 'blockquote' and 'expandable' in attrs.lower() else tag)
                    stack.append((tag, reopen))
            closing_tags = ''.join(f"</{tag}>" for tag, _ in reversed(stack))
            reopen_tags = [reopen for _, reopen in stack]
            return text + closing_tags, closing_tags, reopen_tags
        
 # Разделяем текст на части с учетом HTML-тегов
        current_position = 0
        while current_position < len(message_text):
 # Берем часть текста максимальной длины
            part = message_text[current_position:current_position + MAX_PART_LENGTH]
            
 # Проверяем, что не разрываем HTML-тег
            last_open_bracket = part.rfind('<')
            last_close_bracket = part.rfind('>')
            
 # Если открывающая скобка находится после закрывающей, то тег разорван
            if last_open_bracket > last_close_bracket and last_open_bracket > 0:
 # Обрезаем текст до последнего открытого тега (но не до пустой части —
 # иначе current_position не сдвинется и цикл зависнет навсегда)
                part = part[:last_open_bracket]
            
 # Проверяем и закрываем незакрытые теги в текущей части
            part_with_closed_tags, closing_tags, still_open = ensure_html_tags_closed(part)
            parts.append(part_with_closed_tags)
            
 # Если были добавлены закрывающие теги, нужно добавить открывающие в следующую часть
 # (в прямом порядке вложенности: закрыли </i></b> → открываем <b><i>)
            opening_tags = ''
            for tag in still_open:
                opening_tags += f"<{tag}>"
            
 # Добавляем открывающие теги в начало следующей части
            if current_position + MAX_PART_LENGTH < len(message_text) and opening_tags:
 # Получаем следующую часть и добавляем к ней открывающие теги
                current_position += len(part)
                message_text = message_text[:current_position] + opening_tags + message_text[current_position:]
            else:
 # Переходим к следующей позиции (с учетом длины текущей части без закрывающих тегов)
                current_position += len(part)
    else:
 # Для обычного текста используем простое разделение
        for i in range(0, len(message_text), MAX_PART_LENGTH):
            parts.append(message_text[i:i + MAX_PART_LENGTH])
    
    logger.info(f"Сообщение разделено на {len(parts)} частей с учетом форматирования {parse_mode}")

    texts = []
    for i, part in enumerate(parts):
        part_text = part.strip()
 # Добавляем маркер части только если частей больше одной
        if len(parts) > 1:
            part_text += f"\n\n(Часть {i+1}/{len(parts)})"
        texts.append(part_text)
    return texts


_PARSE_ERR_MARKERS = ("can't parse entities", "can't find end of the entity")


def _strip_markup(text: str, parse_mode) -> str:
    """Текст части для повторной отправки без разметки: у HTML снимаем теги и раскрываем сущности (&lt; → <),
    Markdown оставляем как есть (символы разметки просто станут видны)."""
    if parse_mode and str(parse_mode).upper() == 'HTML':
        # снимаем ТОЛЬКО теги, которые понимает Telegram (сырой «<» в переводе — частая причина ошибки разметки,
        # его нельзя съедать вместе с текстом до следующего «>»); раскрываем только сущности Telegram, &amp; — последним
        t = _TG_HTML_TAG.sub('', text)
        t = re.sub(r'&#(\d+);', lambda m: chr(int(m.group(1))), t)
        t = re.sub(r'&#x([0-9a-fA-F]+);', lambda m: chr(int(m.group(1), 16)), t)
        return t.replace('&lt;', '<').replace('&gt;', '>').replace('&quot;', '"').replace('&apos;', "'").replace('&amp;', '&')
    return text


_TG_HTML_TAG = re.compile(r'</?(?:b|strong|i|em|u|ins|s|strike|del|span|tg-spoiler|tg-emoji|a|code|pre|blockquote)'
                          r'(?:\s[^<>]*)?>', re.I)


# Счётчики и номера ответов только на время одной обработки. В журнал идут только счётчики.
_voice_delivery = ContextVar('voice_delivery', default=None)


async def _send_parts(context, chat_id, texts, reply_to_message_id=None, parse_mode=None,
                      business_connection_id=None, numbering=None) -> list:
    """Отправляет готовые части по очереди: первую — ответом на reply_to_message_id, остальные — просто в чат.
    Возвращает отправленные сообщения. numbering=(сдвиг, всего) — только для строк лога, когда первая часть ушла
    правкой «Обрабатываю…».
    каждая часть — 2 попытки на TimedOut/NetworkError (_tg_retry, BadRequest не повторяем).
    Ошибка разметки («can't parse entities») → та же часть ЦЕЛИКОМ без разметки (раньше уходила обрезанная половина
    с ложной подписью «часть пропущена»). Обрезка с подписью — только на «message is too long»; тогда WARNING
    «доставлено с потерями». Прочие сбои — ERROR."""
 # Для результата голосового сообщения неизвестная запись требует сверки.
    voice = _voice_delivery.get()
    MAX_PART_LENGTH = SPLIT_MAX_PART_LENGTH
    biz = _biz_kwargs(business_connection_id)
    offset, total = numbering or (0, len(texts))
    sent_messages = []
    truncated = 0

    async def _send(text, mode, reply_to, what):
        extra = {'reply_to_message_id': reply_to} if reply_to is not None else {}
        if voice is not None and not voice['private']:
            reply_to = voice['origin']
            extra['reply_to_message_id'] = reply_to
            biz['allow_sending_without_reply'] = False
        if voice is not None and voice.get('topic') is not None:
            extra['message_thread_id'] = voice['topic']
        try:
            sent = await _tg_retry(lambda: context.bot.send_message(chat_id=chat_id, text=text, parse_mode=mode,
                                                                  **extra, **biz),
                                   what, attempts=1 if voice is not None else 2)
        except BadRequest:
            raise
        except Exception as send_exc:
            if not _is_forbidden_exc(send_exc) and voice is not None:
                voice['uncertain'] = True
            raise
        if voice is not None:
            _voice_ack(sent, chat_id, business_connection_id, text, mode, reply_to=reply_to)
        return sent

    for i, part_text in enumerate(texts):
        if voice is not None and voice['uncertain']:
            break
        n = f"{offset+i+1}/{total}"
 # Первую часть отправляем ответом на исходное сообщение, остальные — просто в тот же чат
        reply_to = reply_to_message_id if i == 0 else None
        try:
            sent_messages.append(await _send(part_text, parse_mode, reply_to, f"send_message часть {n}"))
            continue
        except Exception as e:
            err = e
        if voice is not None and offset == 0 and i == 0 and voice.get('acked', 0) == 0 and _is_peer_revoked(err):
            voice['peer_revoked'] = True
            voice['peer_revoked_why'] = _tg_why(err)
            break
        if voice is not None and not _voice_denial(err):
            voice['uncertain'] = True
            break
        why = str(err).lower()

        if parse_mode and isinstance(err, BadRequest) and any(m in why for m in _PARSE_ERR_MARKERS):
            logger.warning(f"[deliver] часть {n}: Telegram не разобрал разметку — "
                           f"отправляю её целиком без разметки")
            try:
                sent_messages.append(await _send(_strip_markup(part_text, parse_mode), None, reply_to,
                                                 f"send_message часть {n} без разметки"))
            except Exception:
                if voice is not None:
                    voice["uncertain"] = True
                    voice['part_error'] = True
                logger.error(f"Не удалось отправить часть {n} даже без разметки")
            continue

        logger.error(f"Ошибка при отправке части {n}")
        if voice is not None:
            voice['part_error'] = True
        if isinstance(err, BadRequest) and 'message is too long' in why:
 # Часть слишком длинная — укорачиваем с подписью (без разметки: обрезка могла разорвать теги)
            shortened_text = part_text[:MAX_PART_LENGTH//2] + "...\n[\u0421ообщение слишком длинное, часть пропущена]\n..."
            try:
                sent_messages.append(await _send(shortened_text, None, None, f"send_message часть {n} укороченная"))
                truncated += 1
            except Exception:
                if voice is not None:
                    voice["uncertain"] = True
                (logger.warning if voice is not None else logger.error)(
                    f"Не удалось отправить укороченную часть {n}")

    if truncated:
        counts = _voice_delivery.get()
        if counts is not None:
            counts['truncated'] = truncated
        logger.warning(f"[deliver] доставлено с потерями: {truncated} из {total} частей обрезаны")
    return sent_messages


# Функция для разделения длинных сообщений
async def send_split_message(context, chat_id, message_text, reply_to_message_id=None, parse_mode=None,
                             business_connection_id=None):
    """Отправляет сообщение, разделяя его на части, если оно слишком длинное с учетом HTML-форматирования.
    business_connection_id — для чатов бизнес-аккаунта (, ). Возвращает первое отправленное сообщение."""
 # Если сообщение меньше максимальной длины, отправляем как есть (сбой — исключение, как раньше)
    if len(message_text) <= SPLIT_MAX_PART_LENGTH:
        return await context.bot.send_message(
            chat_id=chat_id,
            text=message_text,
            reply_to_message_id=reply_to_message_id,
            parse_mode=parse_mode,
            **_biz_kwargs(business_connection_id)
        )

    sent = await _send_parts(context, chat_id, _split_message_parts(message_text, parse_mode),
                             reply_to_message_id=reply_to_message_id, parse_mode=parse_mode,
                             business_connection_id=business_connection_id)
    return sent[0] if sent else None

# Обновление статистики при использовании бота
def update_usage_stats(user_id, user_name, chat_id, chat_title):
    """Обновляет статистику использования бота"""
    try:
        stats = load_usage_stats()
        today = datetime.now().strftime("%Y-%m-%d")
        
 # Обновляем статистику пользователя
        if str(user_id) not in stats["users"]:
            stats["users"][str(user_id)] = {
                "name": user_name,
                "usage_count": 0,
                "last_used": ""
            }
        
        stats["users"][str(user_id)]["usage_count"] += 1
        stats["users"][str(user_id)]["last_used"] = datetime.now().isoformat()
        
 # Обновляем статистику чата
        if str(chat_id) not in stats["chats"]:
            stats["chats"][str(chat_id)] = {
                "name": chat_title if chat_title else "Личный чат",
                "usage_count": 0
            }
        
        stats["chats"][str(chat_id)]["usage_count"] += 1
        
 # Обновляем дневную статистику
        if today not in stats.get("daily_usage", {}):
            stats["daily_usage"] = stats.get("daily_usage", {})
            stats["daily_usage"][today] = 0
        
        stats["daily_usage"][today] += 1
        
        save_usage_stats(stats)
    except Exception as e:
        logger.error(f"Ошибка обновления статистики: {str(e)}", exc_info=True)

# Получение настроек для конкретного чата
def get_chat_settings(chat_id):
    """Возвращает настройки для конкретного чата, или настройки по умолчанию"""
    settings = load_chat_settings()
    return settings.get(str(chat_id), DEFAULT_CHAT_SETTINGS.copy())

def clean_text(text: str) -> str:
    """Очищает текст от лишних пробелов и знаков препинания"""
    text = re.sub(r'\s+', ' ', text)
    text = re.sub(r'\s+([.,!?])', r'\1', text)
    text = re.sub(r'[«»"""]', '"', text)
    return text.strip()

def normalize_text_spacing(text: str) -> str:
    """Нормализует пробелы и переносы строк в тексте для улучшения читаемости в Telegram.
    - Убирает множественные пустые строки (больше двух переносов подряд)
    - Нормализует форматирование сообщений
    """
    if not text:
        return ""
        
 # Заменяем последовательности из трех и более переносов строк на двойной перенос
    text = re.sub(r'\n\s*\n\s*\n+', '\n\n', text)
    
 # Удаляем пробелы в начале и конце строк
    lines = text.split('\n')
    cleaned_lines = [line.strip() for line in lines]
    text = '\n'.join(cleaned_lines)
    
 # Убираем пробелы перед знаками пунктуации
    text = re.sub(r'\s+([,.!?:;])', r'\1', text)
    
    return text.strip()

# OpenAI-compatible gateway убрал все аудиомодели (503 model_not_found с 18.11) → основная STT ходит на свой адрес
# своим ключом: STT_BASE_URL + STT_API_KEY (OpenRouter, отдельный STT-ключ). Перевод и резюме остаются на шлюзе.
# Опционально: mistralai/voxtral-mini-transcribe-3-0 — 4.25/5 на живых голосовых против 3.42 у AssemblyAI,
# синтетика с кодами/суммами без ошибок, 0 выдумок на тишине и шуме, ~0.9 с. Модели OpenAI через OpenRouter — 403 (ToS).
# Без обеих переменных — как раньше, общий клиент шлюза.
STT_BASE_URL = os.getenv('STT_BASE_URL', '').strip()
STT_API_KEY = os.getenv('STT_API_KEY', '').strip()
if STT_BASE_URL and STT_API_KEY:
    _stt_client = OpenAI(api_key=STT_API_KEY, base_url=STT_BASE_URL, timeout=60.0, max_retries=0)  # повтор — в AssemblyAI
    logger.info(f"STT: основная {STT_MODEL or 'выключена'} через {STT_BASE_URL} (свой ключ), резерв AssemblyAI")
else:
    if STT_BASE_URL or STT_API_KEY:
        logger.warning("STT_BASE_URL и STT_API_KEY задаются парой — задана одна, основная STT идёт через общий шлюз")
    _stt_client = openai_client.with_options(max_retries=0)  # повтор не на той же модели, а в AssemblyAI


def _has_speech(text: str) -> bool:
    """Контракт «есть что переводить»: минимум 2 буквы любого алфавита (то же правило, что у текстовых сообщений).
    Отсекает артефакты вроде «E.» — gpt-4o-mini-transcribe изредка выдаёт их на цифровой тишине (1 раз из 19 проб)."""
    return len(re.findall(r'[^\W\d_]', text or '', re.UNICODE)) >= 2


def _stt_upload_name(path: str) -> str:
    """Имя файла для /audio/transcriptions: шлюз и OpenAI определяют формат по расширению.
    .oga/.opus — это ogg-контейнер, но под своим расширением получают 400; отправляем как .ogg."""
    base, ext = os.path.splitext(os.path.basename(path))
    ext = ext.lower()
    if ext in ('.oga', '.opus'):
        ext = '.ogg'
    return (base or 'audio') + ext


def _stt_timeout(duration_s: int) -> float:
    """Таймаут основной модели: ~1.3 с на обычное голосовое, 18–25 с на 14 минут (×2–3 запаса). Длина неизвестна — 90 с."""
    if not duration_s or duration_s <= 0:
        return 90.0
    return min(120.0, 30.0 + 0.06 * duration_s)


def _stt_why(e) -> str:
    """Причина сбоя для WARNING-строки — без слов, на которые реагирует log monitor (ERROR, Unauthorized, *Error)."""
    if isinstance(e, openai.APITimeoutError):
        return "нет ответа за отведённое время"
    if isinstance(e, openai.APIStatusError):
        code = getattr(e, 'code', None)
        ok_code = isinstance(code, str) and not re.search(r'error|unauthor', code, re.I)
        return f"HTTP {e.status_code}" + (f" ({code})" if ok_code else "")
    if isinstance(e, openai.APIConnectionError):
        return "нет связи со шлюзом"
    return "сбой " + type(e).__name__.replace("Error", "")


# синонимы кодов, которые модель отдаёт вместо ISO 639-1 (in — старый код индонезийского, ISO 639-2/3)
_LANG_CODE_ALIASES = {'in': 'id', 'ind': 'id', 'rus': 'ru', 'eng': 'en', 'tha': 'th'}


def _norm_lang(code) -> str:
    """ISO-код языка из ответа LLM: 'RU', 'ru-RU', 'Russian', 'rus', 'in' → 'ru'/'id'; мусор → ''.
    Контракт формата, не понимание смысла."""
    c = normalize_lang_code(str(code or '').strip().lower())
    c = normalize_lang_code(re.split(r'[-_\s(]', c)[0]) if c else ''
    c = _LANG_CODE_ALIASES.get(c, c)
    return c if re.fullmatch(r'[a-z]{2,3}', c or '') else ''


def _transcribe_primary(audio_file_path: str, duration_s: int):
    """STT_MODEL через шлюз. ogg/opus, mp3, m4a, mp4 (кружки, видео), wav принимает как есть — ffmpeg не нужен.
    Язык не возвращает (verbose_json у модели — 400). Возвращает (текст, output_tokens или None)."""
    with open(audio_file_path, "rb") as f:
        r = _stt_client.audio.transcriptions.create(
            model=STT_MODEL,
            file=(_stt_upload_name(audio_file_path), f),
            response_format="json",
            timeout=_stt_timeout(duration_s),
        )
    usage = getattr(r, 'usage', None)  # openai 1.84 отдаёт usage словарём, новые версии — объектом
    out = usage.get('output_tokens') if isinstance(usage, dict) else getattr(usage, 'output_tokens', None)
    return (r.text or '').strip(), out


def _transcribe_assemblyai(audio_file_path: str) -> str:
    """Резерв: AssemblyAI (модели и определение языка — как раньше). «Речи нет» → "". Сбой → исключение.
    Язык от AssemblyAI только пишется в лог: в тесте он ошибался (литовский вместо русского в шуме)."""
    import assemblyai as aai
    if not ASSEMBLYAI_API_KEY:
        raise RuntimeError("ASSEMBLYAI_API_KEY не задан в .env")
    aai.settings.api_key = ASSEMBLYAI_API_KEY
    config = aai.TranscriptionConfig(
        speech_models=["universal-3-pro", "universal-2"],
        language_detection=True
    )
    transcript = aai.Transcriber(config=config).transcribe(audio_file_path)
 # «Речи нет» — это ответ, а не сбой (раньше резерв whisper-1 выдумывал на тишине «THANKS FOR WATCHING!»)
    no_speech = (transcript.status != "error" and not (transcript.text or "").strip()) or (
        transcript.status == "error" and "no spoken audio" in str(transcript.error or "").lower())
    if no_speech:
        logger.info(f"AssemblyAI: речи в записи нет ({transcript.error or 'пустой текст'})")
        return ""
    if transcript.status == "error" or not transcript.text:
        raise RuntimeError(f"AssemblyAI: {transcript.error}")
    lang = (getattr(transcript, 'json_response', None) or {}).get("language_code", "")
    logger.info(f"AssemblyAI: {len(transcript.text)} символов (язык по AssemblyAI: {lang or '—'}, для перевода не используется)")
    return transcript.text


async def transcribe_audio(audio_file_path: str, duration_s: int = 0) -> tuple[str, str]:
    """Аудио → текст. Основная модель — STT_MODEL (gpt-4o-mini-transcribe через шлюз), резерв — AssemblyAI.

    Возвращает (текст, "auto"): язык записи определяет LLM перевода (auto-режим translate_with_gpt). ("", "") —
    речи нет. В AssemblyAI уходит: любой сбой основной (таймаут, обрыв, 5xx, 4xx — в т.ч. 403 нехватки баланса шлюза
    и 400 неподдерживаемого формата), ответ, обрезанный по лимиту токенов, и запись длиннее лимита модели.
    duration_s — длина записи из метаданных Telegram (0 — неизвестна)."""
    partial = ""        # обрезанная расшифровка основной — отдаём, только если AssemblyAI не справился
    primary_err = None
    if STT_MODEL and not (duration_s and duration_s > STT_PRIMARY_MAX_SECONDS):
        try:
            logger.info(f"Транскрибация через {STT_MODEL}: {audio_file_path}")
 # синхронный SDK — в потоке, иначе цикл событий стоит секунды и соседние вызовы
 # Bot API ловят Timed out
            text, out_tokens = await asyncio.to_thread(_transcribe_primary, audio_file_path, duration_s)
            _stt_streak.ok()  # основная ответила (текст, «речи нет» или обрезка) — сбои подряд обнулены
            if out_tokens is not None and out_tokens >= STT_TRUNCATED_TOKENS:
                partial = text if _has_speech(text) else ""
                logger.warning(f"  [stt] {STT_MODEL}: расшифровка обрезана по лимиту модели ({out_tokens} токенов) — "
                               f"расшифровываю запись целиком через AssemblyAI")
            elif not _has_speech(text):
                logger.info(f"  [stt] {STT_MODEL}: речи в записи нет")
                return "", ""
            else:
                logger.info(f"  [stt] {STT_MODEL}: {len(text)} символов, токенов ответа {out_tokens}")
                return text, "auto"
        except Exception as e:
            primary_err = e
            if isinstance(e, openai.APIError):  # ответ шлюза или сеть: таймаут, обрыв, 4xx, 5xx
                logger.warning(f"  [stt] {STT_MODEL}: {_stt_why(e)} — расшифровываю через AssemblyAI")
            else:
 # Сбой самого вызова в нашем коде или SDK (например, после обновления openai). Основная тогда не
 # сработает ни для одной записи, и без ERROR все голосовые молча уходили бы в AssemblyAI.
                logger.error(f"[stt] {STT_MODEL}: сбой вызова ({type(e).__name__}: {str(e)[:200]}) — "
                             f"расшифровываю через AssemblyAI", exc_info=True)
            _stt_streak.fail(e)  # N-й сбой подряд → ERROR «основная STT деградировала» (увидит log monitor)
    elif STT_MODEL:
        logger.info(f"  [stt] запись {duration_s} с длиннее лимита {STT_MODEL} ({STT_PRIMARY_MAX_SECONDS} с) — сразу AssemblyAI")

    try:
        text = await asyncio.to_thread(_transcribe_assemblyai, audio_file_path)  # SDK синхронный, ждёт минуты
        if _has_speech(text):
            return text, "auto"
        return (partial, "auto") if partial else ("", "")
    except Exception as aai_error:
        if partial:
            logger.error(f"Резерв AssemblyAI не сработал ({type(aai_error).__name__}: {str(aai_error)[:300]}) — "
                         f"отдаю неполную расшифровку {STT_MODEL}")
            return partial, "auto"
        if isinstance(primary_err, (openai.RateLimitError, openai.PermissionDeniedError)):
 # 403 — так шлюз OpenAI-compatible gateway сообщает о нехватке баланса (quota exhausted); 429 — лимит запросов
            error_message = str(primary_err)
            logger.error(f"Исчерпан лимит API ({STT_MODEL}: HTTP {primary_err.status_code}), резерв AssemblyAI тоже "
                         f"не сработал ({type(aai_error).__name__}): {error_message[:300]}")
            if isinstance(primary_err, openai.PermissionDeniedError):
                return "QUOTA_EXCEEDED: " + error_message, ""
            return "RATE_LIMIT: " + error_message, ""
        logger.error(f"Ошибка транскрибации (оба метода): {STT_MODEL or 'основная выключена'}: "
                     f"{_stt_why(primary_err) if primary_err else 'не вызывалась'}; AssemblyAI: {aai_error}", exc_info=True)
        raise

def _valid_formatted_source(original: str, candidate: str, detected: str) -> bool:
    """Validate LLM-cleaned original transcript stays in the original language and preserves length."""
    if not isinstance(candidate, str) or not candidate.strip():
        return False
    plain_fmt = tg_format.strip_plain(candidate, keep_link_urls=False)
    if not plain_fmt or not _has_speech(plain_fmt):
        return False
    src_has_cyr = bool(re.search(r'[А-Яа-яЁё]', original or ''))
    fmt_has_cyr = bool(re.search(r'[А-Яа-яЁё]', plain_fmt))
    if detected == 'ru' and src_has_cyr and not fmt_has_cyr:
        return False
    if detected == 'th' and re.search(r'[\u0e00-\u0e7f]', original or '') and not re.search(r'[\u0e00-\u0e7f]', plain_fmt):
        return False
    if detected in ('en', 'id') and not src_has_cyr and fmt_has_cyr:
        return False
    orig_len = len((original or '').strip())
    min_len = max(2, orig_len // 5)
    max_len = orig_len * 2 + 120
    return min_len <= len(plain_fmt) <= max_len


async def translate_with_gpt(text: str, source_lang: str, target_languages: list = None,
                             return_detected: bool = False, emojis: bool = True, _retried: bool = False,
                             _text_report=None, _source_out: dict = None):
    """Переводит текст используя ChatGPT с учетом целевых языков.

    
      return_detected=True → (переводы, язык источника): в auto-режиме — язык, который определила модель
        (нормализованный ISO-код, "" если не определён), иначе — source_lang. По умолчанию — только dict переводов.
      emojis=False → auto-промпт без просьбы добавить эмодзи. Голосовые раньше шли через known-промпт без эмодзи;
        теперь они идут через auto (язык определяет модель), и вид их переводов не меняется.
    _retried — служебный флаг повтора в auto-режиме (защита от рекурсии), снаружи не передавать.
      Порядок ключей результата — как в target_languages.

    Поддерживает два режима:
      - Known source: source_lang ∈ {ru, en, id, th, ...} — обычный перевод на target_languages кроме source
      - Auto-detect: source_lang ∈ {None, '', 'auto', 'unknown'} — GPT сам определит source
        и НЕ будет переводить на язык, совпадающий с source (вернёт "" для такого target).
    """
    translations = {}
    auto_mode = source_lang in (None, '', 'auto', 'unknown')

 # Если целевые языки не указаны — заполняем по дефолту
    if target_languages is None:
        if source_lang == 'ru':
            target_languages = ['en', 'id']
        elif source_lang == 'id':
            target_languages = ['en', 'ru']
        elif source_lang == 'en':
            target_languages = ['ru', 'id']
        elif source_lang == 'th':
            target_languages = ['en', 'ru']
        else:
            target_languages = ['ru', 'en']  # safe fallback for auto

    try:
 # Формируем target_languages_dict (исключаем source в known-mode; auto оставляет всё)
        target_languages_dict = {}
        format_parts = []
        lang_to_json_key = {'ru': 'russian', 'en': 'english', 'id': 'indonesian', 'th': 'thai'}
        json_key_to_lang = {v: k for k, v in lang_to_json_key.items()}
        lang_to_name = {'ru': 'Russian', 'en': 'English', 'id': 'Indonesian', 'th': 'Thai'}

        for lang in target_languages:
            if not auto_mode and lang == source_lang:
                continue
            if lang in lang_to_json_key:
                key = lang_to_json_key[lang]
                target_languages_dict[key] = lang_to_name[lang]
                if not auto_mode:
                    format_parts.append(f'"{key}": "translation"')

        if not target_languages_dict:
            return (translations, '' if auto_mode else source_lang) if return_detected else translations

        languages_str = ", ".join(target_languages_dict.values())

        want_clean_source = isinstance(_source_out, dict) and auto_mode and 'formatted_source' not in _source_out
        format_rules = tg_format.build_translation_rules(
            emojis=emojis,
            preserve_tokens=('⟦TGE' in text),
            clean_source=want_clean_source,
            log=logger.info,
        )
        if auto_mode:
            # 17.11.2026: поля под язык оригинала в ответе нет (только опциональный очищенный formatted_source).
            codes_str = ", ".join(f"{lang_to_name[c]} ({c})" for c in target_languages if c in lang_to_name)
            json_schema = (
                '{"detected_language": "<iso>", "formatted_source": "<cleaned input in detected_language>", '
                '"translations": {"<iso>": "<translation>"}}'
                if want_clean_source else
                '{"detected_language": "<iso>", "translations": {"<iso>": "<translation>"}}'
            )
            system_prompt = (
                "You are a bilingual translator and mobile message editor.\n"
                "1. Detect the language of the input text and put its ISO 639-1 code (ru, en, id, th, ...) "
                'into "detected_language".\n'
                f"2. Translate the text into EVERY language of this list EXCEPT the detected one: {codes_str}. "
                "If the input language is not in the list, translate into all of them.\n"
                "3. Structure every translation strictly according to the tg-format rules below while preserving "
                "100% of real facts, numbers, dates, times, names, and intent. Never copy the input unchanged, "
                'never return an empty translation, never put the detected language into "translations".\n'
                "Example: Indonesian input, list Russian (ru), Indonesian (id) → "
                '{"detected_language": "id", "translations": {"ru": "<Russian translation>"}}.\n\n'
                f"{format_rules}\n\n"
                f"Return JSON only, in this format: {json_schema}"
            )
        else:
            format_str = "{" + ", ".join(format_parts) + "}"
            source_lang_name = lang_to_name.get(source_lang, "English")
            system_prompt = (
                f"You are a bilingual translator and mobile message editor with expertise in {source_lang_name} and {languages_str}.\n"
                f"Translate the given {source_lang_name} text into {languages_str} and structure every translation "
                "strictly according to the tg-format rules below while preserving 100% of real facts, numbers, "
                "dates, times, names, and intent.\n\n"
                f"{format_rules}\n\n"
                f"Return JSON only in this exact format:\n{format_str}"
            )

        if _text_report is not None and not auto_mode:
            system_prompt += (
                "\nReturn one complete nonempty translation for every requested field. "
                "Never copy the original unchanged as a substitute for a translation."
            )
            if not emojis:
                system_prompt += " Do not introduce any additional emoji."
        user_prompt = text

        logger.info(
            f"🔄 [gpt-translate] mode={'auto' if auto_mode else 'known'} "
            f"source={source_lang or 'auto'} targets={target_languages} "
            f"input_len={len(text)}"
        )

 # timeout=20 на API-вызов — если OpenAI медлит, не блокируем бот навсегда
 # синхронный SDK — в потоке, цикл событий не блокируется
        response = await asyncio.to_thread(
            _chat_with_fallback,
            TRANSLATE_MODEL, TRANSLATE_FALLBACK_MODEL,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            response_format={"type": "json_object"},
            timeout=20.0
        )

        choice = response.choices[0]
        if choice.finish_reason == "length":
            raise ValueError("ответ модели обрезан по длине (finish_reason=length)")
        result = _llm_json(choice.message.content)

 # Telemetry: tokens used
        usage = getattr(response, 'usage', None)
        if usage:
            logger.info(
                f"  [gpt-translate] result tokens: in={usage.prompt_tokens} "
                f"out={usage.completion_tokens} total={usage.total_tokens}"
            )

 # код языка от модели нормализуется ('Russian', 'ru-RU' → 'ru'); не определила — ""
        detected = _norm_lang(result.get('detected_language')) if auto_mode else (source_lang or '').lower()
 # малайский (ms) почти неотличим от индонезийского — считаем его id, только если id есть в паре;
 # иначе оставляем ms (язык вне пары → переводим на все языки пары)
        ms_as_id = 'id' in target_languages
        if auto_mode and detected == 'ms' and ms_as_id:
            detected = 'id'
        if auto_mode and detected:
            logger.info(f"  [gpt-translate] detected source language: {detected}")
        if want_clean_source:
            raw_fmt_src = result.get('formatted_source')
            if isinstance(raw_fmt_src, str) and _valid_formatted_source(text, raw_fmt_src, detected):
                _source_out['formatted_source'] = tg_format.clean_formatted_text(raw_fmt_src)

 # переводы — из {"translations": {"ru": ...}} (auto) или плоских полей {"russian": ...} (known и
 # прежний auto-формат). Ключи — контракт формата ('ru', 'russian', 'RU' → 'ru'), смысл здесь не разбираем.
        raw = {k: v for k, v in result.items() if k != 'detected_language' and _norm_lang(k) in lang_to_json_key}
        nested = result.get('translations')
        if _text_report is None:
            if isinstance(nested, dict):
                raw.update(nested)
            items = raw.items()
        else:
 # Text only. A blank or echoed nested field must not mask a valid flat field.
            items = list(raw.items())
            if isinstance(nested, dict):
                items.extend(nested.items())
        src_norms = {' '.join(t.split()).casefold() for t in (text, clean_text(text), tg_format.strip_plain(text))}

        def _is_echo(v) -> bool:
 # контракт: дословная копия оригинала (в т.ч. в разметке) — не перевод
            sv = str(v)
            return (' '.join(sv.split()).casefold() in src_norms
                    or ' '.join(tg_format.strip_plain(sv).split()).casefold() in src_norms)

        fields = blank = wrong_type = echoes = kept = 0
        echo_langs = set()
        for key, value in items:
            lang_code = _norm_lang(key)
            if lang_code == 'ms' and ms_as_id:
                lang_code = 'id'
            if lang_code not in target_languages:
                continue
            if auto_mode and detected and lang_code == detected:
                continue  # двойная защита: перевод «сам в себя» не показываем
            fields += 1
            if not isinstance(value, str):
                wrong_type += 1
                continue
            value = value.strip()
            if not value:
                blank += 1
                continue
            if auto_mode and _is_echo(value):
                echoes += 1
                echo_langs.add(lang_code)
                continue
            cleaned = tg_format.clean_formatted_text(value)
            if _text_report is not None and lang_code in translations:
                if _is_echo(value):
                    echoes += 1
                    continue
 # Alternatives already returned for this language. Never add a request or repair a lost span.
                usable = _text_report.get('usable')
                if (usable is not None and usable(lang_code, translations[lang_code])
                        and not usable(lang_code, cleaned)):
                    kept += 1
                    continue
            translations[lang_code] = cleaned
        if _text_report is not None:
            logger.info(f"[translation-fields] auto={int(auto_mode)} fields={fields} blank={blank} "
                        f"wrong_type={wrong_type} echoes={echoes} kept={kept} parsed={len(translations)}")

 # Fail-soft: модель назвала язык оригинала, а части языков пары в ответе нет → один повтор в known-режиме
 # (в его формате нет поля под язык оригинала — путать нечего). Сбой повтора → отдаём то, что есть.
        if auto_mode and detected in lang_to_name:
            missing = [l for l in target_languages
                       if l != detected and l in lang_to_json_key and l not in translations]
            if missing:
                auto_all_echo = (_text_report is not None and not _text_report.get('reported')
                                 and blank == 0 and wrong_type == 0
                                 and set(missing).issubset(echo_langs))
                logger.warning(f"  [gpt-translate] нет перевода на {','.join(missing)} (источник {detected}) — "
                               f"повторяю в known-режиме")
                retry = await translate_with_gpt(text, detected, missing, emojis=emojis, _text_report=_text_report)
 # эхо оригинала и в ответе повтора — не перевод
                translations.update({k: v for k, v in retry.items() if k in missing and v and not _is_echo(v)})
                still = [l for l in missing if l not in translations]
                if still:
                    retry_all_echo = (_text_report is not None and not _text_report.get('reported')
                                      and all(isinstance(retry.get(k), str) and bool(retry[k].strip())
                                              and _is_echo(retry[k]) for k in missing))
                    if auto_all_echo and retry_all_echo and not translations:
                        _text_report['all_echo'] = True
                        logger.info(f"  [gpt-translate] все поля ({','.join(still)}) совпали с оригиналом (эхо) и после повтора")
                    else:
                        logger.warning(f"  [gpt-translate] перевода на {','.join(still)} нет и после повтора")

 # язык не назван или не из списка (ms вне пары, de, мусор), а переводов нет → один повтор в auto.
 # В known-режим неизвестный код не передаём: промпт сказал бы модели «переведи English-текст».
        elif auto_mode and not translations and not _retried:
            logger.warning(f"  [gpt-translate] переводов нет, язык источника {detected or 'не определён'} — "
                           f"повторяю в auto-режиме")
            retry, retry_detected = await translate_with_gpt(text, 'auto', target_languages, return_detected=True,
                                                             emojis=emojis, _retried=True, _text_report=_text_report)
            translations.update(retry)
            detected = retry_detected or detected

    except Exception as e:
 # заглушку «Error during translation» больше не подставляем — она уходила клиентам
 # в бизнес-чаты. Пустой результат вызывающие молча пропускают; владелец видит ERROR в сводке.
        if _text_report is None:
            if (getattr(e, 'status_code', None) == 403 and
                    (getattr(e, 'code', None) == 'insufficient_user_quota'
                     or 'insufficient_user_quota' in str(e))):
                logger.error('Ошибка при переводе (PermissionDeniedError): HTTP 403 insufficient_user_quota')
            else:
                logger.error(f"Ошибка при переводе ({type(e).__name__})")
        else:
 # Preserve the recognized quota class without copying exception values or input.
            if not _text_report.get('reported'):
                quota = (getattr(e, 'status_code', None) == 403 and
                         (getattr(e, 'code', None) == 'insufficient_user_quota'
                          or 'insufficient_user_quota' in str(e)))
                if quota:
                    logger.error('Ошибка при переводе (PermissionDeniedError): HTTP 403 insufficient_user_quota')
                else:
                    logger.error('[text-translate] model response not confirmed, no resend')
                _text_report['reported'] = True
        return ({}, '') if return_detected else {}

 # порядок — как в target_languages (порядок строк в сообщении не зависит от порядка ключей модели)
    translations = {l: translations[l] for l in target_languages if l in translations}
    return (translations, detected) if return_detected else translations

async def summarize_with_gpt(text: str, lang: str) -> str:
    """Создает структурированное резюме текста с помощью ChatGPT"""
    try:
        logger.info(f"📝 Начинаем создание резюме текста на языке {lang}: {len(text or '')} симв.")  # без текста
        
        system_prompt = tg_format.build_summary_prompt(lang, log=logger.info)
        
        user_prompt = f"Создай детальное резюме следующего текста, сохранив все ключевые мысли и идеи: {text}"
        
        response = await asyncio.to_thread(  # синхронный SDK — в потоке
            _chat_with_fallback,
            SUMMARY_MODEL, SUMMARY_FALLBACK_MODEL,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            timeout=90.0
        )

        summary = (response.choices[0].message.content or "").strip()
        if not summary:
            raise ValueError(f"пустое резюме (finish_reason={response.choices[0].finish_reason})")
        
 # Нормализуем пробелы и переносы строк для улучшения читаемости
        summary = tg_format.render_telegram_html(summary)
        
        logger.info(f"Получено резюме длиной {len(summary)} символов")
        return summary
        
    except Exception as e:
 # раньше возвращали f"❌ Ошибка…: {e}" — сырой текст ошибки API уходил в чат клиента.
        logger.error(f"Ошибка при создании резюме ({type(e).__name__}): {str(e)[:500]}")
        return None

async def process_message_content(text: str, source_lang: str, chat_settings: dict, voice_duration: int = 0) -> dict:
    """Обрабатывает текстовое сообщение в соответствии с настройками чата
    
    Args:
        text: текст для обработки
        source_lang: язык исходного текста
        chat_settings: настройки чата
        voice_duration: длительность голосового сообщения в секундах (0 если не голосовое сообщение)
    """
    result = {
        "original": text,
        "translations": {},
        "summary": None,
        "source_lang": source_lang
    }
    
 # Определяем целевые языки на основе настроек чата
    target_languages = chat_settings.get("enabled_languages", ["ru", "en"])
    mode = chat_settings.get("mode", MODE_TRANSLATE)
    
 # Для коротких сообщений (<30 сек) изменяем режим
    original_mode = mode
    if voice_duration > 0 and voice_duration < 30:
        if mode == MODE_BOTH:
            mode = MODE_TRANSLATE
            logger.info(f"Короткое голосовое сообщение ({voice_duration} сек): только перевод без саммаризации")
        elif mode == MODE_SUMMARIZE:
 # Для коротких сообщений в режиме саммаризации ничего не делаем
            logger.info(f"Короткое голосовое сообщение ({voice_duration} сек): в режиме саммаризации игнорируем короткие сообщения")
 # Возвращаем специальный флаг, чтобы бот ничего не делал
            return {
                "original": text,
                "translations": {},
                "summary": None,
                "source_lang": source_lang,
                "ignore": True  # Специальный флаг для игнорирования сообщения
            }
    
 # Выполняем перевод, если это требуется
    if mode in [MODE_TRANSLATE, MODE_BOTH]:
        src_box = {}
        translations, detected = await translate_with_gpt(text, source_lang, target_languages,
                                                          return_detected=True, emojis=True,
                                                          _source_out=src_box)
        result["translations"] = translations
        if src_box.get("formatted_source"):
            result["formatted_original"] = src_box["formatted_source"]
 # язык голосового определяет LLM перевода (auto) — по нему дальше выбираются язык резюме,
 # подпись оригинала и язык озвучки
        if detected and source_lang in (None, '', 'auto', 'unknown'):
            source_lang = detected
            result["source_lang"] = detected
            if detected not in target_languages:
 # как раньше temp_languages в handle_voice: язык оригинала в списке — выбор языка резюме не меняется
                target_languages = list(target_languages) + [detected]
    
 # Выполняем саммаризацию, если это требуется
    if mode in [MODE_SUMMARIZE, MODE_BOTH]:
 # Определяем язык для саммаризации
        summary_lang = None
        
 # В режиме только саммаризации используем язык оригинала
        if mode == MODE_SUMMARIZE:
            summary_lang = source_lang
            logger.info(f"Режим только саммаризации: используем язык оригинала {source_lang}")
 # В режиме и перевод, и саммаризация используем целевой язык
        else:
 # Если есть только два языка, выбираем противоположный
            if len(target_languages) == 2:
                summary_lang = target_languages[0] if target_languages[1] == source_lang else target_languages[1]
 # Если язык исходного текста указан в списке, выбираем первый отличный от исходного
            else:
                for lang in target_languages:
                    if lang != source_lang:
                        summary_lang = lang
                        break
            
 # Если не нашли подходящий язык, используем английский или русский
            if not summary_lang or summary_lang == source_lang:
                summary_lang = "en" if source_lang != "en" else "ru"
                
            logger.info(f"Режим перевода и саммаризации: саммаризация будет на языке: {summary_lang}")
        
 # Подготовка текста для саммаризации
        text_to_summarize = text
        
 # Переводим только если нужно саммаризировать на другом языке и это не режим "только саммаризация"
        if summary_lang != source_lang and mode != MODE_SUMMARIZE:
            if summary_lang in result["translations"]:
                text_to_summarize = result["translations"][summary_lang]  # перевод уже есть — второй вызов не нужен
            else:
                translations = await translate_with_gpt(text, source_lang, [summary_lang], emojis=False)
                text_to_summarize = translations.get(summary_lang)

 # Теперь выполняем саммаризацию на языке перевода.
 # перевода для резюме нет (сбой LLM) — резюме не делаем, а не пересказываем текст ошибки.
        summary = await summarize_with_gpt(text_to_summarize, summary_lang) if text_to_summarize else None
        result["summary"] = summary
        result["summary_lang"] = summary_lang
    
    return result

async def split_long_message(text: str, max_length: int = 4000) -> list:
    """Разбивает длинные сообщения на части, не превышающие max_length символов"""
    if len(text) <= max_length:
        return [text]
        
    parts = []
 # Находим ближайший к max_length символу перенос строки или пробел
    current_pos = 0
    while current_pos < len(text):
        if current_pos + max_length >= len(text):
            parts.append(text[current_pos:])
            break
            
 # Находим место для разделения
        split_pos = text.rfind('\n', current_pos, current_pos + max_length)
        if split_pos == -1 or split_pos == current_pos:
            split_pos = text.rfind(' ', current_pos, current_pos + max_length)
            
        if split_pos == -1 or split_pos == current_pos:
 # Если не нашли подходящее место для разделения, просто разделяем по max_length
            split_pos = current_pos + max_length
            
        parts.append(text[current_pos:split_pos])
        current_pos = split_pos + 1
        
    return parts

async def safe_delete_message(message, force_delete=False):
    """Безопасно удаляет сообщение, игнорируя ошибки если сообщение не найдено или уже удалено
    
    Параметры:
    message - объект сообщения для удаления
    force_delete - если True, удаляем в любом случае; если False, пропускаем удаление, чтобы избежать дублирования
    """
 # Добавляем глобальный флаг отключения удаления сообщений
    global disable_message_deletion
    
 # Проверяем, надо ли удалять сообщение
    if disable_message_deletion and not force_delete:
        logger.info("Удаление сообщений отключено глобально")
        return False
    
    if message:
 # Проверяем, приватный ли это чат
        is_private_chat = False
        if hasattr(message, 'chat') and message.chat and message.chat.type == ChatType.PRIVATE:
            is_private_chat = True
        
 # Проверяем, является ли это бизнес-сообщением
        is_business = False
        if hasattr(message, 'business_chat_id'):
            is_business = True
        
 # Если это приватный чат или бизнес-чат и не является принудительным удалением
        if (is_private_chat or is_business) and not force_delete:
            logger.info("Не удаляем сообщение в приватном/бизнес чате")
            return False
        
 # Во всех остальных случаях пытаемся удалить
        try:
            await message.delete()
            logger.info("Сообщение успешно удалено")
            return True
        except Exception as e:
            logger.debug(f"Игнорируемая ошибка при удалении сообщения: {e}")
            return False
    return False

async def safe_edit_message(context, processing_msg, text, parse_mode=None):
    """Безопасно обновляет текст сообщения без удаления и повторной отправки"""
    if not processing_msg or not text:
        logger.warning("Не удалось обновить сообщение: отсутствуют обязательные параметры")
        return False
    
 # Проверяем, приватный ли это чат
    is_private = False
    is_business_message = False
    
    if hasattr(processing_msg, 'chat') and processing_msg.chat and processing_msg.chat.type == ChatType.PRIVATE:
        is_private = True
        logger.debug("Обнаружен приватный чат, используем прямое редактирование")
    
 # Проверяем, является ли это бизнес-сообщением
    if hasattr(processing_msg, 'business_chat_id'):
        is_business_message = True
        logger.debug("Обнаружено бизнес-сообщение")
    
    try:
 # Пытаемся напрямую редактировать сообщение через объект сообщения (как в translator_bot.py)
        if hasattr(processing_msg, 'edit_text'):
            await processing_msg.edit_text(
                text=text.strip(),
                parse_mode=parse_mode
            )
            logger.debug("Сообщение успешно обновлено через edit_text")
            return True
        else:
 # Если нет метода edit_text, используем context.bot
            await context.bot.edit_message_text(
                text=text.strip(),
                chat_id=processing_msg.chat_id,
                message_id=processing_msg.message_id,
                parse_mode=parse_mode
            )
            logger.debug("Сообщение успешно обновлено через context.bot")
            return True
    except telegram.error.BadRequest as br_error:
 # Обрабатываем случай, когда текст не изменился
        if "message is not modified" in str(br_error):
            logger.debug("Текст сообщения не был изменен")
            return True  # Это не ошибка, так как текст уже такой как нужно
        elif "Message to edit not found" in str(br_error) and is_private:
 # В приватных чатах иногда нельзя редактировать сообщения
            logger.info("Невозможно редактировать сообщение в приватном чате: сообщение не найдено")
 # Попробуем отправить новое сообщение
            try:
                if hasattr(processing_msg, 'reply_text'):
                    await processing_msg.reply_text(text.strip(), parse_mode=parse_mode)
                    logger.debug("Отправлено новое сообщение вместо редактирования")
                    return True
            except Exception as reply_error:
                logger.warning(f"Ошибка при отправке нового сообщения: {reply_error}")
        else:
            logger.warning(f"Ошибка при обновлении: {br_error}")
    except Exception as e:
        logger.warning(f"Общая ошибка при обновлении сообщения: {e}")
    
 # Если мы дошли до этой точки, значит все попытки не удались
    return False

def get_parse_mode_for_mode(mode: str):
    """Return HTML for summary modes and plain text (None) by default."""
    if mode in [MODE_SUMMARIZE, MODE_BOTH]:
        return 'HTML'
    return None

async def safe_send_message(message_obj, text: str, parse_mode: str = None, mode: str = None):
    """Safely send a message, splitting long texts via _split_message_parts."""
    if message_obj is None:
        logger.error(f"Ошибка: message_obj равен None. Невозможно отправить сообщение ({len(text or '')} симв.)")
        return None
    if parse_mode is None:
        if mode in [MODE_SUMMARIZE, MODE_BOTH] or any(
            tag in (text or '') for tag in ('<b>', '<i>', '<code>', '<pre>', '<a href=')
        ):
            parse_mode = 'HTML'

    async def _send(body: str, pm):
        if len(body) <= 4096:
            return await message_obj.reply_text(body, parse_mode=pm)
        parts = _split_message_parts(body, pm)
        last_message = None
        for part in parts:
            last_message = await message_obj.reply_text(part, parse_mode=pm)
        return last_message

    try:
        logger.debug(f"Отправка сообщения с parse_mode: {parse_mode}")
        return await _send(text, parse_mode)
    except BadRequest as e:
        err_low = str(e).lower()
        if parse_mode is not None and any(m in err_low for m in _PARSE_ERR_MARKERS):
            logger.warning(f"Сбой разметки {parse_mode} при отправке ({_tg_why(e)}) — отправляю без разметки")
            plain_body = _strip_markup(text, parse_mode)
            try:
                return await _send(plain_body, None)
            except Exception as inner_e:
                logger.error(f"Не удалось отправить даже простое сообщение: {_tg_why(inner_e)}")
                return None
        logger.error(f"Ошибка при отправке сообщения: {_tg_why(e)}")
        return None
    except Exception as e:
        logger.error(f"Ошибка при отправке сообщения: {_tg_why(e)}")
        return None

async def generate_audio(text: str, lang: str) -> bytes:
    """Генерирует аудио используя gpt-4o-mini-tts с языковыми инструкциями"""
    try:
        voice = VOICES.get(lang, 'onyx')
        instructions = TTS_INSTRUCTIONS.get(lang, 'Speak clearly in the language of the text.')

        logger.info(f"TTS [{lang}] voice={voice}: {len(text)} симв.")  # без текста перевода

        response = await asyncio.to_thread(  # синхронный SDK — в потоке
            openai_client.audio.speech.create,
            model=TTS_MODEL,
            voice=voice,
            input=text,
            instructions=instructions
        )
        return response.content

    except Exception as e:
        logger.error(f"Ошибка генерации аудио: {e}", exc_info=True)
        raise

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработчик команды /start"""
    message_obj = get_effective_message(update)
    if message_obj is None:
        logger.error("None message_obj в start")
        return
        
    await message_obj.reply_text(
        'Я бот для перевода голосовых сообщений.\n\n'
        'Я автоматически определяю язык (русский или индонезийский) и перевожу:\n'
        'Русский → Индонезийский\n'
        'Индонезийский → Русский\n'
        ' + добавляю перевод на английский\n\n'
        'Просто отправь мне голосовое сообщение!'
    )

def get_effective_message(update: Update):
    """Определяет актуальный объект сообщения (обычное или бизнес)"""
    if hasattr(update, 'message') and update.message is not None:
        return update.message
    elif hasattr(update, 'business_message') and update.business_message is not None:
        return update.business_message
    elif hasattr(update, 'effective_message') and update.effective_message is not None:
        return update.effective_message
    else:
        logger.error("Не удалось получить объект сообщения из update")
        return None

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработчик команды /start"""
    username = update.effective_user.first_name if update.effective_user else "пользователь"
    start_text = (
        'Я голосовой переводчик и саммаризатор. Отправляйте мне голосовые сообщения, а я буду их переводить и/или создавать краткое резюме.\n\n'
        '<b>🔥 Основные возможности:</b>\n'
        '• Перевод голосовых сообщений\n'
        '• Перевод текстовых сообщений (опционально, по флагу /text_on)\n'
        '• Саммаризация длинных сообщений (&gt;30 сек)\n'
        '• Поддержка русского, английского, индонезийского и тайского языков\n'
        '• Быстрые команды для переключения режимов\n\n'
        'Для подробной информации отправьте команду /help или &gt;help\n'
        'Для настройки бота используйте /settings или &gt;settings'
    )
    
    # Получаем актуальный объект сообщения и используем безопасную отправку
    message_obj = get_effective_message(update)
    await safe_send_message(message_obj, start_text, parse_mode='HTML')

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработчик команды /help"""
    # Получаем актуальный объект сообщения
    message_obj = get_effective_message(update)
    
    # Определяем тип чата для показа соответствующих команд
    chat_type = 'unknown'
    if message_obj and hasattr(message_obj, 'chat'):
        chat_type = message_obj.chat.type
    
    # Базовый текст справки
    help_text = (
        '<b>Как использовать бота:</b>\n\n'
        '1. Отправьте голосовое сообщение\n'
        '2. Бот определит язык\n'
        '3. Переведет и/или саммаризирует согласно настройкам\n'
        '4. Покажет результат\n\n'
        'ℹ️ В групповых чатах используй команды через "/". В приватных также можно через "&gt;" '
        '(короче, не нужно писать имя бота).\n\n'
        '<b>Поддерживаемые языки:</b>\n'
        'Русский, Индонезийский, Английский, Тайский\n\n'
        '<b>Быстрые команды для языков:</b>\n'
        '/settings_langs_ru_en - Русский и Английский\n'
        '/settings_langs_ru_id - Русский и Индонезийский\n'
        '/settings_langs_en_id - Английский и Индонезийский\n'
        '/settings_langs_ru_th - Русский и Тайский\n'
        '/settings_langs_en_th - Английский и Тайский\n'
        '/settings_langs_id_th - Индонезийский и Тайский\n\n'
        '<b>Быстрые команды для режимов:</b>\n'
        '/settings_mode_translate - только перевод\n'
        '/settings_mode_summarize - только саммаризация\n'
        '/settings_mode_both - и перевод, и саммаризация\n\n'
        '<b>Дополнительные настройки:</b>\n'
        '/settings - общие настройки бота\n'
        '/tts_on - включить генерацию аудио\n'
        '/tts_off - выключить генерацию аудио\n'
        '/tts on/off - традиционное управление аудио\n'
        '/text_on - включить перевод текстовых сообщений\n'
        '/text_off - выключить перевод текстовых сообщений\n'
        '/text on/off - традиционное управление переводом текста\n'
        '/balance - проверить баланс OpenAI API (только для владельца)\n\n'
        '<b>Обработка голосовых сообщений:</b>\n'
        '- Короткие (менее 30 сек): только перевод в режиме "summarize"\n'
        '- Длинные (более 30 сек): автоматически добавляется саммаризация\n\n'
        '<b>Обработка текстовых сообщений:</b>\n'
        '- По умолчанию выключена. Включается флагом /text_on per-чат.\n'
        '- Когда включена — переводит на все enabled_languages кроме источника.\n\n'
        '<b>Настройки:</b>\n'
        '/settings - все настройки бота для текущего чата\n'
        '/languages - настройка языков перевода\n'
        '/tts - включение/выключение озвучки\n'
        '/text - включение/выключение перевода текста'
    )
    
    # Добавляем информацию о командах с префиксом ">" для приватных чатов
    if chat_type == ChatType.PRIVATE:
        alternative_help = (
            '\n\n<b>Специальные команды для приватных чатов:</b>\n'
            'В приватных чатах можно использовать команды с префиксом "&gt;" вместо "/"\n\n'
            '<b>Сокращённые команды языков:</b>\n'
            '&gt;ru_en - Русский и Английский\n'
            '&gt;ru_id - Русский и Индонезийский\n'
            '&gt;en_id - Английский и Индонезийский\n\n'
            '<b>Сокращённые команды режимов:</b>\n'
            '&gt;translate - только перевод\n'
            '&gt;summarize - только саммаризация\n'
            '&gt;both - и перевод, и саммаризация\n\n'
            '<b>Перевод текстовых сообщений:</b>\n'
            '&gt;text_on - включить перевод текста\n'
            '&gt;text_off - выключить перевод текста\n\n'
            'Также работают все обычные команды с префиксом "&gt;":\n'
            '&gt;help, &gt;settings, &gt;languages, &gt;tts, &gt;text и т.д.'
        )
        help_text += alternative_help
    
    await safe_send_message(message_obj, help_text, parse_mode='HTML')

async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработчик команды /settings для настройки бота в чате"""
    message_obj = get_effective_message(update)
    if message_obj is None:
        logger.error("None message_obj в settings_command")
        return
        
    user = update.effective_user
    chat = update.effective_chat
    
    if not chat:
        await safe_send_message(message_obj, "❌ Эта команда может использоваться только в групповых чатах.")
        return
    
 # Проверяем права администратора для пользователя в чате
    is_admin = False
    if chat.type != ChatType.PRIVATE:
        try:
            chat_member = await context.bot.get_chat_member(chat.id, user.id)
            is_admin = chat_member.status in ['creator', 'administrator']
        except Exception as e:
            logger.error(f"Ошибка при проверке прав администратора: {str(e)}", exc_info=True)
    else:
 # В личных чатах пользователь всегда имеет права администратора
        is_admin = True
    
 # Также проверяем, является ли пользователь владельцем бота
    is_owner = False
    if user.username and OWNER_USERNAME and user.username.lower() == OWNER_USERNAME.lower():
        is_owner = True
    elif OWNER_ID and str(user.id) == str(OWNER_ID):
        is_owner = True
    
    if not (is_admin or is_owner):
        await update.message.reply_text("❌ У вас нет прав для изменения настроек бота в этом чате.")
        return
    
 # Получаем текущие настройки чата
    settings = load_chat_settings()
    chat_id_str = str(chat.id)
    
    if chat_id_str not in settings:
        settings[chat_id_str] = DEFAULT_CHAT_SETTINGS.copy()
    
    chat_settings = settings[chat_id_str]
    
 # Формируем сообщение с инструкциями по настройке (используем HTML-форматирование)
    message = (
        "⚙️ <b>Настройки бота для этого чата</b>\n\n"
        "Вы можете настроить бота, используя следующие команды:\n\n"
        
        "🔄 <b>Режим работы</b>:\n"
        "/settings_mode_translate - только перевод\n"
        "/settings_mode_summarize - только саммаризация\n"
        "/settings_mode_both - и перевод, и саммаризация\n\n"
        
        "🌐 <b>Языки перевода</b>:\n"
        "/settings_langs_ru_en - Русский и Английский\n"
        "/settings_langs_ru_id - Русский и Индонезийский\n"
        "/settings_langs_en_id - Английский и Индонезийский\n"
        "/settings_langs_ru_th - Русский и Тайский\n"
        "/settings_langs_en_th - Английский и Тайский\n"
        "/settings_langs_id_th - Индонезийский и Тайский\n\n"
        
        "🔊 <b>Генерация аудио</b>:\n"
        "/tts_on - включить генерацию аудио\n"
        "/tts_off - выключить генерацию аудио\n\n"

        "📝 <b>Перевод текстовых сообщений</b>:\n"
        "/text_on - включить перевод текста\n"
        "/text_off - выключить перевод текста\n\n"

        "📊 <b>Статистика</b> (только для владельца):\n"
        "/stats - получить статистику использования бота\n\n"

        "🔄 <b>Текущие настройки</b>:\n"
        f"- Языки: {html.escape(', '.join(str(x) for x in chat_settings['enabled_languages']))}\n"
        f"- Режим: {html.escape(str(chat_settings['mode']))}\n"
        f"- Генерация аудио: {'✅ Включена' if chat_settings['tts_enabled'] else '❌ Выключена'}\n"
        f"- Перевод текста: {'✅ Включён' if chat_settings.get('text_translate', False) else '❌ Выключен'}"
    )
    
 # Получаем актуальный объект сообщения для ответа
    message_obj = get_effective_message(update)
    
    if not message_obj:
        logger.error("Не удалось найти объект сообщения для ответа")
        return
        
 # Используем безопасную отправку сообщения
    await safe_send_message(message_obj, message, parse_mode='HTML')

async def settings_langs_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработчик команды /settings_langs для настройки языков перевода"""
    user = update.effective_user
    chat = update.effective_chat
    
 # Получаем объект сообщения с помощью нашей безопасной функции
    message_obj = get_effective_message(update)
    if message_obj is None:
        logger.error("Не удалось найти объект сообщения для ответа в settings_langs_command")
        return
        
    if not chat:
        return
    
 # Проверяем права администратора
    is_admin = False
    if chat.type != ChatType.PRIVATE:
        try:
            chat_member = await context.bot.get_chat_member(chat.id, user.id)
            is_admin = chat_member.status in ['creator', 'administrator']
        except Exception as e:
            logger.error(f"Ошибка при проверке прав администратора: {str(e)}", exc_info=True)
    else:
        is_admin = True
    
 # Правильная проверка на владельца бота
    is_owner = False
    if user.username and OWNER_USERNAME and user.username.lower() == OWNER_USERNAME.lower():
        is_owner = True
    elif OWNER_ID and str(user.id) == str(OWNER_ID):
        is_owner = True
    
    if not (is_admin or is_owner):
        await update.message.reply_text("❌ У вас нет прав для изменения настроек бота в этом чате.")
        return
    
 # Получаем текущие настройки
    settings = load_chat_settings()
    chat_id_str = str(chat.id)
    
    if chat_id_str not in settings:
        settings[chat_id_str] = DEFAULT_CHAT_SETTINGS.copy()
    
 # Получаем аргументы команды
    args = context.args
    
    if not args:
        await message_obj.reply_text(
            "❓ Пожалуйста, укажите языки для перевода. Например:\n"
            "`/settings_langs ru en` - для русского и английского\n"
            "Доступные языки: ru (Русский), en (Английский), id (Индонезийский), th (Тайский)\n\n"
            "Или используйте быстрые команды:\n"
            "/settings_langs_ru_en - Русский и Английский\n"
            "/settings_langs_ru_id - Русский и Индонезийский\n"
            "/settings_langs_en_id - Английский и Индонезийский\n"
            "/settings_langs_ru_th - Русский и Тайский\n"
            "/settings_langs_en_th - Английский и Тайский\n"
            "/settings_langs_id_th - Индонезийский и Тайский"
        )
        return

 # Валидация языков
    valid_langs = ["ru", "en", "id", "th"]
    selected_langs = []

    for lang in args:
        lang = lang.lower()
        if lang in valid_langs:
            selected_langs.append(lang)

    if not selected_langs:
        await message_obj.reply_text(
            "❌ Не указаны корректные языки. Доступные языки:\n"
            "ru (Русский), en (Английский), id (Индонезийский), th (Тайский)"
        )
        return
    
 # Обновляем настройки
    settings[chat_id_str]["enabled_languages"] = selected_langs
    save_chat_settings(settings)
    
    await message_obj.reply_text(
        f"✅ Языки перевода успешно обновлены!\n"
        f"Теперь для этого чата будут использоваться следующие языки: {', '.join(selected_langs)}"
    )

async def settings_langs_ru_en_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Быстрая команда для выбора русского и английского языков"""
 # Создаем аргументы вручную и перенаправляем на основную функцию
    context.args = ["ru", "en"]
    await settings_langs_command(update, context)

async def settings_langs_ru_id_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Быстрая команда для выбора русского и индонезийского языков"""
 # Создаем аргументы вручную и перенаправляем на основную функцию
    context.args = ["ru", "id"]
    await settings_langs_command(update, context)

async def settings_langs_en_id_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Быстрая команда для выбора английского и индонезийского языков"""
 # Создаем аргументы вручную и перенаправляем на основную функцию
    context.args = ["en", "id"]
    await settings_langs_command(update, context)

async def settings_langs_ru_th_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Быстрая команда для выбора русского и тайского языков"""
    context.args = ["ru", "th"]
    await settings_langs_command(update, context)

async def settings_langs_en_th_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Быстрая команда для выбора английского и тайского языков"""
    context.args = ["en", "th"]
    await settings_langs_command(update, context)

async def settings_langs_id_th_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Быстрая команда для выбора индонезийского и тайского языков"""
    context.args = ["id", "th"]
    await settings_langs_command(update, context)

async def settings_mode_translate_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Быстрая команда для включения режима перевода"""
 # Создаем аргументы вручную и перенаправляем на основную функцию
    context.args = ["translate"]
    await settings_mode_command(update, context)

async def settings_mode_summarize_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Быстрая команда для включения режима саммаризации"""
 # Создаем аргументы вручную и перенаправляем на основную функцию
    context.args = ["summarize"]
    await settings_mode_command(update, context)

async def settings_mode_both_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Быстрая команда для включения режима перевода и саммаризации"""
 # Создаем аргументы вручную и перенаправляем на основную функцию
    context.args = ["both"]
    await settings_mode_command(update, context)

# Добавляем обработчики для транслитерированных команд

async def settings_mode_perevod_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Транслитерированная команда для включения режима перевода"""
    context.args = ["translate"]
    await settings_mode_command(update, context)

async def settings_mode_sammarajz_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Транслитерированная команда для включения режима саммаризации"""
    context.args = ["summarize"]
    await settings_mode_command(update, context)

async def settings_mode_bof_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Транслитерированная команда для включения режима перевода и саммаризации"""
    context.args = ["both"]
    await settings_mode_command(update, context)

# Быстрые команды для включения/выключения генерации аудио
async def tts_on_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Быстрая команда для включения генерации аудио"""
 # Создаем аргументы вручную и перенаправляем на основную функцию
    context.args = ["on"]
    await settings_tts_command(update, context)

async def tts_off_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Быстрая команда для выключения генерации аудио"""
 # Создаем аргументы вручную и перенаправляем на основную функцию
    context.args = ["off"]
    await settings_tts_command(update, context)

async def settings_mode_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработчик команды /settings_mode для настройки режима работы бота"""
 # Получаем объект сообщения
    message_obj = get_effective_message(update)
    if message_obj is None:
        logger.error("None message_obj в settings_mode_command")
        return
        
    user = update.effective_user
    chat = update.effective_chat
    
    if not chat:
        return
    
 # Проверяем права администратора
    is_admin = False
    if chat.type != ChatType.PRIVATE:
        try:
            chat_member = await context.bot.get_chat_member(chat.id, user.id)
            is_admin = chat_member.status in ['creator', 'administrator']
        except Exception as e:
            logger.error(f"Ошибка при проверке прав администратора: {str(e)}", exc_info=True)
    else:
        is_admin = True
    
 # Правильная проверка на владельца бота
    is_owner = False
    if user.username and OWNER_USERNAME and user.username.lower() == OWNER_USERNAME.lower():
        is_owner = True
    elif OWNER_ID and str(user.id) == str(OWNER_ID):
        is_owner = True
    
    if not (is_admin or is_owner):
        await message_obj.reply_text("❌ У вас нет прав для изменения настроек бота в этом чате.")
        return
    
 # Получаем текущие настройки
    settings = load_chat_settings()
    chat_id_str = str(chat.id)
    
    if chat_id_str not in settings:
        settings[chat_id_str] = DEFAULT_CHAT_SETTINGS.copy()
    
 # Получаем аргументы команды
    args = context.args
    
    if not args:
        await message_obj.reply_text(
            "❓ Выберите режим работы бота:\n\n"
            "Доступные режимы:\n"
            "- `translate` - только перевод\n"
            "- `summarize` - только саммаризация\n"
            "- `both` - и перевод, и саммаризация\n\n"
            "Быстрые команды:\n"
            "/settings_mode_translate - только перевод\n"
            "/settings_mode_summarize - только саммаризация\n"
            "/settings_mode_both - и перевод, и саммаризация\n\n"
            "Транслитерация:\n"
            "/settings_mode_perevod - только перевод\n"
            "/settings_mode_sammarajz - только саммаризация\n"
            "/settings_mode_bof - и перевод, и саммаризация"
        )
        return
    
    mode = args[0].lower()
    
    if mode not in [MODE_TRANSLATE, MODE_SUMMARIZE, MODE_BOTH]:
        await message_obj.reply_text(
            "❌ Некорректный режим. Доступные режимы:\n"
            "- `translate` - только перевод\n"
            "- `summarize` - только саммаризация\n"
            "- `both` - и перевод, и саммаризация"
        )
        return
    
 # Обновляем настройки
    settings[chat_id_str]["mode"] = mode
    save_chat_settings(settings)
    
    mode_name = {
        MODE_TRANSLATE: "только перевод",
        MODE_SUMMARIZE: "только саммаризация",
        MODE_BOTH: "перевод и саммаризация"
    }
    
    await message_obj.reply_text(
        f"✅ Режим работы бота успешно обновлен!\n"
        f"Новый режим: {mode_name.get(mode, mode)}"
    )

async def settings_tts_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработчик команды /settings_tts для включения/выключения генерации аудио"""
 # Получаем объект сообщения
    message_obj = get_effective_message(update)
    if message_obj is None:
        logger.error("None message_obj в settings_tts_command")
        return
        
    user = update.effective_user
    chat = update.effective_chat
    
    if not chat:
        return
    
 # Проверяем права администратора
    is_admin = False
    if chat.type != ChatType.PRIVATE:
        try:
            chat_member = await context.bot.get_chat_member(chat.id, user.id)
            is_admin = chat_member.status in ['creator', 'administrator']
        except Exception as e:
            logger.error(f"Ошибка при проверке прав администратора: {str(e)}", exc_info=True)
    else:
        is_admin = True
    
 # Правильная проверка на владельца бота
    is_owner = False
    if user.username and OWNER_USERNAME and user.username.lower() == OWNER_USERNAME.lower():
        is_owner = True
    elif OWNER_ID and str(user.id) == str(OWNER_ID):
        is_owner = True
    
    if not (is_admin or is_owner):
        await message_obj.reply_text("❌ У вас нет прав для изменения настроек бота в этом чате.")
        return
    
 # Получаем текущие настройки
    settings = load_chat_settings()
    chat_id_str = str(chat.id)
    
    if chat_id_str not in settings:
        settings[chat_id_str] = DEFAULT_CHAT_SETTINGS.copy()
    
 # Получаем аргументы команды
    args = context.args
    
    if not args or args[0].lower() not in ["on", "off"]:
        await message_obj.reply_text(
            "❓ Пожалуйста, укажите 'on' для включения или 'off' для выключения генерации аудио.\n"
            "Пример: `/settings_tts on`"
        )
        return
    
    tts_enabled = args[0].lower() == "on"
    
 # Обновляем настройки
    settings[chat_id_str]["tts_enabled"] = tts_enabled
    save_chat_settings(settings)
    
    await message_obj.reply_text(
        f"✅ Настройки генерации аудио обновлены!\n"
        f"Генерация аудио: {'✅ Включена' if tts_enabled else '❌ Выключена'}"
    )


async def settings_text_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработчик команды /settings_text для включения/выключения перевода текстовых сообщений"""
    message_obj = get_effective_message(update)
    if message_obj is None:
        logger.error("None message_obj в settings_text_command")
        return

    user = update.effective_user
    chat = update.effective_chat
    if not chat:
        return

 # Права администратора
    is_admin = False
    if chat.type != ChatType.PRIVATE:
        try:
            chat_member = await context.bot.get_chat_member(chat.id, user.id)
            is_admin = chat_member.status in ['creator', 'administrator']
        except Exception as e:
            logger.error(f"Ошибка при проверке прав администратора: {str(e)}", exc_info=True)
    else:
        is_admin = True

 # Владелец бота
    is_owner_flag = False
    if user.username and OWNER_USERNAME and user.username.lower() == OWNER_USERNAME.lower():
        is_owner_flag = True
    elif OWNER_ID and str(user.id) == str(OWNER_ID):
        is_owner_flag = True

    if not (is_admin or is_owner_flag):
        await message_obj.reply_text("❌ У вас нет прав для изменения настроек бота в этом чате.")
        return

    settings = load_chat_settings()
    chat_id_str = str(chat.id)
    if chat_id_str not in settings:
        settings[chat_id_str] = DEFAULT_CHAT_SETTINGS.copy()

    args = context.args
    if not args or args[0].lower() not in ["on", "off"]:
        await message_obj.reply_text(
            "❓ Пожалуйста, укажите 'on' для включения или 'off' для выключения перевода текста.\n"
            "Пример: `/settings_text on`"
        )
        return

    text_translate = args[0].lower() == "on"
    settings[chat_id_str]["text_translate"] = text_translate
    save_chat_settings(settings)

    await message_obj.reply_text(
        f"✅ Настройки перевода текста обновлены!\n"
        f"Перевод текстовых сообщений: {'✅ Включён' if text_translate else '❌ Выключен'}"
    )


async def text_on_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Быстрая команда для включения перевода текстовых сообщений"""
    context.args = ["on"]
    await settings_text_command(update, context)


async def text_off_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Быстрая команда для выключения перевода текстовых сообщений"""
    context.args = ["off"]
    await settings_text_command(update, context)


async def is_owner(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Проверяет, является ли отправитель владельцем бота."""
    message = update.message if update.message else update.callback_query.message
    user = message.from_user
    owner_id = OWNER_ID and str(user.id) == str(OWNER_ID)
    owner_username = user.username and OWNER_USERNAME and user.username.lower() == OWNER_USERNAME.lower()
    
    return owner_id or owner_username


async def check_openai_balance() -> dict:
    """Получает информацию о балансе OpenAI API. синхронные requests — в потоке."""
    return await asyncio.to_thread(_check_openai_balance_sync)


def _check_openai_balance_sync() -> dict:
    try:
        import requests
        import os

        api_key = os.getenv('OPENAI_API_KEY')
        oai_base = (os.getenv('OPENAI_BASE_URL') or 'https://api.openai.com/v1').rstrip('/')
        if not api_key:
            return {"success": False, "error": "API ключ не найден в переменных окружения."}

 # Подготовка дат для запросов
        import datetime as dt
        now = datetime.now()
        start_date = (now - dt.timedelta(days=90)).strftime("%Y-%m-%d")
        end_date = (now + dt.timedelta(days=1)).strftime("%Y-%m-%d")
        sub_date = datetime(now.year, now.month, 1).strftime("%Y-%m-%d")

 # Подготовка заголовков
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }
        
        try:
 # Получаем информацию о подписке (лимит)
            sub_url = f"{oai_base}/dashboard/billing/subscription"
            response = requests.get(sub_url, headers=headers)
            response.raise_for_status()  # Вызовет исключение при HTTP-ошибках
            total_amount = response.json().get("hard_limit_usd", 0)
            
 # Получаем информацию об использовании
            if total_amount > 20:  # Если лимит большой, используем текущий месяц
                usage_url = f"{oai_base}/dashboard/billing/usage?start_date={sub_date}&end_date={end_date}"
            else:
                usage_url = f"{oai_base}/dashboard/billing/usage?start_date={start_date}&end_date={end_date}"
            
            response = requests.get(usage_url, headers=headers)
            response.raise_for_status()
            total_usage = response.json().get("total_usage", 0) / 100  # Центы в доллары
            
 # Проверяем доступ к GPT-4
            models_url = f"{oai_base}/models"
            response = requests.get(models_url, headers=headers)
            response.raise_for_status()
            models = response.json().get("data", [])
            can_access_gpt4 = any(model.get("id") == "gpt-4" for model in models)
            
 # Формируем результат
            return {
                "success": True,
                "usage": total_usage,
                "hard_limit": total_amount,
                "remaining": total_amount - total_usage,
                "start_date": sub_date if total_amount > 20 else start_date,
                "end_date": end_date,
                "can_access_gpt4": can_access_gpt4
            }
            
        except requests.exceptions.HTTPError as e:
            return {"success": False, "error": f"Ошибка API (HTTP {e.response.status_code}): {e.response.text}"}
            
    except Exception as e:
        logger.error(f"Ошибка при проверке баланса OpenAI: {str(e)}", exc_info=True)
        return {"success": False, "error": f"Произошла ошибка: {str(e)}"}


async def balance_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Отправляет информацию о балансе OpenAI API (только для владельца)."""
 # Получаем объект сообщения
    message_obj = get_effective_message(update)
    if message_obj is None:
        logger.error("None message_obj в balance_command")
        return
        
 # Проверяем, что это запрос от владельца бота
    if not await is_owner(update, context):
        await message_obj.reply_text("❌ Эта команда доступна только владельцу бота.")
        return
    
 # Отправляем сообщение о начале проверки
    processing_msg = await message_obj.reply_text("🔄 Проверяю баланс OpenAI API...")
    
 # Получаем информацию о балансе
    balance_info = await check_openai_balance()
    
    if not balance_info["success"]:
        await processing_msg.edit_text(f"❌ Ошибка при проверке баланса: {balance_info['error']}")
        return
    
 # Формируем текст сообщения
    message_text = f"""✅ <b>Информация о балансе OpenAI API:</b>

• Период: {balance_info['start_date']} - {balance_info['end_date']}
• Использовано: ${balance_info['usage']:.2f}
"""
    
 # Добавляем информацию о лимите и остатке, если они есть
    if "hard_limit" in balance_info:
        message_text += f"• Лимит: ${balance_info['hard_limit']:.2f}\n"
    
    if "remaining" in balance_info:
        message_text += f"• Осталось: ${balance_info['remaining']:.2f}\n"
    
 # Добавляем информацию о доступе к GPT-4
    if "can_access_gpt4" in balance_info:
        gpt4_status = "✅ Доступен" if balance_info['can_access_gpt4'] else "❌ Недоступен"
        message_text += f"\n• Доступ к GPT-4: {gpt4_status}\n"
    
 # Добавляем информацию о примечаниях или ошибках, если они есть
    if "subscription_error" in balance_info:
        message_text += f"\n⚠️ <b>Примечание:</b> {balance_info['subscription_error']}\n"
    
 # Добавляем дату и время проверки
    current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    message_text += f"\n<i>Информация актуальна на: {current_time}</i>"
    
    await processing_msg.edit_text(message_text, parse_mode='HTML')

async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработчик команды /stats для получения статистики использования бота"""
 # Получаем объект сообщения
    message_obj = get_effective_message(update)
    if message_obj is None:
        logger.error("None message_obj в stats_command")
        return
        
    user = update.effective_user
    
 # Только владелец бота может получать статистику
 # Проверяем по username и по числовому ID
    is_owner = False
    if user.username and OWNER_USERNAME and user.username.lower() == OWNER_USERNAME.lower():
        is_owner = True
    elif OWNER_ID and str(user.id) == str(OWNER_ID):
        is_owner = True
    
    if not is_owner:
        await message_obj.reply_text("❌ Эта команда доступна только владельцу бота.")
        return
    
 # Загружаем статистику
    stats = load_usage_stats()
    
 # Формируем сообщение со статистикой
    stats_message = generate_stats_message(stats)
    
    await safe_send_message(message_obj, stats_message, parse_mode='HTML')

def generate_stats_message(stats):
    """Генерирует сообщение со статистикой использования бота"""
    # Общее количество использований
    total_uses = sum(user_data.get("usage_count", 0) for user_data in stats.get("users", {}).values())
    
    # Количество пользователей
    total_users = len(stats.get("users", {}))
    
    # Количество чатов
    total_chats = len(stats.get("chats", {}))
    
    # Топ пользователей
    top_users = sorted(
        [(user_id, data.get("name", "Unknown"), data.get("usage_count", 0)) for user_id, data in stats.get("users", {}).items()],
        key=lambda x: x[2],
        reverse=True
    )[:5]  # Топ 5 пользователей
    
    # Топ чатов
    top_chats = sorted(
        [(chat_id, data.get("name", "Unknown"), data.get("usage_count", 0)) for chat_id, data in stats.get("chats", {}).items()],
        key=lambda x: x[2],
        reverse=True
    )[:5]  # Топ 5 чатов
    
    # Статистика по дням
    daily_stats = stats.get("daily_usage", {})
    recent_days = sorted(list(daily_stats.keys()), reverse=True)[:7]  # Последние 7 дней
    
    # Формируем сообщение (HTML с экранированием пользовательских имён)
    message = (
        "📊 <b>Общая статистика</b>\n"
        f"- Всего использований: {total_uses}\n"
        f"- Всего пользователей: {total_users}\n"
        f"- Всего чатов: {total_chats}\n\n"
        
        "👤 <b>Топ пользователей</b>\n"
    )
    
    for i, (user_id, name, count) in enumerate(top_users):
        message += f"{i+1}. {html.escape(str(name))}: {count} использований\n"
    
    message += "\n💬 <b>Топ чатов</b>\n"
    
    for i, (chat_id, name, count) in enumerate(top_chats):
        message += f"{i+1}. {html.escape(str(name))}: {count} использований\n"
    
    message += "\n📅 <b>Статистика по дням</b>\n"
    
    for day in recent_days:
        message += f"- {html.escape(str(day))}: {daily_stats.get(day, 0)} использований\n"
    
    return message

async def send_daily_stats(context: ContextTypes.DEFAULT_TYPE):
    """Отправляет ежедневную статистику владельцу бота"""
    try:
        stats = load_usage_stats()
        message = generate_stats_message(stats)
        
        # Поиск ID чата владельца
        owner_chat = None
        for chat_id, chat_data in stats.get("chats", {}).items():
            # Предполагаем, что у владельца есть личный чат с ботом
            if not chat_id.startswith("-"):  # Не групповой чат
                try:
                    chat = await context.bot.get_chat(int(chat_id))
                    is_owner_username = bool(OWNER_USERNAME and chat.username and chat.username.lower() == OWNER_USERNAME.lower())
                    is_owner_id = bool(OWNER_ID and str(chat.id) == str(OWNER_ID))
                    if chat.type == ChatType.PRIVATE and (is_owner_username or is_owner_id):
                        owner_chat = chat.id
                        break
                except Exception as e:
                    logger.error(f"Ошибка при получении информации о чате: {_tg_why(e)}")
        
        if owner_chat:
            daily_text = f"📊 <b>Ежедневная статистика использования бота</b>\n\n{message}"
            try:
                await context.bot.send_message(
                    chat_id=owner_chat,
                    text=daily_text,
                    parse_mode='HTML'
                )
            except BadRequest as e:
                err_low = str(e).lower()
                if any(m in err_low for m in _PARSE_ERR_MARKERS):
                    logger.warning(f"Сбой разметки HTML в ежедневной статистике ({_tg_why(e)}) — отправляю без разметки")
                    await context.bot.send_message(chat_id=owner_chat, text=_strip_markup(daily_text, 'HTML'))
                else:
                    raise
        else:
            logger.error("Не удалось найти чат владельца для отправки статистики")
    except Exception as e:
        logger.error(f"Ошибка при отправке ежедневной статистики: {_tg_why(e)}")

async def handle_alternative_commands(update: Update, context: ContextTypes.DEFAULT_TYPE, message_text: str, is_business: bool = False) -> bool:
    """Обработчик альтернативных команд с префиксом ">"""
    if not message_text.startswith(">"):
        return False
    
 # Используем нашу функцию для получения объекта сообщения
    message = get_effective_message(update)
    if message is None:
        logger.error("Не удалось получить объект сообщения в handle_alternative_commands")
        return False
        
    chat_type = message.chat.type if hasattr(message, 'chat') else 'unknown'
    
 # Извлекаем команду без префикса ">" и любые аргументы
    parts = message_text[1:].split()
    if not parts:  # сообщение из одного «>» — раньше IndexError
        return False
    command = parts[0].lower()
    args = parts[1:] if len(parts) > 1 else []
    
 # Сохраняем аргументы в контексте, как это делает стандартный обработчик команд
    context.args = args
    
 # Словарь соответствия альтернативных команд стандартным обработчикам
    command_handlers = {
 # Стандартные команды
        "start": start_command,
        "help": help_command,
        "settings": settings_command,
        "languages": settings_langs_command,
        "settings_langs_ru_en": settings_langs_ru_en_command,
        "settings_langs_ru_id": settings_langs_ru_id_command,
        "settings_langs_en_id": settings_langs_en_id_command,
        "settings_langs_ru_th": settings_langs_ru_th_command,
        "settings_langs_en_th": settings_langs_en_th_command,
        "settings_langs_id_th": settings_langs_id_th_command,
        "mode": settings_mode_command,
        "settings_mode": settings_mode_command,
        "settings_mode_translate": settings_mode_translate_command,
        "settings_mode_summarize": settings_mode_summarize_command,
        "settings_mode_both": settings_mode_both_command,
        "settings_mode_perevod": settings_mode_perevod_command,
        "settings_mode_sammarajz": settings_mode_sammarajz_command, 
        "settings_mode_bof": settings_mode_bof_command,
        "tts": settings_tts_command,
        "tts_on": tts_on_command,
        "tts_off": tts_off_command,
        "text": settings_text_command,
        "text_on": text_on_command,
        "text_off": text_off_command,
        "stats": stats_command,
        
 # Добавляем сокращенные версии команд для удобства
        "ru_en": settings_langs_ru_en_command,
        "ru_id": settings_langs_ru_id_command,
        "en_id": settings_langs_en_id_command,
        "ru_th": settings_langs_ru_th_command,
        "en_th": settings_langs_en_th_command,
        "id_th": settings_langs_id_th_command,
        "translate": settings_mode_translate_command,
        "summarize": settings_mode_summarize_command,
        "both": settings_mode_both_command,
        "perevod": settings_mode_perevod_command,
        "sammarajz": settings_mode_sammarajz_command,
        "bof": settings_mode_bof_command
    }
    
 # Проверяем, есть ли такая команда в словаре
    if command in command_handlers:
 # текст сообщений в лог не пишем (на «>» начинаются и цитаты клиентов в бизнес-чате) —
 # только известная команда и число аргументов
        logger.info(f"🔍 Обнаружена альтернативная команда: >{command}, аргументов: {len(args)}, {chat_type} чат")
        try:
 # Выполняем соответствующую команду
            await command_handlers[command](update, context)
            return True
        except Exception as e:
            logger.error(f"❌ Ошибка при обработке альтернативной команды '{command}': {str(e)}", exc_info=True)
            
 # Безопасная отправка ошибки с проверкой на None
            error_text = f"😔 Произошла ошибка при выполнении команды '{command}'"
            if message is not None:
                try:
                    await message.reply_text(error_text)
                except Exception as reply_error:
                    logger.error(f"Не удалось отправить сообщение об ошибке: {str(reply_error)}", exc_info=True)
            return True
    
    return False

# === ПЕРЕВОД ТЕКСТОВЫХ СООБЩЕНИЙ (опциональная фича, флаг chat_settings.text_translate) ===
import translation_once
_chat_text_locks = {}  # chat_id (int) -> asyncio.Lock — по одному переводу на чат за раз
# Регулярка для определения "это уже наш предыдущий перевод" — строка начинается с флага.
# Объединение Regional Indicator Symbols (U+1F1E6-U+1F1FF) — все флаги стран — + наши маркеры.
_FLAG_LINE_RE = re.compile(r'(^|\n)\s*([\U0001F1E6-\U0001F1FF]{2}|🌐|📝)\s')




def _get_chat_text_lock(chat_id):
    """Возвращает asyncio.Lock для конкретного чата. Один перевод за раз на чат —
    при бурсте сообщений их обрабатываем последовательно (не дёргаем OpenAI параллельно).
    Между разными чатами параллелизм сохраняется."""
    cid = int(chat_id)
    if cid not in _chat_text_locks:
        _chat_text_locks[cid] = asyncio.Lock()
    return _chat_text_locks[cid]


def _custom_units(text):
    return len(text.encode('utf-16-le')) // 2


def _custom_distinct(source, candidate, markers=False):
    """Compare only. Never normalize the source spans or the delivered characters."""
    import unicodedata
    if not isinstance(candidate, str):
        return False
    def comparable(value):
        fmt = globals().get('tg_format')
        if fmt is not None:
            value = fmt.strip_plain(value)
        if markers:
            value = re.sub(r'⟦TGE[0-9]+⟧', '', value)
        value = ''.join(c for c in value if unicodedata.category(c) != 'Cf')
        return ' '.join(unicodedata.normalize('NFC', value).casefold().split())
    target = comparable(candidate)
    return (any(c.isalnum() for c in target) and target != comparable(source)
            and not re.search(r'(?:[⟦\[]\s*TGE|TGE\s*[0-9]+\s*[⟧\]])', target, re.I))


def _custom_edges(text, spans):
    """Check joins at existing Telegram UTF-16 boundaries only. Never rewrite a symbol."""
    import unicodedata

    custom_spans = [e for e in spans if getattr(e, 'type', None) == telegram.MessageEntity.CUSTOM_EMOJI]
    starts = {e.offset for e in custom_spans}
    ends = {e.offset + e.length for e in custom_spans}
    boundaries = starts | ends
    if not boundaries:
        return
    offset = regional = 0
    paired_run = False
    for pos, char in enumerate(text):
        flag = '\U0001f1e6' <= char <= '\U0001f1ff'
        if not flag:
            if paired_run and regional % 2:
                raise ValueError('incomplete adjacent flag')
            regional = 0
            paired_run = False
        if offset in boundaries:
            boundaries.remove(offset)
            prev = text[pos-1] if pos else ''
            if (prev == '\u200d' or '\U000e0020' <= prev < '\U000e007f'
                    or char in ('\u200d', '\u200c', '\uff9e', '\uff9f')
                    or unicodedata.category(char).startswith('M')
                    or '\U0001f3fb' <= char <= '\U0001f3ff'
                    or '\U000e0020' <= char <= '\U000e007f'):
                raise ValueError('joined custom emoji')
 # A complete adjacent flag is fine. Never borrow a regional
 # indicator from either side of the protected entity.
            if flag and regional:
                if regional % 2:
                    raise ValueError('split flag')
                paired_run = True
            if offset in starts and offset not in ends and prev:
                base = text[pos-2] if pos >= 2 else ''
                if (unicodedata.category(prev).startswith('M') and (not base or base.isspace())
                        or prev == '\U000e007f' and not '\U000e0020' <= base < '\U000e007f'):
                    raise ValueError('loose emoji mark')
                if ('\ufe00' <= prev <= '\ufe0f' or '\U000e0100' <= prev <= '\U000e01ef'
                        or '\U0001f3fb' <= prev <= '\U0001f3ff'):
 # Do not mistake a complete neighbouring emoji for a loose modifier.
                    emoji_base = ('\U0001f000' <= base <= '\U0001faff'
                                  or (base and unicodedata.category(base).startswith('S')))
                    if ('\U0001f3fb' <= base <= '\U0001f3ff'
                            or (not emoji_base and (not base or base.isspace()
                                or unicodedata.category(base)[0] in 'CM'
                                or '\U0001f3fb' <= prev <= '\U0001f3ff'
                                or (base.isascii() and base not in '#*0123456789')))):
                        raise ValueError('loose emoji modifier')
        regional += int(flag)
        offset += 2 if ord(char) > 65535 else 1
    if offset in boundaries:
        boundaries.remove(offset)
        if text.endswith('\u200d') or '\U000e0020' <= text[-1] < '\U000e007f':
            raise ValueError('unfinished custom emoji')
    if boundaries or (paired_run and regional % 2):
        raise ValueError('invalid emoji boundary')


def _custom_protect(raw, entities):
    """Use only the original entity spans. No pack identifiers in the translation request."""
    custom = [e for e in entities if e.type == telegram.MessageEntity.CUSTOM_EMOJI]
    if not custom:
        return raw.strip(), ()
    if re.search(r'⟦\s*TGE|TGE\s*[0-9]+\s*⟧', raw, re.I):
        raise ValueError('reserved marker')
    encoded = raw.encode('utf-16-le')
    last = 0
    parts, records = [], []
    for e in sorted(custom, key=lambda x: x.offset):
        if (type(e.offset) is not int or type(e.length) is not int or e.length <= 0
                or not isinstance(e.custom_emoji_id, str)
                or not re.fullmatch(r'[1-9][0-9]{0,19}', e.custom_emoji_id)):
            raise ValueError('invalid emoji metadata')
        start, end = 2*e.offset, 2*(e.offset + e.length)
        if start < last or end > len(encoded):
            raise ValueError('invalid emoji position')
        symbol = encoded[start:end].decode('utf-16-le')
        if not symbol.strip():
            raise ValueError('empty emoji')
        parts.append(encoded[last:start].decode('utf-16-le'))
        parts.append(f'⟦TGE{len(records)}⟧')
        records.append((symbol, e.custom_emoji_id))
        last = end
    parts.append(encoded[last:].decode('utf-16-le'))
    _custom_edges(raw, custom)
    return ''.join(parts).strip(), tuple(records)


def _custom_blocks(translations, records):
    """Restore one occurrence per source span per target before sending anything."""
    lines = []
    for lang, value in translations.items():
        if not isinstance(value, str) or not value.strip() or lang not in LANG_EMOJIS:
            raise ValueError('empty target')
        prose = re.sub(r'⟦TGE[0-9]+⟧', '', value)
        if (not re.search(r'[^\W\d_]', prose, re.UNICODE)
                or re.search(r'⟦\s*TGE|TGE\s*[0-9]+\s*⟧', prose, re.I)):
            raise ValueError('invalid target')
        renderer = globals().get('_tg_render_entities')
        if renderer is not None:
            prefix = LANG_EMOJIS[lang] + ' '
            body, ent_list = renderer(value, records)
            body_prose = re.sub(r'⟦TGE[0-9]+⟧', '', body)
            if not re.search(r'[^\W\d_]', body_prose, re.UNICODE):
                raise ValueError('invalid target')
            p_len = _custom_units(prefix)
            shifted = []
            for e in ent_list:
                kw = {'type': e.type, 'offset': e.offset + p_len, 'length': e.length}
                if getattr(e, 'custom_emoji_id', None) is not None:
                    kw['custom_emoji_id'] = e.custom_emoji_id
                if getattr(e, 'url', None) is not None:
                    kw['url'] = e.url
                if getattr(e, 'language', None):
                    kw['language'] = e.language
                shifted.append(telegram.MessageEntity(**kw))
            restored = prefix + body
            _custom_edges(restored, shifted)
            lines.append((restored, shifted))
            continue
        prefix = LANG_EMOJIS[lang] + ' '
        parts = [prefix]
        seen = set()
        entities = []
        last, offset = 0, _custom_units(prefix)
        for marker in re.finditer(r'⟦TGE([0-9]+)⟧', value):
            index = int(marker[1])
            if index >= len(records) or index in seen or marker[0] != f'⟦TGE{index}⟧':
                raise ValueError('unexpected marker')
            preceding = value[last:marker.start()]
            if '⟦TGE' in preceding:
                raise ValueError('malformed marker')
            seen.add(index)
            offset += _custom_units(preceding)
            symbol, ident = records[index]
            entities.append(telegram.MessageEntity(type=telegram.MessageEntity.CUSTOM_EMOJI,
                             offset=offset, length=_custom_units(symbol), custom_emoji_id=ident))
            parts.extend((preceding, symbol))
            offset += _custom_units(symbol)
            last = marker.end()
        if '⟦TGE' in value[last:] or len(seen) != len(records):
            raise ValueError('missing marker')
        parts.append(value[last:])
        restored = ''.join(parts)
        _custom_edges(restored, entities)
        lines.append((restored, entities))
    return lines


def _custom_payload(lines, raw=None, original=()):
    text = '' if raw is None else raw + '\n\n'
    entities = list(original) if raw is not None else []
    sep = '\n\n' if any('\n' in line for line, _ in lines) else '\n'
    for i, (line, custom) in enumerate(lines):
        if i:
            text += sep
        base = _custom_units(text)
        for e in custom:
            kw = {'type': e.type, 'offset': base + e.offset, 'length': e.length}
            if getattr(e, 'custom_emoji_id', None) is not None:
                kw['custom_emoji_id'] = e.custom_emoji_id
            if getattr(e, 'url', None) is not None:
                kw['url'] = e.url
            if getattr(e, 'language', None):
                kw['language'] = e.language
            entities.append(telegram.MessageEntity(**kw))
        text += line
    return text, entities


def _custom_split(value, entities):
    """Keep contiguous UTF-16 ranges. Never split inside an entity or a Unicode emoji."""
    if _custom_units(value) <= 4096:
        return [(value, entities)]
 # Reserve the anti-loop prefix of continuation messages. Split only before
 # a known starter, never inside a protected entity or an emoji sequence.
    import unicodedata
    def safe(i):
        c, prev = value[i], value[i-1]
        if unicodedata.category(prev) == 'Cf' or unicodedata.combining(prev) == 9:
            return False
        if not c.isalpha():
            return False
        return unicodedata.name(c, '').startswith(('LATIN ', 'CYRILLIC ', 'THAI ',
            'CJK UNIFIED IDEOGRAPH-', 'ARABIC LETTER ', 'GREEK ', 'HIRAGANA LETTER ', 'KATAKANA LETTER '))
    limit = 4096 - _custom_units('🌐 ')
    chunks = []
    start = offset = cut = points = 0
    for pos, char in enumerate(value):
        if (pos > start and safe(pos)
                and not any(e.offset < points < e.offset + e.length for e in entities)):
            cut = pos
        step = 2 if ord(char) > 65535 else 1
        if points + step - offset > limit:
            if cut <= start:
                raise ValueError('no safe boundary')
            part = value[start:cut]
            chunks.append((part, offset))
            offset += _custom_units(part)
            start = cut
            if points + step - offset > limit:
                raise ValueError('no safe boundary')
        points += step
    chunks.append((value[start:], offset))
    result = []
    for text, begin in chunks:
        finish = begin + _custom_units(text)
        subset = []
        for e in entities:
            if begin <= e.offset and e.offset + e.length <= finish:
                kw = {'type': e.type, 'offset': e.offset - begin, 'length': e.length}
                if getattr(e, 'custom_emoji_id', None) is not None:
                    kw['custom_emoji_id'] = e.custom_emoji_id
                if getattr(e, 'url', None) is not None:
                    kw['url'] = e.url
                if getattr(e, 'language', None):
                    kw['language'] = e.language
                subset.append(telegram.MessageEntity(**kw))
        result.append((text, subset))
    if sum(len(items) for _, items in result) != len(entities):
        raise ValueError('incomplete spans')
    return result


def _custom_continuations(value, entities):
    chunks = _custom_split(value, entities)
    if len(chunks) == 1:
        return chunks
    prefix = '🌐 '
    out = [chunks[0]]
    for text, spans in chunks[1:]:
        moved = []
        for e in spans:
            kw = {'type': e.type, 'offset': _custom_units(prefix) + e.offset, 'length': e.length}
            if getattr(e, 'custom_emoji_id', None) is not None:
                kw['custom_emoji_id'] = e.custom_emoji_id
            if getattr(e, 'url', None) is not None:
                kw['url'] = e.url
            if getattr(e, 'language', None):
                kw['language'] = e.language
            moved.append(telegram.MessageEntity(**kw))
        out.append((prefix + text, moved))
    return out


def _custom_topic(message):
    """Keep an incoming topic on every part. Never infer a different destination."""
    thread = getattr(message, 'message_thread_id', None)
    if (type(message.chat.id) is not int or not message.chat.id
            or type(message.message_id) is not int or message.message_id <= 0
            or (thread is not None and (type(thread) is not int or thread <= 0))):
        raise ValueError('invalid route')
    if getattr(message, 'is_topic_message', False):
        if thread is None:
            raise ValueError('unknown topic')
        return {'message_thread_id': thread}
    return {}


_TEXT_ENTITY_ERR_MARKERS = (
    *_PARSE_ERR_MARKERS,
    'entity_bounds_invalid',
    'entities_too_long',
    'wrong entity',
    'user_id_invalid',
)
_TEXT_EDIT_REFUSALS = (
    "message can't be edited",
    'message is too long',
    'message to edit not found',
    'message_id_invalid',
    'message_edit_time_expired',
    'chat_admin_required',
    'not enough rights',
    'bot_access_forbidden',
    'business_bot_missing',
)
_HARD_PEER_REVOKED_MARKERS = (
    'business_peer_invalid',
    'business_connection_invalid',
    'business_connection_not_allowed',
    'chat_write_forbidden',
    'user_is_blocked',
)
_SOFT_PEER_REVOKED_MARKERS = (
    *_HARD_PEER_REVOKED_MARKERS,
    'business_bot_missing',
    'bot_business_missing',
    'bot_access_forbidden',
)


def _is_forbidden_exc(exc) -> bool:
    forb = getattr(getattr(telegram, 'error', None), 'Forbidden', None)
    return isinstance(forb, type) and issubclass(forb, BaseException) and isinstance(exc, forb)


def _is_hard_peer_revoked(exc) -> bool:
    """Deterministic 400/403 proving neither edit nor send can write to this peer (0 mutation)."""
    if _is_forbidden_exc(exc):
        return True
    if not isinstance(exc, BadRequest):
        return False
    try:
        why = str(exc).casefold()
        if 'not modified' in why:
            return False
        return any(s in why for s in _HARD_PEER_REVOKED_MARKERS)
    except Exception:
        return False


def _is_peer_revoked(exc) -> bool:
    """Deterministic 400/403 peer/bot-permission refusal on initial send/placeholder (0 mutation)."""
    if _is_hard_peer_revoked(exc):
        return True
    if not isinstance(exc, BadRequest):
        return False
    try:
        why = str(exc).casefold()
        if 'not modified' in why:
            return False
        return any(s in why for s in _SOFT_PEER_REVOKED_MARKERS)
    except Exception:
        return False


def _can_edit_source_message(message, is_business: bool, is_caption: bool) -> bool:
    """Only outgoing non-caption, non-forwarded, non-inline business messages can be edited in place."""
    from_user = getattr(message, 'from_user', None)
    return bool(
        not is_caption
        and is_business
        and from_user
        and OWNER_ID
        and str(from_user.id) == str(OWNER_ID)
        and getattr(message, 'forward_origin', None) is None
        and getattr(message, 'forward_date', None) is None
        and getattr(message, 'via_bot', None) is None
    )


def _text_edit_denial(exc) -> bool:
    """Explicit Telegram refusals proving editMessageText made zero mutation."""
    if not isinstance(exc, BadRequest):
        return False
    try:
        why = str(exc).casefold()
        if 'not modified' in why:
            return False
        return any(s in why for s in _TEXT_EDIT_REFUSALS)
    except Exception:
        return False


def _text_entity_denial(exc) -> bool:
    """Explicit Telegram BadRequest rejecting input entities before mutation."""
    if not isinstance(exc, BadRequest):
        return False
    try:
        why = str(exc).casefold()
        if 'not modified' in why:
            return False
        return any(s in why for s in _TEXT_ENTITY_ERR_MARKERS)
    except Exception:
        return False


def _retry_after_seconds(exc) -> float:
    raw_wait = getattr(exc, 'retry_after', 0) or 0
    return float(raw_wait.total_seconds() if hasattr(raw_wait, 'total_seconds') else raw_wait)


def _entity_key(entities):
    return [e.to_dict() if hasattr(e, 'to_dict') else repr(e) for e in (entities or ())]


async def _edit_text_message(
    bot,
    *,
    chat_id,
    message_id,
    business_connection_id,
    new_text: str,
    new_entities,
    fallback_entities=None,
    allow_plain_fallback: bool = True,
):
    """Idempotent edit_message_text with bounded retry and entity fallback."""
    cur_entities = list(new_entities or ())
    fallbacks = []
    if allow_plain_fallback:
        if fallback_entities is not None:
            fb = list(fallback_entities)
            if _entity_key(fb) != _entity_key(cur_entities):
                fallbacks.append(fb)
        if cur_entities and (not fallbacks or fallbacks[-1]):
            fallbacks.append([])
    net_retries = 0
    while True:
        extra = dict(entities=cur_entities, parse_mode=None) if cur_entities else {}
        try:
            response = await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                business_connection_id=business_connection_id,
                text=new_text,
                **extra,
            )
            return response, cur_entities
        except BadRequest as exc:
            if allow_plain_fallback and _text_entity_denial(exc) and fallbacks:
                cur_entities = fallbacks.pop(0)
                logger.warning(
                    f'[text-translate] разметка в правке не принята ({_tg_why(exc)}) — повтор entities={len(cur_entities)}'
                )
                continue
            raise
        except telegram.error.RetryAfter as ra:
            wait_s = _retry_after_seconds(ra)
            if net_retries >= 2 or not (0 < wait_s <= 5.0):
                raise
            net_retries += 1
            logger.warning(f'[tg-net] edit_text: {_tg_why(ra)} — повтор {net_retries + 1}/3')
            await asyncio.sleep(wait_s)
        except NetworkError as ne:
            if _is_forbidden_exc(ne) or net_retries >= 2:
                raise
            net_retries += 1
            logger.warning(f'[tg-net] edit_text: {_tg_why(ne)} — повтор {net_retries + 1}/3')
            await asyncio.sleep(1.5 * net_retries)


async def _send_text_reply_part(
    bot,
    *,
    chat_id,
    text: str,
    reply_to_message_id,
    business_connection_id,
    topic_kw: dict,
    part_entities,
    allow_plain_fallback: bool = True,
):
    """Single-attempt send_message on NetworkError; retries only entity BadRequest or RetryAfter <= 5s."""
    cur_entities = list(part_entities or ())
    plain_done = False
    ra_retries = 0
    while True:
        extra = dict(entities=cur_entities, parse_mode=None) if cur_entities else {}
        try:
            response = await bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_to_message_id=reply_to_message_id,
                allow_sending_without_reply=False,
                business_connection_id=business_connection_id,
                **topic_kw,
                **extra,
            )
            return response, cur_entities
        except BadRequest as exc:
            if allow_plain_fallback and not plain_done and cur_entities and _text_entity_denial(exc):
                plain_done = True
                cur_entities = []
                logger.warning(
                    f'[text-translate] разметка в ответе не принята ({_tg_why(exc)}) — повтор без entities'
                )
                continue
            raise
        except telegram.error.RetryAfter as ra:
            wait_s = _retry_after_seconds(ra)
            if ra_retries >= 2 or not (0 < wait_s <= 5.0):
                raise
            ra_retries += 1
            logger.warning(f'[tg-net] reply_text: {_tg_why(ra)} — повтор {ra_retries + 1}/3')
            await asyncio.sleep(wait_s)


def _custom_confirm(response, message, value, entities, edited):
    """Check returned entity type, id and UTF-16 position, without new Telegram I/O."""
    try:
        route = getattr(message, 'message_thread_id', None)
        actual_route = getattr(response, 'message_thread_id', None)
        if getattr(message, 'is_topic_message', False):
            route_ok = (
                type(route) is int and route > 0
                and ((type(actual_route) is int and actual_route == route)
                     or (edited and actual_route is None))
            )
        else:
            route_ok = (
                (type(actual_route) is type(route) and actual_route == route)
                or (edited and actual_route is None and type(route) is int and route > 0)
                or (not edited and route is None
                    and getattr(message.chat, 'type', None) in ('group', 'supergroup')
                    and type(actual_route) is int and actual_route == message.message_id)
            )
        if (type(response.message_id) is not int or response.message_id <= 0 or
                not route_ok or
                type(response.chat.id) is not int or
                response.chat.id != message.chat.id or response.text != value or
                (getattr(response, 'business_connection_id', None) or None)
                != (getattr(message, 'business_connection_id', None) or None)):
            return False
        if edited:
            if response.message_id != message.message_id:
                return False
            # An edit of a reply must not acquire an unexpected/different parent;
            # Telegram Bot API may omit nested reply_to_message in editMessageText responses.
            before = getattr(message, 'reply_to_message', None)
            after = getattr(response, 'reply_to_message', None)
            if before is None and after is not None:
                return False
            if after is not None and (
                    before is None
                    or type(after.message_id) is not int or type(after.chat.id) is not int
                    or after.message_id != before.message_id or after.chat.id != before.chat.id
                    or getattr(after, 'message_thread_id', None) not in (None, getattr(before, 'message_thread_id', None))
                    or getattr(after, 'business_connection_id', None) not in (
                        None, getattr(before, 'business_connection_id', None),
                        getattr(message, 'business_connection_id', None))):
                return False
        elif (response.message_id == message.message_id or
              type(response.reply_to_message.message_id) is not int or type(response.reply_to_message.chat.id) is not int or
              response.reply_to_message.message_id != message.message_id or
              response.reply_to_message.chat.id != message.chat.id or
              getattr(response.reply_to_message, 'business_connection_id', None) not in
                  (None, getattr(message, 'business_connection_id', None)) or
              getattr(response.reply_to_message, 'message_thread_id', None) not in (None, route)):
            return False
        # PTB's MessageEntity equality does not check all optional attributes.
        actual = [e.to_dict() for e in (response.entities or ()) if e.type == telegram.MessageEntity.CUSTOM_EMOJI]
        for expected in entities:
            if expected.type == telegram.MessageEntity.CUSTOM_EMOJI:
                actual.remove(expected.to_dict())
        return not actual
    except Exception:
        return False


async def _custom_deliver(context, message, raw, original, translations, records, edit, _report=None):
    """No truncation, entity-free retry or extra message after an ambiguous return."""
    lines = _custom_blocks(translations, records)
    if not lines:
        return False
    value, entities = _custom_payload(lines, raw if edit else None, original)
 # When the original is already long, keep it intact and use the standard quoted reply.
    if edit and _custom_units(value) > 4096:
        edit = False
        value, entities = _custom_payload(lines)
    blocks = [(value, entities)]
    if not edit and _custom_units(value) > 4096:
        blocks = [part for line, spans in lines for part in _custom_continuations(line, spans)]
    if any(_custom_units(v) > 4096 for v, _ in blocks):
        logger.error('[text-translate] custom emoji target too long, no send')
        return False
    business = getattr(message, 'business_connection_id', None)
    seen = set()
    if edit:
        value, entities = blocks[0]
        try:
            response, sent_entities = await _edit_text_message(
                context.bot,
                chat_id=message.chat.id,
                message_id=message.message_id,
                business_connection_id=business,
                new_text=value,
                new_entities=entities,
                allow_plain_fallback=False,
            )
        except Exception as exc:
            if _is_hard_peer_revoked(exc):
                if isinstance(_report, dict):
                    _report['peer_revoked'] = True
                logger.warning(f'[text-translate] чат недоступен для ответа ({_tg_why(exc)}) — пропуск')
                return False
            if not _text_edit_denial(exc):
                logger.error(f'[text-translate] custom emoji unconfirmed, accepted=0 parts={len(blocks)} ({_tg_why(exc)})')
                return False
            logger.warning(f'[text-translate] правка с эмодзи отклонена ({_tg_why(exc)}) — отправляю ответом')
            edit = False
            value, entities = _custom_payload(lines)
            blocks = [(value, entities)]
            if _custom_units(value) > 4096:
                blocks = [part for line, spans in lines for part in _custom_continuations(line, spans)]
            if any(_custom_units(v) > 4096 for v, _ in blocks):
                logger.error('[text-translate] custom emoji target too long, no send')
                return False
        else:
            if not _custom_confirm(response, message, value, sent_entities, True):
                logger.error(f'[text-translate] custom emoji mismatch, accepted=0 parts={len(blocks)}')
                return False
            seen.add(response.message_id)
    if not edit:
        topic_kw = _custom_topic(message)
        for index, (value, entities) in enumerate(blocks):
            try:
                response, sent_entities = await _send_text_reply_part(
                    context.bot,
                    chat_id=message.chat.id,
                    text=value,
                    reply_to_message_id=message.message_id,
                    business_connection_id=business,
                    topic_kw=topic_kw,
                    part_entities=entities,
                    allow_plain_fallback=False,
                )
            except Exception as exc:
                if index == 0 and len(seen) == 0 and _is_peer_revoked(exc):
                    if isinstance(_report, dict):
                        _report['peer_revoked'] = True
                    logger.warning(f'[text-translate] чат недоступен для ответа ({_tg_why(exc)}) — пропуск')
                    return False
                logger.error(f'[text-translate] custom emoji unconfirmed, accepted={index} parts={len(blocks)} ({_tg_why(exc)})')
                return False
            if (not _custom_confirm(response, message, value, sent_entities, False)
                    or response.message_id in seen):
                logger.error(f'[text-translate] custom emoji mismatch, accepted={index} parts={len(blocks)}')
                return False
            seen.add(response.message_id)
    logger.info(f'[text-translate] custom emoji verified targets={len(lines)} parts={len(blocks)} edit={int(edit)}')
    return True


async def handle_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE,
                              message, is_business: bool,
                              source_text: str = None, is_caption: bool = False) -> None:
    """Перевод текстовых сообщений (или подписей к media). Активен только если в чате
    установлен флаг text_translate=True.

    source_text:  явный текст (для подписей под картинками/документами; для обычного
                  текстового сообщения берётся из message.text)
    is_caption:   True для подписи — отключает edit-path (нельзя редактировать caption
                  как text; в media сообщениях у нас всегда reply)."""
    raw = source_text if source_text is not None else (message.text or '')
    text = raw.strip()
    if not text:
        return

 # Команды (/, >, #) — не переводим
    if text.startswith(('/', '>', '#')):
        return

 # Сообщения которые сами выглядят как наш перевод — не переводим (анти-петля)
    if text.startswith('🌐') or text.startswith('📝'):
        return
 # Любая строка начинается с флага страны — это наш предыдущий вывод; не повторяем
    if _FLAG_LINE_RE.search(text):
        return

 # В тексте должно быть минимум 2 буквы любого алфавита — иначе нечего переводить
 # (одиночные эмодзи, ")", "+1", "...", чистая пунктуация — пропускаем)
    if len(re.findall(r'[^\W\d_]', text, re.UNICODE)) < 2:
        return

    chat_id_str = str(message.chat.id)
    settings_all = load_chat_settings()
    chat_settings = settings_all.get(chat_id_str, DEFAULT_CHAT_SETTINGS)

 # Флаг должен быть включён в этом чате
    if not chat_settings.get("text_translate", False):
        return

 # Симметрично с голосовым workflow: переводим ВСЕ сообщения (свои и чужие).

    original_entities = (getattr(message, 'caption_entities' if is_caption else 'entities', None) or ())
    try:
        _custom_topic(message)
        protected, custom = _custom_protect(raw, original_entities)
        if raw != getattr(message, 'caption' if is_caption else 'text', None):
            raise ValueError('source differs')
    except (AttributeError, ValueError, TypeError, UnicodeError):
        logger.error('[text-translate] invalid custom emoji spans, no send')
        return

 # язык определяет LLM перевода (auto), а не эвристика по буквам и стоп-словам — индонезийский без
 # двух слов из списка уходил как «English»: промпт «переведи английский текст», в ответе эхо оригинала с 🇮🇩.
 # Модель переводит на все включённые языки, кроме языка оригинала (его она называет сама).
    source_lang = gpt_source = 'auto'
    target_languages = list(chat_settings.get("enabled_languages", ["ru", "en"]))
    if not target_languages:
        return

    claim = await translation_once.begin(message, is_business, logger)
    if claim is None:
        return
    logger.info(
        f"📝 [text-translate] chat={chat_id_str} biz={is_business} caption={is_caption} "
        f"source={source_lang}→gpt_mode={gpt_source} targets={target_languages} "
        f"text_len={len(text)}"  # текст собеседника в лог не пишем
    )

 # Per-chat lock: один GPT-вызов на чат одновременно (избегаем гонок при бурсте)
    lock = _get_chat_text_lock(message.chat.id)
    async with lock:
        try:
 # emojis=False — как прежний known-промпт: вид переводов текстов не меняется
            def usable(lang, value):
 # Apply the same source comparison and UTF-16/entity checks as final delivery.
                if not _custom_distinct(protected if custom else text, value, bool(custom)):
                    return False
                if custom:
                    try:
                        _custom_blocks({lang: value}, custom)
                    except (ValueError, TypeError, OverflowError):
                        return False
                return True
            report = {'usable': usable}
            translations, detected = await translate_with_gpt(protected, gpt_source, target_languages,
                                                              return_detected=True, emojis=(not custom), _text_report=report)
            if not translations:
                needed = (set(target_languages) & {'ru', 'id', 'th', 'en'}) - {detected}
                if (not needed or report.get('all_echo')) and not report.get('reported'):
                    await translation_once.no_target(claim, detected, target_languages, report, logger)
                else:
                    level = logger.warning if report.get('reported') else logger.error
                    level(f"[text-translate] [text-receipt] edit=0 expected={len(needed)} "
                                 "rendered=0 ack=0 complete=0")
                return
            if custom:
                targets = set(target_languages) & {'ru', 'id', 'th', 'en'}
                targets.discard(detected)
                if (set(translations) != targets or
                        not all(_custom_distinct(protected, v, True) for v in translations.values())):
                    level = logger.warning if report.get('reported') else logger.error
                    level('[text-translate] custom emoji incomplete target set, no send')
                    return
                edit = _can_edit_source_message(message, is_business, is_caption)
                custom_report = {}
                try:
                    if await _custom_deliver(context, message, raw, original_entities, translations, custom, edit, _report=custom_report):
                        await translation_once.verified(claim, logger, route='emoji')
                    elif custom_report.get('peer_revoked'):
                        await translation_once.skip_peer(claim, logger, 'peer_revoked')
                except Exception:
                    logger.error('[text-translate] custom emoji integrity not confirmed, no retry')
                return
 # Render canonical tg-format markdown into native Telegram entities (parse_mode=None).
            targets = set(target_languages) & {'ru', 'id', 'th', 'en'}
            targets.discard(detected)
            rendered_lines = []
            emitted = set()
            for lang, trans in translations.items():
                if lang in targets and _custom_distinct(text, trans):
                    prefix = f"{LANG_EMOJIS.get(lang, '🌐')} "
                    body_plain, body_ents = _tg_render_entities(trans)
                    if not body_plain or not _custom_distinct(text, body_plain):
                        continue
                    p_len = _custom_units(prefix)
                    shifted = []
                    for e in body_ents:
                        kw = {'type': e.type, 'offset': e.offset + p_len, 'length': e.length}
                        if getattr(e, 'url', None) is not None:
                            kw['url'] = e.url
                        if getattr(e, 'language', None):
                            kw['language'] = e.language
                        shifted.append(telegram.MessageEntity(**kw))
                    rendered_lines.append((prefix + body_plain, shifted))
                    emitted.add(lang)
            if not rendered_lines:
                if (not targets or report.get('all_echo')) and not report.get('reported'):
                    await translation_once.no_target(claim, detected, target_languages, report, logger)
                    return
                level = logger.warning if report.get('reported') else logger.error
                level(f"[text-translate] [text-receipt] edit=0 expected={len(targets)} "
                             "rendered=0 ack=0 complete=0")
                return
            translations_block, block_entities = _custom_payload(rendered_lines)
            complete = set(translations) == targets == emitted
            bcid = getattr(message, 'business_connection_id', None)
            edit = _can_edit_source_message(message, is_business, is_caption)
            raw_for_edit = raw if original_entities else text
            new_text, new_entities = _custom_payload(rendered_lines, raw_for_edit, original_entities)
            _, rendered_only_entities = _custom_payload(rendered_lines, raw_for_edit, ())
            if _custom_units(new_text) > 4096:
                edit = False
            parts = _custom_continuations(translations_block, block_entities)
            sent_entities = new_entities
            if edit:
                try:
                    response, sent_entities = await _edit_text_message(
                        context.bot,
                        chat_id=message.chat.id,
                        message_id=message.message_id,
                        business_connection_id=bcid,
                        new_text=new_text,
                        new_entities=new_entities,
                        fallback_entities=rendered_only_entities if original_entities else None,
                        allow_plain_fallback=True,
                    )
                except Exception as exc:
                    # An ambiguous write must never trigger a second message.
                    if _is_hard_peer_revoked(exc):
                        logger.warning(f'[text-translate] чат недоступен для ответа ({_tg_why(exc)}) — пропуск')
                        await translation_once.skip_peer(claim, logger, 'peer_revoked')
                        return
                    if not _text_edit_denial(exc):
                        logger.error(f'[text-translate] edit outcome unknown, no retry ({_tg_why(exc)})')
                        return
                    logger.warning(f'[text-translate] правка отклонена Telegram ({_tg_why(exc)}) — отправляю ответом')
                    edit = False
            if edit:
                valid = _custom_confirm(response, message, new_text, sent_entities, True)
            else:
                seen = set()
                topic_kw = _custom_topic(message)
                for value, part_entities in parts:
                    try:
                        response, sent_part_entities = await _send_text_reply_part(
                            context.bot,
                            chat_id=message.chat.id,
                            text=value,
                            reply_to_message_id=message.message_id,
                            business_connection_id=bcid,
                            topic_kw=topic_kw,
                            part_entities=part_entities,
                            allow_plain_fallback=True,
                        )
                    except Exception as exc:
                        if len(seen) == 0 and _is_peer_revoked(exc):
                            logger.warning(f'[text-translate] чат недоступен для ответа ({_tg_why(exc)}) — пропуск')
                            await translation_once.skip_peer(claim, logger, 'peer_revoked')
                            return
                        logger.error(f'[text-translate] reply outcome unknown, accepted={len(seen)} parts={len(parts)} ({_tg_why(exc)})')
                        return
                    if not _custom_confirm(response, message, value, sent_part_entities, False) or response.message_id in seen:
                        break
                    seen.add(response.message_id)
                valid = len(seen) == len(parts)
            accepted = complete and valid
            level = logger.info if accepted else (
                logger.warning if report.get('reported') and valid else logger.error)
            level(f"[text-translate] [text-receipt] edit={int(edit)} expected={len(targets)} "
                  f"rendered={len(emitted)} ack={int(valid)} complete={int(accepted)}")
            if accepted and await translation_once.verified(claim, logger, route='text'):
                action = 'EDIT моего сообщения' if edit else 'Отправлен REPLY с quote'
                logger.info(f"  [text-translate] {action} ({detected or '?'}→{','.join(translations)})")
        except Exception as e:
            logger.error(f'[text-translate] processing failed, review required, no resend ({_tg_why(e)})')


async def handle_business_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Универсальный обработчик для всех типов сообщений (обычных и бизнес)"""
 # Явный фильтр edited-вариантов: edit-event на сообщение которое бот уже отредактировал
 # может прилететь обратно и спровоцировать петлю. Безопаснее всего вообще не реагировать на edits.
    if (getattr(update, 'edited_message', None) is not None
            or getattr(update, 'edited_business_message', None) is not None
            or getattr(update, 'edited_channel_post', None) is not None):
        return

 # Определяем сообщение и тип
    if hasattr(update, 'business_message') and update.business_message:
        message = update.business_message
        is_business = True
    elif hasattr(update, 'message') and update.message:
        message = update.message
        is_business = False
    else:
        return

    chat_type = message.chat.type if hasattr(message, 'chat') else "unknown"

 # Альтернативные команды в приватных чатах (>help, >settings и т.д.)
    if hasattr(message, 'text') and message.text and chat_type == ChatType.PRIVATE:
        if await handle_alternative_commands(update, context, message.text, is_business=is_business):
            return

 # Определяем тип медиа
    media_type = None
    if message.voice:
        media_type = "voice"
    elif message.video_note:
        media_type = "video_note"
    elif message.video:
        media_type = "video"
    elif message.document and message.document.mime_type and message.document.mime_type.startswith('audio/'):
        media_type = "document"
    elif message.audio:
        media_type = "audio"

    if media_type:
        biz_tag = " (бизнес)" if is_business else ""
        logger.info(f"Получено {media_type} сообщение{biz_tag}. Тип чата: {chat_type}")
        await handle_voice(update, context, is_business=is_business, media_type=media_type)
    elif hasattr(message, 'text') and message.text:
 # Текстовое сообщение — переводим если флаг text_translate включён для чата
        await handle_text_message(update, context, message, is_business)
    elif hasattr(message, 'caption') and message.caption:
 # Картинка/документ/sticker с текстовой подписью — переводим подпись если флаг включён
 # (как text, но reply, не edit — caption — не текст, edit_message_text работать не будет)
        await handle_text_message(update, context, message, is_business, source_text=message.caption, is_caption=True)

def _get_voice_duration(message, media_type: str) -> int:
    """Извлекает длительность аудио из сообщения"""
    if media_type == "voice" and message.voice and hasattr(message.voice, 'duration'):
        return message.voice.duration
    if media_type == "audio" and message.audio and hasattr(message.audio, 'duration'):
        return message.audio.duration
    if media_type == "video_note" and message.video_note and hasattr(message.video_note, 'duration'):
        return message.video_note.duration
    if media_type == "video" and message.video and hasattr(message.video, 'duration'):
        return message.video.duration
    if media_type == "document":
        return 30
    return 0


def _adjust_mode_by_duration(mode: str, voice_duration: int) -> str:
    """Корректирует режим работы в зависимости от длительности аудио"""
    if voice_duration > 30 and mode == MODE_TRANSLATE:
        logger.info(f"Длинное сообщение ({voice_duration}с): добавлена саммаризация")
        return MODE_BOTH
    return mode


async def _tg_retry(make_call, what: str, attempts: int = 3):
    """Повтор вызова Bot API при сетевом сбое (TimedOut/NetworkError). 22.10.2026: путь до api.telegram.org
    временами рвётся — без повтора голосовое терялось (≈8%). BadRequest (в PTB — подкласс NetworkError, напр.
    «File is too big») не повторяем: это ответ Telegram, а не обрыв."""
    for i in range(attempts):
        try:
            return await make_call()
        except BadRequest:
            raise
        except NetworkError as e:
            if i == attempts - 1:
                raise
            logger.warning(f"[tg-net] {what}: {type(e).__name__} — повтор {i + 2}/{attempts}")
            await asyncio.sleep(1.5 * (i + 1))


# ── терпеливое получение файла ──────────────────────────────────────────
# 16–17.11 связь бота с api.telegram.org пропадала на 1–2 мин (опрос жил): get_file падал 3 раза за ~60 с и
# голосовое терялось (3 шт.), а связь возвращалась через 69/78/132 с. Теперь get_file повторяется по сходящейся
# лестнице в пределах TG_FILE_RETRY_BUDGET_S (по умолчанию 300 с от прихода сообщения в обработчик), скачиванию —
# не меньше 3 попыток. Остановка бота прерывает ожидание сразу. TG_FILE_RETRY_BUDGET_S=0 — поведение до 19.11.
_TG_LADDER_PAUSES = (2, 5, 10, 20, 30)   # дальше — по 30 с
_TG_LADDER_MAX_ATTEMPTS = 13             # жёсткий предел на случай быстрых отказов (Bad Gateway и т.п.): ~277 с
_TG_COST_GET_FILE = 40                   # худшая цена попытки get_file: connect 10 + read 20 + pool 10
_TG_COST_DOWNLOAD = 80                   # скачивание: connect 10 + read 60 + pool 10
_TG_DOWNLOAD_BUDGET_CAP = 120


def _tg_file_budget() -> float:
    raw = (os.getenv('TG_FILE_RETRY_BUDGET_S') or '').strip()
    if not raw:
        return 300.0
    try:
        return float(min(900, max(0, int(raw))))
    except ValueError:
        logger.warning(f"TG_FILE_RETRY_BUDGET_S={raw[:20]!r} в .env — не целое число, беру 300")
        return 300.0


class _TgFileLost(Exception):
    """Файл так и не получен: исчерпан бюджет (stopping=False) или бот останавливается (stopping=True)."""

    def __init__(self, what: str, attempts: int, elapsed: float, why: str, stopping: bool = False):
        super().__init__(what)
        self.what, self.attempts, self.elapsed, self.why, self.stopping = what, attempts, elapsed, why, stopping


def _bot_alive(context) -> bool:
    """Бот не останавливается. Updater.running гаснет первым (в начале Updater.stop), Application.running — позже."""
    try:
        app = context.application
        upd = getattr(app, 'updater', None)
        return bool(app.running) and (upd is None or bool(upd.running))
    except Exception:
        return True


async def _tg_retry_until(make_call, what: str, t0: float, budget_s: float, is_alive, min_attempts: int = 1,
                          cost_s: float = _TG_COST_GET_FILE, sleep=None, clock=None):
    """Повтор сетевых сбоев Bot API, пока «прошло с t0 + пауза + цена попытки» укладывается в budget_s
    (но не меньше min_attempts попыток и не больше _TG_LADDER_MAX_ATTEMPTS). BadRequest не повторяем.
    Окончательная неудача — _TgFileLost (одну строку ERROR пишет вызывающий)."""
    sleep = sleep or asyncio.sleep
    clock = clock or time.monotonic
    attempt = 0
    while True:
        attempt += 1
        try:
            result = await make_call()
        except BadRequest:
            raise
        except NetworkError as e:
            elapsed = clock() - t0
            why = type(e).__name__.replace('Error', '')
            pause = _TG_LADDER_PAUSES[min(attempt - 1, len(_TG_LADDER_PAUSES) - 1)]
            if not is_alive():   # остановка важнее бюджета: дальше — одна быстрая попытка удаления, не лестница
                raise _TgFileLost(what, attempt, elapsed, why, stopping=True) from e
            if attempt >= _TG_LADDER_MAX_ATTEMPTS or (
                    attempt >= min_attempts and elapsed + pause + cost_s > budget_s):
                raise _TgFileLost(what, attempt, elapsed, why) from e
            logger.warning(f"[tg-net] {what}: {why} — повтор {attempt + 1} через {pause} с "
                           f"(прошло {elapsed:.0f} с из {budget_s:.0f})")
            end = clock() + pause
            while clock() < end:   # пауза прерывается остановкой бота (systemd убивает через 90 с)
                if not is_alive():
                    raise _TgFileLost(what, attempt, clock() - t0, why, stopping=True) from e
                await sleep(min(1.0, max(0.0, end - clock())))
            if not is_alive():
                raise _TgFileLost(what, attempt, clock() - t0, why, stopping=True) from e
            continue
        if attempt > 1:
            logger.info(f"[tg-net] {what}: прошло с попытки {attempt} за {clock() - t0:.0f} с")
        return result


def _media_source(message, media_type: str) -> tuple:
    """Объект медиа сообщения и расширение файла (без сети). (None, None) — медиа нет."""
    ext = '.ogg'
    if media_type == "voice":
        return message.voice, '.ogg'
    if media_type == "document":
        if message.document and message.document.file_name:
            _, e = os.path.splitext(message.document.file_name)
            ext = e or ext
        return message.document, ext
    if media_type == "audio":
        ext = '.mp3'
        if message.audio and message.audio.file_name:
            _, e = os.path.splitext(message.audio.file_name)
            ext = e or ext
        return message.audio, ext
    if media_type == "video_note":
        return message.video_note, '.mp4'
    if media_type == "video":
        return message.video, '.mp4'
    return None, None


async def _resolve_file(message, media_type: str, t0: float, budget_s: float, is_alive) -> tuple:
    """get_file (лёгкий вызов API). Возвращает (File, расширение) или (None, None)."""
    src, ext = _media_source(message, media_type)
    if not src:
        return None, None
    if budget_s <= 0:
        return await _tg_retry(lambda: src.get_file(read_timeout=20), 'get_file'), ext
    return await _tg_retry_until(lambda: src.get_file(read_timeout=20), 'get_file', t0, budget_s, is_alive,
                                 min_attempts=1, cost_s=_TG_COST_GET_FILE), ext


async def _download_to_temp(tg_file, ext: str, t0: float, budget_s: float, is_alive) -> str:
    """Скачивание во временный файл. Скачиванию — не меньше 3 попыток независимо от того, сколько ждал get_file,
    и не больше _TG_DOWNLOAD_BUDGET_CAP с сверх них. При сбое временный файл удаляется (раньше оставался в /tmp)."""
    temp_audio = tempfile.NamedTemporaryFile(suffix=ext, delete=False)
    temp_audio.close()
    try:
        if budget_s <= 0:
            await _tg_retry(lambda: tg_file.download_to_drive(temp_audio.name, read_timeout=60), 'download')
        else:
            left = budget_s - (time.monotonic() - t0)
            await _tg_retry_until(lambda: tg_file.download_to_drive(temp_audio.name, read_timeout=60), 'download',
                                  time.monotonic(), min(_TG_DOWNLOAD_BUDGET_CAP, max(0.0, left)), is_alive,
                                  min_attempts=3, cost_s=_TG_COST_DOWNLOAD)
    except BaseException:
        try:
            os.unlink(temp_audio.name)
        except OSError:
            pass
        raise
    logger.info(f"Сохранено аудио: {temp_audio.name}")
    return temp_audio.name


def _render_voice_orig_inner(result: dict) -> str:
    """Render cleaned original transcript (or raw STT fallback) safe inside <blockquote expandable>."""
    fmt_orig = result.get("formatted_original")
    if isinstance(fmt_orig, str) and fmt_orig.strip():
        if hasattr(tg_format, "render_telegram_quote_html"):
            return tg_format.render_telegram_quote_html(fmt_orig)
        rendered = tg_format.render_telegram_html(fmt_orig)
        rendered = re.sub(
            r"<pre>\s*<code(?:\s+class=[\"'][^\"']*[\"'])?>([\s\S]*?)</code>\s*</pre>",
            r"<code>\1</code>",
            rendered,
            flags=re.I,
        )
        return re.sub(r"<pre>([\s\S]*?)</pre>", r"<code>\1</code>", rendered, flags=re.I)
    return html.escape(tg_format.clean_formatted_text(result.get("original") or ""), quote=False)


def _format_result_message(result: dict, mode: str, detected_lang: str) -> str:
    """Форматирует результат обработки в Telegram HTML по tg-format v1.3 для отправки."""
    sections = []

    if mode == MODE_SUMMARIZE:
        if result.get("summary"):
            sections.append(f"📌 <b>Краткое резюме:</b>\n{result['summary']}")

    elif mode == MODE_TRANSLATE:
        orig_inner = _render_voice_orig_inner(result)
        sections.append(
            f"🎙️ <b>Исходный текст</b> ({LANG_EMOJIS.get(detected_lang, '🌐')})\n"
            f"<blockquote expandable>{orig_inner}</blockquote>"
        )
        for lang, text in (result.get("translations") or {}).items():
            if lang != detected_lang:
                sections.append(
                    f"{LANG_EMOJIS.get(lang, '🌐')} <b>Перевод ({lang.upper()}):</b>\n"
                    f"{tg_format.render_telegram_html(text)}"
                )

    elif mode == MODE_BOTH:
        for lang, text in (result.get("translations") or {}).items():
            if lang != detected_lang:
                sections.append(
                    f"{LANG_EMOJIS.get(lang, '🌐')} <b>Перевод ({lang.upper()}):</b>\n"
                    f"{tg_format.render_telegram_html(text)}"
                )
        if result.get("summary"):
            sections.append(f"📌 <b>Краткое резюме:</b>\n{result['summary']}")

    return "\n\n".join(sections).strip()


def _tg_why(e) -> str:
    """Причина сбоя Bot API для WARNING-строки: класс без «Error» (log monitor реагирует на *Error) и начало текста
    ответа Telegram (в нём нет текста пользователя)."""
    msg = re.sub(r'bot\d+:[A-Za-z0-9_-]{20,}', 'bot***', str(e)[:150])
    msg = re.sub(r'(?i)unauthorized', 'unauth', msg)
    msg = re.sub(r'(?i)not enough rights', 'no rights', msg)
    msg = re.sub(r'\b(ERROR|CRITICAL)\b', lambda m: m.group(1).lower(), msg)
    msg = (msg.replace('ConnectionError', 'ConnErr').replace('TimeoutError', 'TimeoutErr')
           .replace('NameError', 'NameErr').replace('ImportError', 'ImportErr'))
    return f"{type(e).__name__.replace('Error', '')}: {msg}"


def _voice_placeholder(message, placeholder):
    """Match only the returned object of this handler. Groups need a reply reference."""
    try:
        thread = getattr(message, 'message_thread_id', None)
        is_topic = bool(getattr(message, 'is_topic_message', False))
        chat_type = getattr(message.chat, 'type', None)
        if (type(message.message_id) is not int or message.message_id <= 0
                or type(message.chat.id) is not int or not message.chat.id
                or (thread is not None and (type(thread) is not int or thread <= 0))
                or (is_topic and thread is None)):
            return False
        if placeholder is None:
            return True
        origin = getattr(placeholder, 'reply_to_message', None)
        target = getattr(placeholder, 'message_thread_id', None)
        chain_ok = (not is_topic and chat_type == 'supergroup' and thread is None
                    and type(target) is int and target == message.message_id)
        if is_topic:
            thread_ok = type(target) is int and target == thread
        else:
            thread_ok = (type(target) is type(thread) and target == thread) or chain_ok
        same = (type(placeholder.message_id) is int and placeholder.message_id > 0
                and placeholder.message_id != message.message_id
                and type(placeholder.chat.id) is int and placeholder.chat.id == message.chat.id
                and thread_ok
                and (getattr(placeholder, 'business_connection_id', None) or None)
                == (getattr(message, 'business_connection_id', None) or None))
        if origin is None:
            return same and chat_type == 'private'
        ref_thread = getattr(origin, 'message_thread_id', None)
        allowed_ref = (thread,) if is_topic else ((message.message_id,) if chain_ok else (thread,))
        return (same and type(origin.message_id) is int and origin.message_id == message.message_id
                and type(origin.chat.id) is int and origin.chat.id == message.chat.id
                and (ref_thread is None or (type(ref_thread) is int and ref_thread in allowed_ref))
                and getattr(origin, 'business_connection_id', None)
                in (None, getattr(message, 'business_connection_id', None)))
    except Exception:
        return False


def _voice_denial(exc, edit=False):
    """Only explicit Telegram refusals allow the existing alternate rendering."""
    if not isinstance(exc, BadRequest):
        return False
    try:
        why = str(exc).casefold()
        if 'not modified' in why:
            return False
        return (any(s in why for s in (*_PARSE_ERR_MARKERS, 'message is too long'))
                or (edit and any(s in why for s in ('message to edit not found', "message can't be edited",
                                                    'message_id_invalid', 'message_edit_time_expired'))))
    except Exception:
        return False


def _voice_counts(result, mode, source, languages, body, binding):
    """No text, user details or destinations in the log. Scope is one voice handler."""
    state = dict(expected=-1, available=-1, truncated=0, acked=0, seen=set(),
                 body_verified=False, uncertain=False, binding=binding, payload=id(body), mode=mode)
    try:
        targets = set(languages) & {'ru', 'en', 'id', 'th'} if mode in (MODE_TRANSLATE, MODE_BOTH) else set()
        targets.discard(source)
        import unicodedata
        def visible(text):
 # Only for comparison. Never strip joiners or modifiers from the output.
            clean = ''.join(c for c in text if unicodedata.category(c) != 'Cf')
            if not any(unicodedata.category(c)[0] in 'LNSP' for c in clean):
                return ''
            return clean_text(clean).casefold()
        original = visible(result['original'])
        translations = result.get('translations') or {}
        present = {lang: text for lang, text in translations.items() if lang in targets
                   and isinstance(text, str) and visible(tg_format.strip_plain(text)) not in ('', original)}
        state.update(expected=len(targets), available=len(present))
        parse = 'HTML'
 # Compare the translation section independently of transcript and summary.
        sections = []
        orig_ok = True
        if mode == MODE_TRANSLATE:
            orig_inner = _render_voice_orig_inner(result)
            orig_ok = bool(visible(_strip_markup(orig_inner, parse)))
            sections.append(
                f"🎙️ <b>Исходный текст</b> ({LANG_EMOJIS.get(source, '🌐')})\n"
                f"<blockquote expandable>{orig_inner}</blockquote>"
            )
        if mode in (MODE_TRANSLATE, MODE_BOTH):
            for lang, value in translations.items():
                if lang != source:
                    sections.append(
                        f"{LANG_EMOJIS.get(lang, '🌐')} <b>Перевод ({lang.upper()}):</b>\n"
                        f"{tg_format.render_telegram_html(value)}"
                    )
        if mode in (MODE_SUMMARIZE, MODE_BOTH) and result.get('summary'):
            sections.append(f"📌 <b>Краткое резюме:</b>\n{result['summary']}")
        checked = bool(original) and orig_ok and body == "\n\n".join(sections).strip()
        if set(translations) - {source} - targets:
            checked = False
        for lang, text in present.items():
            rendered_html = tg_format.render_telegram_html(text)
            plain_ref = tg_format.strip_plain(text, keep_link_urls=False)
            if not LANG_EMOJIS.get(lang) or _strip_markup(rendered_html, parse) != plain_ref:
                checked = False
        state['body_verified'] = checked
        if mode in (MODE_SUMMARIZE, MODE_BOTH):
            note = result.get('summary')
            state['summary_present'] = bool(isinstance(note, str)
                and visible(_strip_markup(note, parse)) not in ('', original))
    except Exception:
        pass
    return state


def _voice_parts_match(body, texts, parse):
    """Conservative when a split lost characters or changed markup."""
    try:
        plain = []
        for i, part in enumerate(texts, 1):
            if len(texts) > 1:
                suffix = f"\n\n(Часть {i}/{len(texts)})"
                if not part.endswith(suffix):
                    return False
                part = part[:-len(suffix)]
            plain.append(_strip_markup(part, parse))
        return ''.join(plain) == _strip_markup(body, parse)
    except Exception:
        return False


def _voice_ack(response, chat_id, business, text, parse, *, edit=None, reply_to=None):
    """Verify the returned Message without retaining it or issuing another request."""
    state = _voice_delivery.get()
    if state is None:
        return False
    try:
        ident = response.message_id
        thread = getattr(response, 'message_thread_id', None)
        origin = getattr(response, 'reply_to_message', None)
        topic = state.get('topic')
        state_thread = state['thread']
        edit_thread = getattr(edit, 'message_thread_id', None) if edit is not None else None
        if topic is not None:
            thread_ok = ((type(thread) is int and thread == topic)
                         or (edit is not None and reply_to is None and thread is None
                             and type(edit_thread) is int and edit_thread == topic))
            allowed_ref_threads = (topic,)
        else:
            chain_allowed = not state['private'] and state_thread is None
            edit_thread_ok = (
                (type(edit_thread) is type(state_thread) and edit_thread == state_thread)
                or (chain_allowed and type(edit_thread) is int and edit_thread == state['origin'])
            )
            thread_ok = (
                (type(thread) is type(state_thread) and thread == state_thread)
                or (edit is not None and reply_to is None and thread is None and edit_thread_ok)
                or (chain_allowed and (reply_to is not None or edit is not None)
                    and type(thread) is int and thread == state['origin'])
            )
            allowed_ref_threads = (state['origin'],) if chain_allowed else (state_thread,)
        expected_text = _strip_markup(text, parse)
        text_ok = (isinstance(response.text, str) and bool(response.text.strip())
                   and (response.text == expected_text
                        or response.text == expected_text.strip()))
        valid = (type(ident) is int and ident > 0 and ident not in state['seen']
                 and ident != state['origin']
                 and thread_ok
                 and type(chat_id) is int and chat_id != 0 and type(response.chat.id) is int and response.chat.id == chat_id
                 and (getattr(response, 'business_connection_id', None) or None) == (business or None)
                 and text_ok)
        if edit is not None:
            valid = (valid and edit.chat.id == chat_id and type(edit.message_id) is int
                     and edit.message_id == ident and
                     (getattr(edit, 'business_connection_id', None) or None) == (business or None))
        if reply_to is not None:
            valid = valid and type(reply_to) is int and reply_to == state['origin']
        effective_origin = origin
        if effective_origin is None and edit is not None and reply_to is None:
            effective_origin = getattr(edit, 'reply_to_message', None)
        if effective_origin is not None:
            ref_thread = getattr(effective_origin, 'message_thread_id', None)
            valid = (valid and type(effective_origin.message_id) is int and effective_origin.message_id == state['origin']
                     and type(effective_origin.chat.id) is int and effective_origin.chat.id == chat_id
                     and (ref_thread is None or (type(ref_thread) is int and ref_thread in allowed_ref_threads))
                     and getattr(effective_origin, 'business_connection_id', None) in (None, business))
        elif reply_to is not None or (edit is not None and not state['private']):
            valid = False
        if valid:
            state['seen'].add(ident)
            state['acked'] += 1
            return True
    except Exception:
        pass
    state['uncertain'] = True
    return False


def _voice_receipt(mode, edit, total):
    """Only acknowledge a translation present in the confirmed, complete response."""
    try:
        counts = _voice_delivery.get()
        expected, available = counts['expected'], counts['available']
        acked, truncated = counts['acked'], counts['truncated']
        kind = {MODE_TRANSLATE: 1, MODE_SUMMARIZE: 2, MODE_BOTH: 3}.get(mode, 0)
        if expected < 0 or not kind:
            coverage = 'unknown'
        elif not expected:
            coverage = 'na'
        elif not available:
            coverage = 'none'
        else:
            coverage = 'available' if available == expected else 'partial'
        uncertain = counts['uncertain'] or edit == 'unknown'
        parts_ok = (kind and counts['body_verified'] and not uncertain
                    and acked == total > 0 and not truncated)
        issued = available if parts_ok else (0 if available == 0 else -1)
        complete = (kind in (1, 3) and coverage == 'available'
                    and expected == available == issued and issued > 0)
        summary_ok = bool(parts_ok and counts.get('summary_present'))
        counts['reply_verified'] = bool((kind == 1 and complete) or (kind == 2 and summary_ok)
                                        or (kind == 3 and complete and summary_ok))
 # A transport error already owns its alarm. Only flag missing content here.
        level = logger.info if counts['reply_verified'] else logger.warning
        if not uncertain and not truncated and acked == total:
            if kind in (2, 3) and not summary_ok:
                logger.error('[deliver] summary not confirmed, no resend')
            elif kind in (1, 3) and expected > 0 and not complete:
                level = logger.error
        level(f"[deliver] [voice-receipt] mode={kind} translation={coverage} expected={expected} "
              f"available={available} issued={issued} edit={edit} acked={acked} total={total} "
              f"truncated={truncated} uncertain={int(uncertain)} translated={int(bool(complete))} request_ok={int(counts['reply_verified'])} complete={int(bool(complete and counts['reply_verified']))}")
    except Exception:
        pass


async def _edit_voice_placeholder(processing_msg, text: str, parse_mode):
    """Idempotent edit of the single placeholder message with bounded retry and markup fallback."""
    cur_text = text
    cur_mode = parse_mode
    net_retries = 0
    markup_fallback_done = False
    while True:
        try:
            return await processing_msg.edit_text(text=cur_text, parse_mode=cur_mode)
        except BadRequest as exc:
            why = str(exc).casefold()
            if (cur_mode is not None and not markup_fallback_done
                    and any(s in why for s in _PARSE_ERR_MARKERS)):
                markup_fallback_done = True
                cur_text = _strip_markup(text, parse_mode)
                cur_mode = None
                logger.warning('[deliver] разметка в правке не принята — повторяю без разметки')
                continue
            raise
        except telegram.error.RetryAfter as ra:
            raw_wait = getattr(ra, 'retry_after', 0) or 0
            wait_s = float(raw_wait.total_seconds() if hasattr(raw_wait, 'total_seconds') else raw_wait)
            if net_retries >= 2 or not (0 < wait_s <= 5.0):
                raise
            net_retries += 1
            logger.warning(f'[tg-net] edit_voice: {_tg_why(ra)} — повтор {net_retries + 1}/3')
            await asyncio.sleep(wait_s)
        except NetworkError as ne:
            if _is_forbidden_exc(ne) or net_retries >= 2:
                raise
            net_retries += 1
            logger.warning(f'[tg-net] edit_voice: {_tg_why(ne)} — повтор {net_retries + 1}/3')
            await asyncio.sleep(1.5 * net_retries)


async def _send_result(context, message, processing_msg, result_message: str, mode: str):
    """Edit or send within the voice handler. An ambiguous write is never repeated."""
    state = _voice_delivery.get()
    if state is None:
        raise RuntimeError("voice receipt context missing")
    bcid = getattr(message, 'business_connection_id', None) or None
    if (state['binding'] != (id(message), id(processing_msg)) or state['payload'] != id(result_message)
            or state['mode'] != mode or not _voice_placeholder(message, processing_msg)):
        state['uncertain'] = True
        _voice_receipt(mode, 'unknown', 0)
        logger.error('[deliver] не подтверждена связь с исходным запросом')
        return
    if not result_message:
        _voice_receipt(mode, 'skip', 0)
        await _drop_processing(processing_msg, bcid)
        return
    parse_mode = 'HTML'
    chat_id = message.chat.id
    state['origin'] = message.message_id
    state['private'] = getattr(message.chat, 'type', None) == 'private'
    state['thread'] = getattr(message, 'message_thread_id', None)
    state['topic'] = state['thread'] if getattr(message, 'is_topic_message', False) else None
    short = len(result_message) <= 4000
    texts = [result_message] if processing_msg and short else _split_message_parts(result_message, parse_mode)
    edit = 'skip'
    if processing_msg and (short or bcid):
        try:
            response = await _edit_voice_placeholder(processing_msg, texts[0], parse_mode)
        except Exception as exc:
            # Deterministic peer/connection revocation proves edit made zero mutation and reply would also fail.
            if _is_hard_peer_revoked(exc):
                state['peer_revoked'] = True
                await _drop_processing(processing_msg, bcid)
                logger.warning(f'[deliver] чат недоступен для ответа ({_tg_why(exc)}) — пропуск')
                return
 # Fallback only after an explicit denial. A timeout or 'not modified'
 # can mean the first write already succeeded.
            if not _voice_denial(exc, edit=True):
                state['uncertain'] = True
                _voice_receipt(mode, 'unknown', len(texts))
                logger.error(f'[deliver] исход правки неизвестен, нужна сверка ({_tg_why(exc)})')
                return
            edit = 'refused'
            if short:
                texts = _split_message_parts(result_message, parse_mode)
        else:
            if not _voice_ack(response, chat_id, bcid, texts[0], parse_mode, edit=processing_msg):
                _voice_receipt(mode, 'unknown', len(texts))
                logger.error('[deliver] правка без проверенной квитанции, нужна сверка')
                return
            edit = 'ok'
            if short:
                _voice_receipt(mode, edit, 1)
                return

    state['body_verified'] &= _voice_parts_match(result_message, texts, parse_mode)
    offset = int(edit == 'ok')
    await _send_parts(context, chat_id, texts[offset:], reply_to_message_id=message.message_id,
                      parse_mode=parse_mode, business_connection_id=bcid,
                      numbering=(offset, len(texts)))
    if state.get('peer_revoked') and edit != 'ok' and state['acked'] == 0 and not state['uncertain']:
        await _drop_processing(processing_msg, bcid)
        logger.warning(f"[deliver] чат недоступен для ответа ({state.get('peer_revoked_why', 'peer_revoked')}) — пропуск")
        return
    _voice_receipt(mode, edit, len(texts))
    if state['uncertain']:
        (logger.warning if state.get('part_error') else logger.error)(
            '[deliver] исход отправки неизвестен, нужна сверка')
        return
    if edit != 'ok':
        await _drop_processing(processing_msg, bcid)
    if state['acked'] != len(texts):
        logger.error(f"[deliver] подтверждено частей {state['acked']} из {len(texts)}")
    elif not state['truncated']:
        logger.info(f"[deliver] все части подтверждены ({state['acked']})")


async def _drop_processing(processing_msg, business_connection_id=None, how: str = 'normal', is_alive=None):
    """Убирает «🔄 Обрабатываю…», если оно есть.
    сообщение бота в бизнес-чате удаляется только deleteBusinessMessages (Message.delete() шёл
    deleteMessage в чат бота и молча падал — «Обрабатываю…» висело у собеседника). Сбой — WARNING, не тишина.
    (#11): how='patient' — после потери файла связь, скорее всего, ещё лежит: лестница до 90 с;
    how='once' — бот останавливается: одна попытка, чтобы уложиться до SIGKILL."""
    if not processing_msg:
        return
    bcid = getattr(processing_msg, 'business_connection_id', None) or business_connection_id
    if bcid:
        call = lambda **kw: processing_msg.get_bot().delete_business_messages(
            business_connection_id=bcid, message_ids=[processing_msg.message_id], **kw)
        what = 'delete_business_messages'
    else:
        call = lambda **kw: processing_msg.delete(**kw)
        what = 'delete'
    try:
        if how == 'once':   # короткие таймауты: остановка должна уложиться до SIGKILL (90 с)
            await call(connect_timeout=5, read_timeout=5, write_timeout=5, pool_timeout=2)
        elif how == 'patient':
            await _tg_retry_until(call, what, time.monotonic(), 90, is_alive or (lambda: True),
                                  min_attempts=3, cost_s=_TG_COST_GET_FILE)
        else:
            await _tg_retry(call, what)
    except Exception as e:
        why = f"{e.why}, попыток {e.attempts}" if isinstance(e, _TgFileLost) else _tg_why(e)
        logger.warning(f"[deliver] «Обрабатываю…» не удалено (бизнес={bool(bcid)}, {why})")


async def _fail_quietly(processing_msg, msg_obj, is_business: bool, drop_how: str = 'normal', is_alive=None):
    """Сбой обработки (). В бизнес-чате собеседник — клиент: молча убираем «Обрабатываю…».
    В личном чате с ботом — короткое нейтральное сообщение без технических деталей.
    Владелец узнаёт о сбое из сводки log monitor (строки ERROR в логе)."""
    await _drop_processing(processing_msg, getattr(msg_obj, 'business_connection_id', None), how=drop_how,
                           is_alive=is_alive)
    if is_business or not msg_obj:
        return
    try:
        await msg_obj.reply_text("😔 Не удалось обработать сообщение, попробуйте позже.")
    except Exception:
        pass


async def _handle_tts(context, message, result: dict, detected_lang: str, enabled_languages: list):
    """Генерирует и отправляет озвученный перевод"""
    target_langs = [lang for lang in enabled_languages if lang != detected_lang]
    if not target_langs:
        return

    target_lang = target_langs[0]
    target_text = result.get("translations", {}).get(target_lang)
    if not target_text:
        return
    target_text = tg_format.strip_plain(target_text, keep_link_urls=False)
    if not target_text:
        return

    try:
        audio_content = await generate_audio(target_text, target_lang)  # сам вызов SDK — в потоке
        with tempfile.NamedTemporaryFile(suffix='.mp3', delete=False) as temp_tts:
            temp_tts.write(audio_content)
            temp_tts_path = temp_tts.name

        with open(temp_tts_path, 'rb') as f:
            await message.reply_voice(f)
        os.unlink(temp_tts_path)
    except Exception as e:
        logger.error(f"Ошибка генерации аудио: {e}")
        if not getattr(message, 'business_connection_id', None):  # в бизнес-чате клиентам ошибки не показываем
            try:  # (обработка ошибок): сбой этого ответа не должен превращаться в «сбой обработки»
                await message.reply_text("😔 Не удалось озвучить перевод.")
            except Exception as e2:
                logger.warning(f"[deliver] ответ «Не удалось озвучить» не отправлен ({_tg_why(e2)})")


def _audio_concurrency() -> int:
    raw = (os.getenv('AUDIO_CONCURRENCY') or '').strip()
    try:
        return max(1, int(raw)) if raw else 2
    except ValueError:
        logger.warning(f"AUDIO_CONCURRENCY={raw[:20]!r} в .env — не целое число, беру 2")
        return 2


_audio_sem = None


def _audio_semaphore() -> asyncio.Semaphore:
    """не больше AUDIO_CONCURRENCY (по умолчанию 2) тяжёлых обработок аудио/документов разом
    (скачивание → распознавание → перевод → отправка). Создаётся при первом вызове — уже внутри цикла событий."""
    global _audio_sem
    if _audio_sem is None:
        _audio_sem = asyncio.Semaphore(_audio_concurrency())
    return _audio_sem


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE, is_business: bool = False, media_type: str = "voice"):
    """Обработка голосовых и аудио сообщений"""
    message = update.business_message if is_business else update.message
    if not message:
        return
    t0 = time.monotonic()   # #11: бюджет ожидания файла — от прихода в обработчик (не message.date: после рестарта старые)

 # Проверяем наличие медиа
    if media_type == "voice" and not message.voice:
        return
    if media_type == "video_note" and not message.video_note:
        return
    if media_type == "video" and not message.video:
        return
    if media_type == "document" and not message.document:
        return
    if media_type == "audio" and not message.audio:
        return
    claim = await translation_once.begin(message, is_business, logger)
    if claim is None:
        return

    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else None
    user_name = message.from_user.full_name if message.from_user else "Unknown"
    chat_title = message.chat.title if message.chat.title else "Личный чат"

 # Статистика
    if user_id:
        update_usage_stats(user_id, user_name, chat_id, chat_title)

 # Настройки чата
    chat_settings = get_chat_settings(chat_id)
    mode = chat_settings.get("mode", MODE_TRANSLATE)
    tts_enabled = chat_settings.get("tts_enabled", False)
    enabled_languages = chat_settings.get("enabled_languages", ["ru", "en"])

 # Длительность и корректировка режима
    voice_duration = _get_voice_duration(message, media_type)

 # Короткие сообщения в режиме саммаризации — игнорируем
    if voice_duration < 30 and mode == MODE_SUMMARIZE:
        logger.info(f"Короткое голосовое ({voice_duration}с): режим саммаризации, игнорируем")
        await translation_once.skip_media(claim, logger, 'short_summarize')
        return
        

    mode = _adjust_mode_by_duration(mode, voice_duration)

 # Уведомление о начале обработки
 # сбой (TimedOut и т.п.) больше не теряет голосовое — продолжаем без «Обрабатываю…».
 # Одна попытка, без повтора: TimedOut не значит «не доставлено» — повтор мог дать два «Обрабатываю…» (ревью, Д5)
    processing_msg = None
    try:
        processing_msg = await message.reply_text("🔄 Обрабатываю голосовое сообщение...")
    except Exception as e:
        if _is_peer_revoked(e):
            logger.warning(f"[deliver] чат недоступен для «Обрабатываю…» ({_tg_why(e)}) — пропуск без обработки")
            await translation_once.skip_media(claim, logger, 'peer_revoked')
            return
        logger.warning(f"[deliver] «Обрабатываю…» не отправлено ({_tg_why(e)}) — обрабатываю без него")

    if not _voice_placeholder(message, processing_msg):
        logger.error('[deliver] нет привязки служебного сообщения, нужна сверка')
        return
    voice_binding = (id(message), id(processing_msg))

 # Тяжёлая часть — не больше AUDIO_CONCURRENCY одновременно .
 # (#11): get_file (лёгкий вызов, может ждать связь до 5 мин) — вне слота, иначе два застрявших
 # голосовых держат оба слота; скачивание и дальше — в слоте. Слот освобождаем, только если взяли (acquired).
 # При TG_FILE_RETRY_BUDGET_S=0 — как до 19.11: слот берётся до get_file.
    sem = _audio_semaphore()
    acquired = False
    budget = _tg_file_budget()
    alive = lambda: _bot_alive(context)

    async def _take_slot():
        nonlocal acquired
        if sem.locked():
            logger.info(f"[audio] очередь: заняты все слоты обработки ({_audio_concurrency()}), {media_type} ждёт")
        await sem.acquire()
        acquired = True

 # Скачиваем аудио
    audio_path = None
    try:
        if budget <= 0:
            await _take_slot()
        tg_file, file_ext = await _resolve_file(message, media_type, t0, budget, alive)
        if not tg_file:
            if processing_msg:
                await processing_msg.edit_text("❌ Не удалось получить аудиофайл.")
            return
        if not acquired:
            await _take_slot()
        audio_path = await _download_to_temp(tg_file, file_ext, t0, budget, alive)

        if media_type in ("video", "video_note") and not await has_audio_stream(audio_path):
            logger.info("Видео без звука — пропускаю")
            await _drop_processing(processing_msg, getattr(message, 'business_connection_id', None))
            await translation_once.skip_media(claim, logger, 'no_audio')
            return

 # Транскрибируем. язык записи распознавание не отдаёт ("auto") — его определит LLM перевода.
 # Длина документа неизвестна (для режима ей подставлено 30 с) — в распознавание уходит 0.
        detected_text, detected_lang = await transcribe_audio(audio_path, voice_duration if media_type != "document" else 0)

 # Обработка ошибок транскрипции
 # технические причины людям не показываем (в бизнес-чатах их видели клиенты);
 # строку ERROR уже записал transcribe_audio — владелец увидит её в сводке log monitor.
        if detected_text.startswith(("QUOTA_EXCEEDED:", "RATE_LIMIT:")):
            await _fail_quietly(processing_msg, message, is_business)
            return
        if not detected_text.strip():
            logger.info("Речи в записи нет — отвечать нечего")
            await _drop_processing(processing_msg, getattr(message, 'business_connection_id', None))
            await translation_once.skip_media(claim, logger, 'no_speech')
            return

        logger.info(f"Распознан текст: {len(detected_text)} симв., язык: {detected_lang}")  # без текста

 # целевые языки — включённые в чате; в auto-режиме модель не переводит на язык оригинала
 # и возвращает его — он приходит в result["source_lang"] (подпись оригинала, фильтр переводов, озвучка).
        temp_languages = enabled_languages.copy()

 # Обрабатываем (перевод / саммаризация)
        result = await process_message_content(
            detected_text, detected_lang,
            {"enabled_languages": temp_languages, "mode": mode},
            voice_duration
        )
        detected_lang = result.get("source_lang") or detected_lang

 # Если результат помечен как "игнорировать" (короткое сообщение в режиме саммаризации)
        if result.get("ignore"):
            await _drop_processing(processing_msg, getattr(message, 'business_connection_id', None))
            await translation_once.skip_media(claim, logger, 'ignore_short')
            return

 # Форматируем результат
        result_message = _format_result_message(result, mode, detected_lang)

 # Отправляем результат
        receipt_token = _voice_delivery.set(_voice_counts(result, mode, detected_lang, temp_languages, result_message, voice_binding))
        try:
            await _send_result(context, message, processing_msg, result_message, mode)
            delivery_state = _voice_delivery.get()
            if delivery_state.get('reply_verified'):
                route = {MODE_TRANSLATE: 'voice', MODE_SUMMARIZE: 'summary', MODE_BOTH: 'both'}[mode]
                await translation_once.verified(claim, logger, route=route)
            elif delivery_state.get('peer_revoked'):
                await translation_once.skip_media(claim, logger, 'peer_revoked')
        finally:
            _voice_delivery.reset(receipt_token)
 # «Обрабатываю…» уже стало результатом или удалено — сбой дальше (озвучка)
 # не должен через _fail_quietly удалить показанный результат
        processing_msg = None

 # TTS если включён (при отозванном доступе к чату синтез и отправку не делаем)
        if tts_enabled and not delivery_state.get('peer_revoked') and mode in [MODE_TRANSLATE, MODE_BOTH]:
            await _handle_tts(context, message, result, detected_lang, enabled_languages)

    except _TgFileLost as e:
 # (#11): одна строка ERROR без текста исключения — текст httpx/«Bad Gateway» попал бы под фильтр
 # шума log monitor, и потеря прошла бы без тревоги. Слот отдаём до удаления «Обрабатываю…».
        if acquired:
            sem.release()
            acquired = False
        bcid = getattr(message, 'business_connection_id', None)
        if e.stopping:
            logger.error(f"[voice-lost] {media_type}: бот останавливается, {e.what} не дождался связи "
                         f"(попыток {e.attempts}, прошло {e.elapsed:.0f} с, {e.why})")
            await _drop_processing(processing_msg, bcid, how='once')
        else:
            logger.error(f"[voice-lost] {media_type}: {e.what} не удался за {e.elapsed:.0f} с "
                         f"(попыток {e.attempts}, {e.why}) — голосовое не обработано")
            try:
                await _fail_quietly(processing_msg, message, is_business, drop_how='patient', is_alive=alive)
            except Exception:
                pass
    except BadRequest as e:
        if 'too big' in str(e).lower():
 # * 28.08.2026: Telegram Bot API не отдаёт ботам файлы > 20 МБ (видео на
 # * 30 мин в бизнес-чате). Это ограничение платформы, а не сбой: WARNING
 # * без трейсбека (log monitor не алертит) и ЧЕСТНЫЙ ответ человеку
 # * вместо «😔 Ошибка при обработке сообщения».
            logger.warning(f"Файл больше 20 МБ — Telegram не отдал его боту (лимит Bot API): {e}")
            await _drop_processing(processing_msg, getattr(message, 'business_connection_id', None))  # раньше «Обрабатываю…» оставалось висеть
            try:
                msg_obj = get_effective_message(update)
                if msg_obj:
                    await msg_obj.reply_text(
                        "⚠️ Файл больше 20 МБ — Telegram не отдаёт такие файлы ботам.\n"
                        "Пришлите запись короче (до ~10 минут) или сожмите видео.")
            except Exception:
                pass
            await translation_once.skip_media(claim, logger, 'file_too_big')
        else:
            logger.error(f"Ошибка обработки голосового: {e}", exc_info=True)
            try:
                msg_obj = get_effective_message(update)
                if msg_obj:
                    await _fail_quietly(processing_msg, msg_obj, is_business)
            except Exception:
                pass
    except Exception as e:
        logger.error(f"Ошибка обработки голосового: {e}", exc_info=True)
        try:
            msg_obj = get_effective_message(update)
            if msg_obj:
                await _fail_quietly(processing_msg, msg_obj, is_business)
        except Exception:
            pass
    finally:
        if acquired:
            sem.release()
 # Чистим temp-файл
        if audio_path and os.path.exists(audio_path):
            os.unlink(audio_path)


def main():
    """Запуск бота"""
 # Получаем токены из переменных окружения
    telegram_token = os.getenv('TELEGRAM_BOT_TOKEN') or os.getenv('TELEGRAM_TOKEN')
    if not telegram_token:
        logger.error("Не найден токен Telegram бота!")
        return
    
 # Очищаем токен от возможных комментариев (удаляем все после '#')
    if '#' in telegram_token:
        telegram_token = telegram_token.split('#')[0].strip()
        logger.info("Токен был очищен от комментариев")
    
    if not os.getenv('OPENAI_API_KEY'):
        logger.error("Не найден токен OpenAI API!")
        return

 # Создаем приложение
    application = (Application.builder().token(telegram_token)
                   .connect_timeout(10).read_timeout(15).write_timeout(20).pool_timeout(10).build())

 # Добавляем обработчики основных команд
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("balance", balance_command))
    
 # Добавляем обработчики команд настроек
    application.add_handler(CommandHandler("settings", settings_command))
    application.add_handler(CommandHandler("languages", settings_langs_command))
    application.add_handler(CommandHandler("settings_langs_ru_en", settings_langs_ru_en_command))
    application.add_handler(CommandHandler("settings_langs_ru_id", settings_langs_ru_id_command))
    application.add_handler(CommandHandler("settings_langs_en_id", settings_langs_en_id_command))
    application.add_handler(CommandHandler("settings_langs_ru_th", settings_langs_ru_th_command))
    application.add_handler(CommandHandler("settings_langs_en_th", settings_langs_en_th_command))
    application.add_handler(CommandHandler("settings_langs_id_th", settings_langs_id_th_command))
    application.add_handler(CommandHandler("mode", settings_mode_command))
    application.add_handler(CommandHandler("settings_mode", settings_mode_command))
    
 # Добавляем быстрые команды для режимов
    application.add_handler(CommandHandler("settings_mode_translate", settings_mode_translate_command))
    application.add_handler(CommandHandler("settings_mode_summarize", settings_mode_summarize_command))
    application.add_handler(CommandHandler("settings_mode_both", settings_mode_both_command))
    
 # Добавляем транслитерированные команды для режимов
    application.add_handler(CommandHandler("settings_mode_perevod", settings_mode_perevod_command))
    application.add_handler(CommandHandler("settings_mode_sammarajz", settings_mode_sammarajz_command))
    application.add_handler(CommandHandler("settings_mode_bof", settings_mode_bof_command))
    
 # Добавляем команды для управления генерацией аудио
    application.add_handler(CommandHandler("tts", settings_tts_command))
    application.add_handler(CommandHandler("tts_on", tts_on_command))
    application.add_handler(CommandHandler("tts_off", tts_off_command))

 # Перевод текстовых сообщений (флаг text_translate в chat_settings)
    application.add_handler(CommandHandler("text", settings_text_command))
    application.add_handler(CommandHandler("settings_text", settings_text_command))
    application.add_handler(CommandHandler("text_on", text_on_command))
    application.add_handler(CommandHandler("text_off", text_off_command))
    
 # Добавляем обработчик статистики
    application.add_handler(CommandHandler("stats", stats_command))
    
 # Запланированная отправка ежедневной статистики
 # Отправка будет происходить автоматически по расписанию
    
 # Обработка всех сообщений
 # Используем только один универсальный обработчик, как в translator_bot.py
    application.add_handler(MessageHandler(
        filters.ALL,
        handle_business_voice,
        block=False
    ))
    logger.info("Добавлен универсальный обработчик для всех типов сообщений")

 # Запускаем бота
    application.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == '__main__':
    main()
