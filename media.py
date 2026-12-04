"""
Turns Discord attachments/stickers/emojis/GIF embeds into parts Gemini can see or hear.
Everything is capped by size to keep RAM low on small free hosts.
"""
import asyncio
import io
import logging
import mimetypes
import os
import re
from collections import OrderedDict

import aiohttp
import discord
from google.genai import types

try:
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = 40_000_000
except Exception:  # Pillow is optional
    Image = None

log = logging.getLogger("seele.media")

MAX_BYTES = int(float(os.getenv("MAX_MEDIA_MB", "8")) * 1024 * 1024)
TOTAL_BYTES = int(float(os.getenv("MAX_MEDIA_TOTAL_MB", "16")) * 1024 * 1024)
MAX_ITEMS = int(os.getenv("MAX_MEDIA_ITEMS", "4"))

EMOJI_RE = re.compile(r"<(a?):(\w+):(\d+)>")
IMG_OK = {"image/png", "image/jpeg", "image/webp", "image/heic", "image/heif"}
VIDEO_OK = {"video/mp4", "video/mpeg", "video/mov", "video/avi", "video/x-flv",
            "video/mpg", "video/webm", "video/wmv", "video/3gpp"}
AUDIO_OK = {"audio/wav", "audio/mp3", "audio/aiff", "audio/aac", "audio/ogg", "audio/flac"}
MIME_FIX = {"video/quicktime": "video/mov", "audio/mpeg": "audio/mp3", "audio/x-wav": "audio/wav",
            "audio/wave": "audio/wav", "audio/x-flac": "audio/flac", "application/ogg": "audio/ogg"}
TEXT_EXT = {".txt", ".md", ".json", ".py", ".js", ".ts", ".csv", ".log", ".html", ".css", ".yaml",
            ".yml", ".xml", ".ini", ".java", ".c", ".cpp", ".cs", ".go", ".rs", ".sh", ".toml"}

_emoji_cache: "OrderedDict[str, bytes]" = OrderedDict()
_session = None


async def fetch(url: str, max_bytes: int = MAX_BYTES):
    """Download a URL with a hard size limit. Returns (bytes, content_type) or (None, None)."""
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
    try:
        async with _session.get(url) as r:
            if r.status != 200:
                return None, None
            if r.content_length and r.content_length > max_bytes:
                return None, None
            buf = bytearray()
            async for chunk in r.content.iter_chunked(65536):
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    return None, None
            ctype = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
            return bytes(buf), ctype
    except Exception as e:
        log.debug("Fetch failed for %s: %s", url, e)
        return None, None


def classify(ctype: str, filename: str):
    ctype = MIME_FIX.get(ctype, ctype)
    ext = os.path.splitext(filename.lower())[1]
    if ctype.startswith("image/"):
        return "image", ctype
    if ctype in VIDEO_OK:
        return "video", ctype
    if ctype in AUDIO_OK:
        return "audio", ctype
    if ctype == "application/pdf":
        return "pdf", ctype
    if ctype.startswith("text/") or ext in TEXT_EXT:
        return "text", ctype
    return None, ctype


def _prep_image(data: bytes, mime: str):
    """Shrink / convert images (GIF, BMP, huge photos) to something Gemini accepts."""
    if Image is None:
        return (data, mime) if mime in IMG_OK else (None, None)
    try:
        img = Image.open(io.BytesIO(data))
        w, h = img.size
        if mime in IMG_OK and len(data) < 2_000_000 and max(w, h) <= 2048:
            return data, mime
        img.seek(0)  # first frame of animated GIF/APNG
        img.thumbnail((1280, 1280))
        buf = io.BytesIO()
        if img.mode in ("RGBA", "LA", "P"):
            img.convert("RGBA").save(buf, "PNG")
            return buf.getvalue(), "image/png"
        img.convert("RGB").save(buf, "JPEG", quality=85)
        return buf.getvalue(), "image/jpeg"
    except Exception as e:
        log.debug("Image prep failed: %s", e)
        return (data, mime) if mime in IMG_OK else (None, None)


class Collector:
    def __init__(self):
        self.parts = []
        self.n = 0
        self.bytes = 0

    def room(self, size: int = 0) -> bool:
        return self.n < MAX_ITEMS and self.bytes + size <= TOTAL_BYTES

    def text(self, label: str):
        self.parts.append(types.Part(text=label))

    def media(self, label: str, data: bytes, mime: str, count: bool = True):
        self.parts.append(types.Part(text=label))
        self.parts.append(types.Part.from_bytes(data=data, mime_type=mime))
        self.bytes += len(data)
        if count:
            self.n += 1


async def _add_image_bytes(c: Collector, label: str, data: bytes, mime: str, count: bool = True):
    data, mime = await asyncio.to_thread(_prep_image, data, mime)
    if data and c.room(len(data)):
        c.media(label, data, mime, count)
    else:
        c.text(label + " (couldn't be viewed)")


async def _attachment(c: Collector, a: discord.Attachment, prefix: str):
    ctype = (a.content_type or mimetypes.guess_type(a.filename)[0] or "").split(";")[0].strip().lower()
    kind, mime = classify(ctype, a.filename)
    voice = getattr(a, "is_voice_message", lambda: False)()
    name = "voice message" if voice else a.filename
    label = f"{prefix}[{'voice message' if voice else (kind or 'file')}: {name}]"
    if kind is None:
        c.text(label + " (can't be opened)")
        return
    if a.size > MAX_BYTES or not c.room(a.size):
        c.text(label + " (too big or too many attachments to view)")
        return
    try:
        data = await a.read()
    except Exception as e:
        log.debug("Attachment read failed: %s", e)
        c.text(label + " (download failed)")
        return
    if kind == "image":
        await _add_image_bytes(c, label, data, mime)
    elif kind == "text":
        c.text(f"{label} contents:\n{data.decode('utf-8', 'replace')[:6000]}")
        c.n += 1
    else:  # video / audio / pdf
        c.media(label, data, mime)


async def _sticker(c: Collector, s, prefix: str):
    label = f"{prefix}[sticker: {s.name}]"
    ok = (discord.StickerFormatType.png, discord.StickerFormatType.apng)
    if s.format in ok and c.room():
        data, ctype = await fetch(str(s.url), 2 * 1024 * 1024)
        if data:
            await _add_image_bytes(c, label, data, "image/png")
            return
    c.text(label)


async def _embed(c: Collector, e: discord.Embed, prefix: str):
    if e.type not in ("gifv", "image") or not c.room():
        return
    url = (e.thumbnail.url if e.thumbnail else None) or (e.image.url if e.image else None)
    if not url and e.type == "image":
        url = e.url
    label = f"{prefix}[GIF/image{': ' + e.title if getattr(e, 'title', None) else ''}]"
    if url:
        data, ctype = await fetch(url, 4 * 1024 * 1024)
        if data:
            await _add_image_bytes(c, label, data, ctype or "image/png")
            return
    c.text(label + " (couldn't be viewed)")


async def _emoji(c: Collector, content: str, prefix: str):
    seen = set()
    for _anim, name, eid in EMOJI_RE.findall(content or ""):
        if eid in seen or len(seen) >= 3:
            continue
        seen.add(eid)
        data = _emoji_cache.get(eid)
        if data is None:
            data, _ = await fetch(f"https://cdn.discordapp.com/emojis/{eid}.png?size=64", 512 * 1024)
            if data:
                _emoji_cache[eid] = data
                while len(_emoji_cache) > 100:
                    _emoji_cache.popitem(last=False)
        if data and c.room(len(data)):
            c.media(f"{prefix}[custom emoji :{name}:]", data, "image/png", count=False)


async def _process(c: Collector, msg: discord.Message, prefix: str = ""):
    for a in msg.attachments:
        await _attachment(c, a, prefix)
    for s in msg.stickers:
        await _sticker(c, s, prefix)
    for e in msg.embeds:
        await _embed(c, e, prefix)
    await _emoji(c, msg.content, prefix)


async def collect(message: discord.Message) -> list:
    """All media Gemini should see for this message (its own + the message it replies to + forwards)."""
    c = Collector()
    try:
        await _process(c, message)
        ref = message.reference
        if ref and isinstance(ref.resolved, discord.Message) and not ref.resolved.author.bot:
            await _process(c, ref.resolved, "(from the message being replied to) ")
        for snap in getattr(message, "message_snapshots", None) or []:
            for a in getattr(snap, "attachments", None) or []:
                await _attachment(c, a, "(forwarded) ")
    except Exception as e:
        log.error("media error: %s", e)
    return c.parts


def has_media(msg: discord.Message) -> bool:
    return bool(msg.attachments or msg.stickers or any(e.type in ("gifv", "image") for e in msg.embeds))


def summarize(msg: discord.Message) -> str:
    kinds = []
    for a in msg.attachments:
        if getattr(a, "is_voice_message", lambda: False)():
            kinds.append("voice message")
            continue
        ctype = (a.content_type or mimetypes.guess_type(a.filename)[0] or "").split(";")[0].strip().lower()
        kind, _ = classify(ctype, a.filename)
        kinds.append(kind or "file")
    kinds += [f"sticker '{s.name}'" for s in msg.stickers]
    kinds += ["GIF" for e in msg.embeds if e.type == "gifv"]
    return f"[shared: {', '.join(kinds)}]" if kinds else ""
