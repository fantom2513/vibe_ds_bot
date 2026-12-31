"""Render the compact /play card at double resolution for Discord."""

import io
import re
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path

import aiohttp
import discord
from PIL import Image, ImageDraw, ImageFont, ImageOps

from src.bot.music.display import track_parts
from src.bot.music.session import Track

_FONT_DIR = Path(find_spec("matplotlib").origin).parent / "mpl-data/fonts/ttf"
_THUMBNAIL = re.compile(r"https://i[1-4]?\.ytimg\.com/vi(?:_webp)?/[\w-]{11}/[\w-]+\.(?:jpg|webp)")
_MUTED = "#c3c6d1"


async def fetch_cover(url: str | None) -> bytes | None:
    if not url or not _THUMBNAIL.fullmatch(url):
        return None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2)) as client:
            async with client.get(url, allow_redirects=False) as response:
                if response.status == 200 and response.content_type in ("image/jpeg", "image/webp"):
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(32768):
                        data.extend(chunk)
                        if len(data) > 512 * 1024:
                            return None
                    return bytes(data)
    except (aiohttp.ClientError, TimeoutError):
        pass
    return None


@lru_cache(maxsize=12)
def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(_FONT_DIR / ("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf")), size)


def _fit(text: str, font: ImageFont.FreeTypeFont, width: int) -> str:
    text = text[:256]
    if font.getlength(text) <= width:
        return text
    left, right = 0, len(text)
    while left + 1 < right:
        middle = (left + right) // 2
        if font.getlength(text[:middle] + "…") <= width:
            left = middle
        else:
            right = middle
    return text[:left].rstrip() + "…"


def _cover(data: bytes | None) -> Image.Image:
    if data:
        try:
            with Image.open(io.BytesIO(data), formats=["JPEG", "WEBP"]) as img:
                if img.width * img.height <= 4_000_000:
                    return ImageOps.fit(img.convert("RGB"), (224, 224))
        except (OSError, ValueError, Image.DecompressionBombError):
            pass
    # Sunset artwork from the agreed mock-up, also used for tracks without a cover.
    image = Image.new("RGB", (224, 224))
    pen = ImageDraw.Draw(image)
    stops = [(0, (17, 23, 53)), (103, (135, 80, 207)), (144, (255, 185, 130)), (223, (48, 36, 100))]
    for (a, low), (b, high) in zip(stops, stops[1:]):
        for y in range(a, b + 1):
            pen.line((0, y, 224, y), tuple(x + (z - x) * (y - a) // (b - a) for x, z in zip(low, high)))
    for i in range(24):
        x, y = i * 83 % 222, i * i * 11 % 76
        pen.ellipse((x, y, x + 2, y + 2), fill="white")
    pen.ellipse((126, 54, 184, 112), fill="#fff4d6")
    pen.polygon([(0, 115), (45, 80), (109, 133), (150, 103), (179, 132), (224, 90), (224, 149), (0, 149)], "#364368")
    pen.polygon([(0, 152), (0, 120), (32, 113), (116, 150), (224, 116), (224, 150)], "#17233f")
    pen.polygon([(0, 145), (88, 169), (41, 183), (161, 224), (0, 224)], "#10182d")
    pen.polygon([(224, 153), (159, 166), (205, 182), (173, 195), (224, 183)], "#10182d")
    for x, y, width in [(122, 157, 36), (134, 166, 25), (104, 173, 39), (130, 182, 11), (113, 194, 19)]:
        pen.line((x, y, x + width, y), "#fff5ca", 2)
    return image


def player_card(track: Track, following: Track | None, state: str, position: int, artwork: bytes | None) -> discord.File:
    from src.bot.cogs.music import elapsed

    image = Image.new("RGB", (960, 372), "#24252a")
    pen = ImageDraw.Draw(image)
    mask = Image.new("L", (224, 224))
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, 223, 223), 16, fill=255)
    image.paste(_cover(artwork), (32, 32), mask)
    title, artist = track_parts(track)
    pen.text((288, 33), state.upper(), "#80e3bf", _font(23, True), anchor="lt")
    pen.text((286, 75), _fit(title, _font(43, True), 640), "white", _font(43, True), anchor="lt")
    subtitle = artist or track.source
    if _font(29).getlength(subtitle[:256]) > 640:
        subtitle = subtitle.split(" ft. ", 1)[0]
    pen.text((288, 135), _fit(subtitle, _font(29), 640), _MUTED, _font(29), anchor="lt")
    timing = "Прямой эфир" if track.is_stream else elapsed(position)
    if track.duration_ms and not track.is_stream:
        pos = max(0, min(position, track.duration_ms))
        right = 288 + 640 * pos // track.duration_ms
        pen.rounded_rectangle((288, 195, 928, 205), 5, "#4a4b53")
        if right > 288:
            pen.rounded_rectangle((288, 195, right, 205), 5, "#a7afff")
        timing = elapsed(pos)
        pen.text((928, 226), elapsed(track.duration_ms), _MUTED, _font(25), anchor="rt")
    pen.text((288, 226), timing, _MUTED, _font(25), anchor="lt")
    pen.line((32, 284, 928, 284), "#404147", 2)
    next_line = " · ".join(filter(None, track_parts(following))) if following else "Очередь пуста"
    pen.text((32, 316), "Далее", _MUTED, _font(27), anchor="lt")
    pen.text((148, 316), _fit(next_line, _font(27), 780), "#eef0f6", _font(27), anchor="lt")
    buf = io.BytesIO()
    image.save(buf, format="PNG", compress_level=2)
    buf.seek(0)
    description = f"{state} · {title[:250]} · {artist[:120]} · {timing} · Далее: {next_line[:300]}"
    return discord.File(buf, filename="player.png", description=description)
