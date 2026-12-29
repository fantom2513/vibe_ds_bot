import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Protocol
from urllib.parse import parse_qs, urlsplit

from src.bot.music.session import Track

_SAMPLE_ROOT = PurePosixPath("/opt/Lavalink/samples")
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_PLAYLIST_ID = re.compile(r"[A-Za-z0-9_-]{10,100}")
_SOUNDCLOUD_TRACK = re.compile(r"/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)/?")
_SOUNDCLOUD_SET = re.compile(r"/([A-Za-z0-9_-]+)/sets/([A-Za-z0-9_-]+)/?")
_BANDCAMP_HOST = re.compile(r"[a-z0-9][a-z0-9-]*\.bandcamp\.com")
_BANDCAMP_PATH = re.compile(r"/(track|album)/[a-zA-Z0-9_-]+/?")
_YOUTUBE = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
_SOUNDCLOUD = {"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com"}
_UNSUPPORTED = {
    "apple.com": "Apple Music",
    "deezer.com": "Deezer",
    "music.yandex.ru": "Яндекс Музыка",
    "music.yandex.com": "Яндекс Музыка",
    "spotify.com": "Spotify",
    "spotify.link": "Spotify",
    "tidal.com": "Tidal",
    "vk.com": "VK Музыка",
    "vk.ru": "VK Музыка",
    "vk.music": "VK Музыка",
}
SOURCE_LABELS = {
    "bandcamp": "Bandcamp",
    "local": "Локальный файл",
    "soundcloud": "SoundCloud",
    "youtube": "YouTube",
}


class UnsupportedSource(Exception):
    def __init__(self, provider: str | None = None) -> None:
        super().__init__(provider)
        self.provider = provider


class SourceUnavailable(Exception):
    def __init__(self, provider: str | None = None) -> None:
        super().__init__(provider)
        self.provider = provider


@dataclass(frozen=True, slots=True)
class Lookup:
    value: str
    source: str
    exact: bool = False
    playlist: bool = False


class Playable(Protocol):
    @property
    def raw_data(self) -> dict: ...
    @property
    def title(self) -> str: ...
    @property
    def author(self) -> str: ...
    @property
    def is_stream(self) -> bool: ...
    @property
    def length(self) -> int: ...
    @property
    def is_seekable(self) -> bool: ...
    @property
    def uri(self) -> str | None: ...
    @property
    def source(self) -> str: ...


@dataclass(frozen=True, slots=True)
class Playlist:
    tracks: Sequence[Playable]


@dataclass(frozen=True, slots=True)
class Candidate:
    playable: Playable
    lookup: Lookup


@dataclass(frozen=True, slots=True)
class Results:
    candidates: tuple[Candidate, ...] = ()
    playlist: bool = False
    unavailable: int = 0


@dataclass(frozen=True, slots=True)
class TrackResults:
    tracks: tuple[Track, ...]
    playlist: bool = False
    unavailable: int = 0


def _unwrap_query(query: str) -> str:
    query = query.strip()
    if query.startswith("<") and query.endswith(">"):
        query = query[1:-1]
    if re.match(r"^[\w.-]+\.[a-zA-Z]{2,}(?:[/?:#]|$)", query):
        return f"https://{query}"
    return query


def direct_media_url(query: str) -> str | None:
    query = _unwrap_query(query)
    try:
        url = urlsplit(query)
    except ValueError:
        return None
    if url.scheme != "https" or url.hostname is None:
        return None
    host = url.hostname.rstrip(".")
    domains = (*_UNSUPPORTED, "youtube.com", "youtu.be", "soundcloud.com", "bandcamp.com")
    if any(host == domain or host.endswith(f".{domain}") for domain in domains):
        return None
    return query


def source_lookups(query: str, sample_path: str) -> tuple[Lookup, ...]:
    query = query.strip()
    if not query:
        return ()
    if query.casefold() == "sample":
        path = PurePosixPath(sample_path)
        if _SAMPLE_ROOT not in path.parents or ".." in path.parts:
            raise UnsupportedSource()
        return (Lookup(str(path), "local", exact=True),)

    # Discord users may paste URL markup or a bare host. Neither is text search.
    query = _unwrap_query(query)
    try:
        url = urlsplit(query)
    except ValueError as exc:
        raise UnsupportedSource() from exc

    if not (url.scheme or url.netloc or "://" in query):
        return tuple(Lookup(f"{prefix}:{query}", source) for prefix, source in (
            ("ytsearch", "youtube"), ("scsearch", "soundcloud"),
        ))

    if url.scheme not in {"https", "http"} or url.hostname is None or url.netloc.lower() != url.hostname:
        raise UnsupportedSource()
    provider = next(
        (label for domain, label in _UNSUPPORTED.items() if url.hostname == domain or url.hostname.endswith(f".{domain}")),
        None,
    )
    if provider is not None:
        raise UnsupportedSource(provider)
    return (_provider_lookup(url.hostname, url.path, parse_qs(url.query, keep_blank_values=True)),)


def playlist_options(query: str) -> tuple[str, str | None] | None:
    """Return the canonical collection and optional video selected in the link."""
    try:
        lookups = source_lookups(query, "")
    except UnsupportedSource:
        return None
    if len(lookups) != 1:
        return None
    lookup = lookups[0]
    if lookup.playlist:
        return lookup.value, None
    if lookup.source != "youtube":
        return None
    lists = parse_qs(urlsplit(_unwrap_query(query)).query, keep_blank_values=True).get("list", [])
    if len(lists) != 1 or not _PLAYLIST_ID.fullmatch(lists[0]):
        return None
    return f"https://www.youtube.com/playlist?list={lists[0]}", lookup.value


def _provider_lookup(host: str, path: str, params: dict[str, list[str]]) -> Lookup:
    if host in _YOUTUBE or host == "youtu.be":
        path = path.rstrip("/")
        video_ids = []
        if host == "youtu.be":
            video_ids = [path.removeprefix("/")]
        elif path == "/watch":
            video_ids = params.get("v", [])
        elif path.startswith(("/shorts/", "/live/", "/embed/")):
            video_ids = [path.rsplit("/", 1)[-1]] if path.count("/") == 2 else []
        elif path == "/playlist":
            lists = params.get("list", [])
            if len(lists) == 1 and _PLAYLIST_ID.fullmatch(lists[0]):
                return Lookup(f"https://www.youtube.com/playlist?list={lists[0]}", "youtube", exact=True, playlist=True)
        if len(video_ids) == 1 and _VIDEO_ID.fullmatch(video_ids[0]):
            return Lookup(f"https://www.youtube.com/watch?v={video_ids[0]}", "youtube", exact=True)
        raise UnsupportedSource("YouTube")

    if host in _SOUNDCLOUD:
        prefix = "/".join(path.split("/")[:2]).lower()
        if prefix not in {"/sets", "/redirect", "/discover", "/search", "/stream", "/charts", "/you"}:
            if _SOUNDCLOUD_SET.fullmatch(path):
                return Lookup(f"https://soundcloud.com{path.rstrip('/')}", "soundcloud", exact=True, playlist=True)
            match = _SOUNDCLOUD_TRACK.fullmatch(path)
            if match and match[2].lower() not in {"albums", "likes", "popular-tracks", "reposts", "sets", "tracks"}:
                return Lookup(f"https://soundcloud.com{path.rstrip('/')}", "soundcloud", exact=True)
        raise UnsupportedSource("SoundCloud")

    if _BANDCAMP_HOST.fullmatch(host):
        match = _BANDCAMP_PATH.fullmatch(path)
        if match:
            return Lookup(f"https://{host}{path.rstrip('/')}", "bandcamp", exact=True, playlist=match[1] == "album")
        raise UnsupportedSource("Bandcamp")

    raise UnsupportedSource()


def _identity(playable: Playable, lookup: Lookup) -> Lookup | None:
    if playable.source != lookup.source:
        return None
    if lookup.source == "local":
        return lookup
    if playable.uri is None:
        return None
    try:
        (identity,) = source_lookups(playable.uri, "")
    except (UnsupportedSource, ValueError):
        return None
    if identity.source == lookup.source and identity.exact and not identity.playlist:
        return identity
    return None


Load = Callable[[str], Awaitable[Sequence[Playable] | Playlist]]


async def find_sources(lookups: Sequence[Lookup], load: Load, *, limit: int) -> Results:
    error = None
    for lookup in lookups:
        try:
            loaded = await load(lookup.value)
        except SourceUnavailable as exc:
            error = exc
            if lookup.exact:
                raise SourceUnavailable(SOURCE_LABELS[lookup.source]) from exc
            continue

        if lookup.playlist and isinstance(loaded, Playlist):
            candidates = tuple(
                Candidate(item, identity)
                for item in loaded.tracks
                if (identity := _identity(item, lookup)) is not None
            )
            return Results(candidates, playlist=True, unavailable=len(loaded.tracks) - len(candidates))
        if lookup.playlist or isinstance(loaded, Playlist) or (lookup.exact and len(loaded) != 1):
            if lookup.exact:
                raise SourceUnavailable(SOURCE_LABELS[lookup.source])
            continue
        candidates = []
        for item in loaded:
            identity = _identity(item, lookup)
            if identity is not None and (not lookup.exact or identity == lookup):
                candidates.append(Candidate(item, identity))
                if len(candidates) == limit:
                    break
        if candidates:
            return Results(tuple(candidates))
        if lookup.exact:
            raise SourceUnavailable(SOURCE_LABELS[lookup.source])

    if error is not None:
        raise SourceUnavailable() from error
    return Results()
