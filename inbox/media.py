"""Медиа: скачивание из Telegram; расшифровка голосовых и видео, кадры через ffmpeg (общие для всех)."""
import asyncio
import logging
import subprocess
import threading
from datetime import datetime
from pathlib import Path

from telethon.tl.types import (
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    DocumentAttributeSticker,
    DocumentAttributeVideo,
    MessageMediaContact,
    MessageMediaDocument,
    MessageMediaGeo,
    MessageMediaGeoLive,
    MessageMediaPhoto,
    MessageMediaPoll,
    MessageMediaVenue,
    MessageMediaWebPage,
)

from . import config

log = logging.getLogger(__name__)

_whisper = None
_whisper_lock = threading.Lock()


def _get_whisper():
    global _whisper
    with _whisper_lock:
        if _whisper is None:
            from faster_whisper import WhisperModel

            log.info("Загружаю faster-whisper (%s, CPU, int8)...", config.WHISPER_MODEL)
            _whisper = WhisperModel(config.WHISPER_MODEL, device="cpu", compute_type="int8")
        return _whisper


def _decode_audio(path: Path):
    """Звук -> 16 кГц моно float32 через системный ffmpeg (без PyAV)."""
    import numpy as np

    r = subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(path),
         "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
        capture_output=True, timeout=600,
    )
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg: {r.stderr.decode(errors='replace')[-200:]}")
    return np.frombuffer(r.stdout, dtype=np.float32)


def transcribe(path: Path) -> str:
    audio = _decode_audio(path)
    if audio.size == 0:
        return ""
    model = _get_whisper()
    segments, info = model.transcribe(audio, vad_filter=True, beam_size=5)
    text = " ".join(s.text.strip() for s in segments).strip()
    log.info("Расшифровано %s (%s, %.0f c)", path.name, info.language, info.duration)
    return text


def video_frames(path: Path, n: int = 4) -> list[Path]:
    """3–5 кадров, равномерно по длительности."""
    try:
        dur = float(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30,
        ).stdout.strip() or 0)
    except (ValueError, subprocess.SubprocessError):
        dur = 0
    out = []
    for i in range(n):
        t = dur * (i + 0.5) / n if dur else i
        fp = path.with_name(f"{path.stem}_f{i + 1}.jpg")
        r = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", str(path),
             "-frames:v", "1", "-vf", "scale='min(1024,iw)':-2", str(fp)],
            capture_output=True, timeout=60,
        )
        if r.returncode == 0 and fp.exists():
            out.append(fp)
    return out


def _attr(doc, cls):
    return next((a for a in doc.attributes if isinstance(a, cls)), None)


def classify(msg) -> tuple[str | None, str | None]:
    """(вид медиа, текстовое описание без скачивания)."""
    m = msg.media
    if m is None:
        return None, None
    if isinstance(m, MessageMediaPhoto):
        return "photo", None
    if isinstance(m, MessageMediaWebPage):
        return None, None  # ссылка уже в тексте
    if isinstance(m, (MessageMediaGeo, MessageMediaGeoLive, MessageMediaVenue)):
        return "location", "[геопозиция]"
    if isinstance(m, MessageMediaContact):
        return "contact", f"[контакт: {m.first_name} {m.last_name}]".strip()
    if isinstance(m, MessageMediaPoll):
        return "poll", f"[опрос: {m.poll.question.text if hasattr(m.poll.question, 'text') else m.poll.question}]"
    if isinstance(m, MessageMediaDocument) and m.document:
        doc = m.document
        if _attr(doc, DocumentAttributeSticker):
            st = _attr(doc, DocumentAttributeSticker)
            return "sticker", f"[стикер {st.alt or ''}]".strip()
        audio = _attr(doc, DocumentAttributeAudio)
        if audio and audio.voice:
            return "voice", None
        if audio:  # музыка: только название
            title = " — ".join(x for x in (audio.performer, audio.title) if x)
            fn = _attr(doc, DocumentAttributeFilename)
            return "audio", f"[музыка: {title or (fn.file_name if fn else 'без названия')}]"
        video = _attr(doc, DocumentAttributeVideo)
        if video:
            return ("video_note" if video.round_message else "video"), None
        mime = doc.mime_type or ""
        if mime.startswith("image/") and mime != "image/gif":
            return "image", None
        fn = _attr(doc, DocumentAttributeFilename)
        return "document", f"[файл: {fn.file_name if fn else mime}, {doc.size // 1024} КБ]"
    return "other", "[вложение]"


async def process(client, msg) -> dict:
    """Скачивает медиа и готовит его для Claude.

    Возвращает dict: media_kind, media_path, media_text, frames (список путей).
    """
    kind, desc = classify(msg)
    res = {"media_kind": kind, "media_path": None, "media_text": desc, "frames": []}
    if kind not in ("photo", "image", "voice", "video", "video_note", "document"):
        return res

    size = getattr(getattr(msg.media, "document", None), "size", 0) or 0
    if size > config.MAX_DOWNLOAD_MB * 1024 * 1024:
        res["media_text"] = (desc or f"[{kind}]") + f" (не скачан, {size // (1024 * 1024)} МБ)"
        return res

    day = datetime.fromtimestamp(msg.date.timestamp()).strftime("%Y-%m-%d")
    folder = config.MEDIA_DIR / day
    folder.mkdir(parents=True, exist_ok=True)
    try:
        path = await client.download_media(msg, file=str(folder / f"{msg.chat_id}_{msg.id}"))
    except Exception as e:
        log.warning("Не скачалось медиа %s:%s: %s", msg.chat_id, msg.id, e)
        res["media_text"] = desc or f"[{kind}, не удалось скачать]"
        return res
    if not path:
        return res
    path = Path(path)
    res["media_path"] = str(path.relative_to(config.ROOT)) if path.is_relative_to(config.ROOT) else str(path)

    res.update(await postprocess(kind, path))
    return res


async def postprocess(kind: str, path: Path) -> dict:
    """Готовит скачанный файл для Claude: голос -> текст, видео -> текст + кадры.

    Общая часть для всех мессенджеров. Возвращает только изменённые поля
    (media_text, frames); для фото и документов — пустой dict.
    """
    res: dict = {}
    try:
        if kind == "voice":
            res["media_text"] = await asyncio.to_thread(transcribe, path)
        elif kind in ("video", "video_note"):
            text = await asyncio.to_thread(transcribe, path)
            frames = await asyncio.to_thread(video_frames, path, 4)
            res["media_text"] = text or "[в видео нет речи]"
            res["frames"] = [str(f) for f in frames]
    except Exception as e:
        log.exception("Ошибка обработки %s: %s", path.name, e)
        res["media_text"] = f"[{kind}, расшифровка не удалась]"
    return res
