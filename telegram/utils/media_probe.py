"""Проверка аудиопотока в скачанном медиафайле."""

import asyncio
import json
import logging
from pathlib import Path
import subprocess

logger = logging.getLogger(__name__)
_STREAM_TYPES = {"audio", "video", "subtitle", "data", "attachment"}


def _has_audio_stream(path: str | Path) -> bool:
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-protocol_whitelist", "file",
                "-show_entries", "stream=codec_type", "-of", "json", "-i", str(path),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=4,
        )
        output = json.loads(result.stdout)
        streams = output.get("streams") if isinstance(output, dict) else None
        if not isinstance(streams, list) or any(
            not isinstance(stream, dict)
            or not isinstance(stream.get("codec_type"), str)
            or stream["codec_type"] not in _STREAM_TYPES
            for stream in streams
        ):
            raise ValueError("Неизвестный формат списка потоков")
        return any(stream["codec_type"] == "audio" for stream in streams)
    except (OSError, subprocess.SubprocessError, ValueError):
        logger.warning("ffprobe не смог проверить аудиопоток — продолжаю расшифровку")
        return True


async def has_audio_stream(path: str | Path) -> bool:
    """Возвращает False только при успешной проверке файла без аудиопотока."""
    return await asyncio.to_thread(_has_audio_stream, path)
