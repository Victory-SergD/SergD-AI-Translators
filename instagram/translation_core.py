"""
Ядро перевода — перенесено один-в-один из Telegram-переводчика
(translator_bot_server.py), очищено от Telegram/Google зависимостей.

Содержит ТОЛЬКО транспорт-независимую логику:
  - detect_language()       символьная эвристика ru/en/id/th (без API)
  - transcribe_audio()      STT: AssemblyAI (primary) + whisper-1 (fallback)
  - translate_with_gpt()    перевод gpt-5.4-mini, auto/known режимы, same→same защита
  - generate_audio()        TTS gpt-4o-mini-tts (отдаёт MP3 bytes)
  - clean_text/normalize    постобработка

Эти функции вызываются IG-адаптером (main.py). Саммаризация в MVP НЕ переносится
(она была завязана на Telegram-HTML, Instagram его не держит).
"""
import importlib.util
import os
import re
import sys
import logging
from pathlib import Path

import openai
from openai import OpenAI

import config
from config import normalize_lang_code, VOICES, TTS_INSTRUCTIONS

logger = logging.getLogger(__name__)


def _load_tg_format():
    candidates = []
    env_dir = (os.getenv("TG_FORMAT_DIR") or "").strip()
    if env_dir:
        candidates.append(Path(env_dir) / "tg_format.py")
    here = Path(__file__).resolve().parent
    candidates.extend([
        here.parent / "shared" / "tg_format" / "tg_format.py",
        here.parent / "shared" / "tg-format" / "tg_format.py",
        here / "tg_format.py",
    ])
    for p in candidates:
        if p.is_file():
            spec = importlib.util.spec_from_file_location("_shared_tg_format", str(p))
            mod = importlib.util.module_from_spec(spec)
            sys.modules["_shared_tg_format"] = mod
            spec.loader.exec_module(mod)
            return mod
    raise ImportError("shared tg_format.py not found")


tg_format = _load_tg_format()

openai_client = OpenAI(api_key=config.OPENAI_API_KEY or "missing-openai-key")


# ─────────────────────────── Постобработка текста ───────────────────────────
def clean_text(text: str) -> str:
    """Очищает текст от лишних пробелов и знаков препинания."""
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\s+([.,!?])", r"\1", text)
    text = re.sub(r'[«»"""]', '"', text)
    return text.strip()


def normalize_text_spacing(text: str) -> str:
    """Нормализует пробелы/переносы строк для читаемости."""
    if not text:
        return ""
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    lines = [line.strip() for line in text.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\s+([,.!?:;])", r"\1", text)
    return text.strip()


# ─────────────────────────── Определение языка ───────────────────────────
def detect_language(text: str) -> str:
    """Определяет язык текста по символам (быстрая эвристика без API).
    Возвращает: russian / english / indonesian / thai."""
    if not text:
        return "en"
    cyrillic = sum(1 for c in text if "Ѐ" <= c <= "ӿ")
    thai = sum(1 for c in text if "฀" <= c <= "๿")
    total = len(text.replace(" ", ""))
    if total == 0:
        return "en"
    if thai / total > 0.3:
        return "thai"
    if cyrillic / total > 0.3:
        return "russian"
    indo_markers = ["yang", "dan", "untuk", "dengan", "dari", "ini", "itu", "ada",
                    "tidak", "akan", "bisa", "kami", "saya", "sudah", "juga", "atau"]
    lower_text = text.lower()
    indo_score = sum(1 for w in indo_markers if f" {w} " in f" {lower_text} ")
    if indo_score >= 2:
        return "indonesian"
    return "english"


# ─────────────────────────── STT: аудио → текст ───────────────────────────
async def transcribe_audio(audio_file_path: str) -> tuple:
    """Аудио → (текст, lang_code) через AssemblyAI (primary) + whisper-1 (fallback).
    Ключ AssemblyAI берётся из переменных окружения через config."""
    import assemblyai as aai

    try:
        logger.info(f"Транскрибация через AssemblyAI: {audio_file_path}")
        aai.settings.api_key = config.ASSEMBLYAI_API_KEY

        cfg = aai.TranscriptionConfig(
            speech_models=["universal-3-pro", "universal-2"],
            language_detection=True,
        )
        transcript = aai.Transcriber(config=cfg).transcribe(audio_file_path)

        if transcript.status == "error" or not transcript.text:
            raise RuntimeError(f"AssemblyAI error: {transcript.error}")

        detected_text = transcript.text
        lang_code = transcript.json_response.get("language_code", "")
        detected_lang = (normalize_lang_code(lang_code) if lang_code
                         else normalize_lang_code(detect_language(detected_text)))
        logger.info(f"AssemblyAI: {len(detected_text)} символов, язык: {detected_lang}")
        return detected_text, detected_lang

    except Exception as aai_error:
        logger.warning(f"AssemblyAI failed: {aai_error}, fallback to {config.STT_FALLBACK_MODEL}")
        try:
            with open(audio_file_path, "rb") as f:
                response = openai_client.audio.transcriptions.create(
                    model=config.STT_FALLBACK_MODEL,
                    file=f,
                    response_format="verbose_json",
                )
            detected_text = response.text
            detected_lang = normalize_lang_code(response.language)
            logger.info(f"{config.STT_FALLBACK_MODEL} fallback: {len(detected_text)} символов, язык: {detected_lang}")
            return detected_text, detected_lang
        except openai.RateLimitError as e:
            msg = str(e)
            if "insufficient_quota" in msg or "exceeded your current quota" in msg:
                logger.error(f"Исчерпан лимит API OpenAI: {msg}")
                return "QUOTA_EXCEEDED: " + msg, ""
            logger.error(f"Превышен лимит запросов: {msg}")
            return "RATE_LIMIT: " + msg, ""
        except Exception as e:
            logger.error(f"Ошибка транскрибации (оба метода): {e}", exc_info=True)
            raise


# ─────────────────────────── Перевод ───────────────────────────
async def translate_with_gpt(text: str, source_lang: str, target_languages: list = None) -> dict:
    """Переводит текст через GPT с учётом целевых языков.

    Два режима:
      - Known source: source_lang ∈ {ru,en,id,th} — перевод на target_languages кроме source
      - Auto-detect: source_lang ∈ {None,'','auto','unknown'} — GPT сам определит source
        и не переведёт на язык, совпадающий с source (вернёт "" — отбрасываем).
    Возвращает {lang_code: translated_text}.
    """
    translations = {}
    auto_mode = source_lang in (None, "", "auto", "unknown")

    if target_languages is None:
        if source_lang == "ru":
            target_languages = ["en", "id"]
        elif source_lang == "id":
            target_languages = ["en", "ru"]
        elif source_lang == "en":
            target_languages = ["ru", "id"]
        elif source_lang == "th":
            target_languages = ["en", "ru"]
        else:
            target_languages = ["ru", "en"]

    try:
        target_languages_dict = {}
        format_parts = []
        lang_to_json_key = {"ru": "russian", "en": "english", "id": "indonesian", "th": "thai"}
        json_key_to_lang = {v: k for k, v in lang_to_json_key.items()}
        lang_to_name = {"ru": "Russian", "en": "English", "id": "Indonesian", "th": "Thai"}

        for lang in target_languages:
            if not auto_mode and lang == source_lang:
                continue
            if lang in lang_to_json_key:
                key = lang_to_json_key[lang]
                target_languages_dict[key] = lang_to_name[lang]
                if auto_mode:
                    format_parts.append(f'"{key}": "translation_or_empty_if_source"')
                else:
                    format_parts.append(f'"{key}": "translation"')

        if not target_languages_dict:
            return translations

        languages_str = ", ".join(target_languages_dict.values())

        format_rules = tg_format.build_translation_rules(emojis=True, log=logger.info)
        if auto_mode:
            full_format = '{"detected_language": "iso (ru/en/id/th)", ' + ", ".join(format_parts) + "}"
            system_prompt = (
                "You are a professional translator.\n"
                "Detect the language of the input (return ISO code: ru/en/id/th).\n"
                f"Translate the text to these target languages: {languages_str}.\n"
                "IMPORTANT: If the detected source language matches one of the targets, "
                'leave that target translation as an empty string "" — do not translate same to same.\n'
                "Preserve meaning, tone, style, cultural nuances.\n\n"
                f"{format_rules}\n\n"
                f"Return JSON in this exact format:\n{full_format}"
            )
        else:
            format_str = "{" + ", ".join(format_parts) + "}"
            source_lang_name = lang_to_name.get(source_lang, "English")
            system_prompt = (
                f"You are a professional translator with expertise in {source_lang_name} and {languages_str}.\n"
                f"Your task is to translate the given {source_lang_name} text while:\n"
                "1. Preserving the original meaning and context\n"
                "2. Using natural, fluent language in the target languages\n"
                "3. Maintaining the tone and style of the original text\n"
                "4. Being attentive to cultural nuances\n"
                "5. Using appropriate idioms when applicable\n\n"
                f"{format_rules}\n\n"
                f"Return translations in this exact JSON format:\n{format_str}"
            )

        user_prompt = f"Translate this text with attention to context and cultural nuances: {text}"

        logger.info(
            f"🔄 [gpt-translate] mode={'auto' if auto_mode else 'known'} "
            f"source={source_lang or 'auto'} targets={target_languages} input_len={len(text)}"
        )

        import json as _json
        response = openai_client.chat.completions.create(
            model=config.TRANSLATE_MODEL,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            response_format={"type": "json_object"},
            timeout=20.0,
        )
        result = _json.loads(response.choices[0].message.content)

        usage = getattr(response, "usage", None)
        if usage:
            logger.info(f"  [gpt-translate] tokens in={usage.prompt_tokens} "
                        f"out={usage.completion_tokens} total={usage.total_tokens}")

        detected = (result.get("detected_language") or source_lang or "").lower()
        if auto_mode and detected:
            logger.info(f"  [gpt-translate] detected source language: {detected}")

        for json_key, lang_code in json_key_to_lang.items():
            if json_key in result and lang_code in target_languages:
                value = (result.get(json_key) or "").strip()
                if not value:
                    continue
                if auto_mode and detected and lang_code == detected:
                    continue
                rendered = tg_format.render_instagram(value)
                if not rendered:
                    continue
                if auto_mode and " ".join(rendered.split()).casefold() == " ".join(tg_format.strip_plain(text).split()).casefold():
                    continue
                translations[lang_code] = rendered

    except Exception as e:
        logger.error(f"Ошибка при переводе: {e}", exc_info=True)
        for lang in target_languages:
            if lang != source_lang and lang not in translations:
                translations[lang] = "Error during translation"

    return translations


# ─────────────────────────── TTS: текст → аудио ───────────────────────────
async def generate_audio(text: str, lang: str) -> bytes:
    """Генерирует аудио через gpt-4o-mini-tts. Возвращает MP3 bytes.
    ⚠️ Для Instagram MP3 надо перекодировать в m4a/AAC (см. main.py, этап голоса)."""
    try:
        voice = VOICES.get(lang, "onyx")
        instructions = TTS_INSTRUCTIONS.get(lang, "Speak clearly in the language of the text.")
        logger.info(f"TTS [{lang}] voice={voice}: {text[:80]}")
        response = openai_client.audio.speech.create(
            model=config.TTS_MODEL,
            voice=voice,
            input=text,
            instructions=instructions,
        )
        return response.content
    except Exception as e:
        logger.error(f"Ошибка генерации аудио: {e}", exc_info=True)
        raise
