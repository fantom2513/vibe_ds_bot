"""Visual metadata shared by the public player and private queue."""

import re
from unicodedata import normalize

from src.bot.music.session import Track


def track_parts(track: Track) -> tuple[str, str]:
    if track.source == "HTTPS-аудио":
        return "Аудиофайл", ""
    title = " ".join(normalize("NFKC", track.title).split())
    artist = " ".join((track.artist or "").split())
    if track.source == "YouTube":
        title = re.sub(r"\s*[\[(]official (music |lyric )?video[\])]\s*$", "", title, flags=re.I)
        parts = re.split(r"\s+[-–—]\s+", title, maxsplit=1)
        if len(parts) == 2 and 0 < len(parts[0]) <= 48 and parts[1]:
            artist, title = parts
            feature = re.split(r"\s+(?:ft\.|feat\.)\s+", title, maxsplit=1, flags=re.I)
            if len(feature) == 2:
                title, guests = feature
                artist = f"{artist} ft. {guests}"
        artist = artist.removesuffix(" - Topic")
    return title or "Без названия", artist if artist != title else ""
