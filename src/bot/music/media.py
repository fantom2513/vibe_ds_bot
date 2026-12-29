import asyncio
import ipaddress
import secrets
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO

import aiohttp
import discord
from aiohttp import web
from aiohttp.abc import AbstractResolver
from yarl import URL

_FILE_LIMIT = 25 * 1024 * 1024
_SESSION_LIMIT = 100 * 1024 * 1024
_TOTAL_LIMIT = 512 * 1024 * 1024
_SESSION_ENTRIES = 12
_TOTAL_ENTRIES = 128
_CHUNK = 64 * 1024
_ATTACHMENT_HOSTS = {"cdn.discordapp.com", "media.discordapp.net"}
_REDIRECTS = {301, 302, 303, 307, 308}
_MIME = {
    "audio/mpeg": ("mp3", "audio/mpeg"),
    "audio/mp3": ("mp3", "audio/mpeg"),
    "audio/flac": ("flac", "audio/flac"),
    "audio/x-flac": ("flac", "audio/flac"),
    "audio/ogg": ("ogg", "audio/ogg"),
    "application/ogg": ("ogg", "audio/ogg"),
    "audio/wav": ("wav", "audio/wav"),
    "audio/x-wav": ("wav", "audio/wav"),
    "audio/vnd.wave": ("wav", "audio/wav"),
}


class MediaError(Exception):
    """User-facing relay failure without upstream request details."""


def _public_address(value: str) -> bool:
    address = ipaddress.ip_address(value)
    if not address.is_global or address.is_multicast or address.is_reserved:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        return (
            address in ipaddress.IPv6Network("2000::/3")
            and address.sixtofour is None
            and address.teredo is None
            and address.scope_id is None
        )
    return True


class PublicResolver(AbstractResolver):
    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_UNSPEC) -> list[dict]:
        rows = await asyncio.get_running_loop().getaddrinfo(host, port, family=family, type=socket.SOCK_STREAM)
        if not rows or any(not _public_address(row[4][0]) for row in rows):
            raise OSError("Public media destination required")
        return [
            {
                "hostname": host, "host": address[0], "port": address[1],
                "family": resolved_family, "proto": protocol, "flags": socket.AI_NUMERICHOST,
            }
            for resolved_family, _, protocol, _, address in rows
        ]

    async def close(self) -> None:
        pass


def _open_error(attachment: bool) -> MediaError:
    if attachment:
        return MediaError("Не удалось открыть вложение. Загрузите файл ещё раз.")
    return MediaError("Не удалось открыть ссылку. Прикрепите аудиофайл или укажите прямую ссылку на него.")


def _validate_url(url: URL, attachment: bool) -> URL:
    try:
        host = url.raw_host
        if (
            url.scheme != "https" or not host or url.explicit_port not in (None, 443)
            or url.raw_user is not None or url.raw_password is not None
        ):
            raise ValueError
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            # Names resolved by PublicResolver must use DNS syntax and a fully qualified host.
            labels = host.rstrip(".").split(".")
            if len(labels) < 2 or any(
                not label or not label.isascii() or not label.replace("-", "").isalnum()
                or label.startswith("-") or label.endswith("-")
                for label in labels
            ):
                raise ValueError from None
        else:
            # aiohttp skips the resolver for IP literals.
            if not _public_address(str(address)):
                raise ValueError
        if attachment and (
            host not in _ATTACHMENT_HOSTS
            or not url.path.startswith(("/attachments/", "/ephemeral-attachments/"))
        ):
            raise ValueError
        if url.path.lower().endswith((".m3u", ".m3u8", ".pls", ".mpd", ".asx")):
            raise ValueError
    except ValueError:
        raise _open_error(attachment) from None
    return url.with_fragment(None)


def _mp3_frame(data: bytes) -> bool:
    return (
        len(data) >= 4 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0
        and data[1] & 0x18 != 0x08 and data[1] & 0x06 == 0x02
        and data[2] >> 4 not in (0, 15) and data[2] & 0x0C != 0x0C
    )


async def _audio_prefix(response: aiohttp.ClientResponse, kind: str, size: int | None = None) -> bytes:
    if size is not None and size < 12:
        raise MediaError("Аудиофайл слишком короткий.")
    try:
        prefix = await response.content.readexactly(12)
        if kind == "mp3":
            offset = 0
            if prefix.startswith(b"ID3"):
                tag_size = 0
                for byte in prefix[6:10]:
                    if byte & 0x80:
                        raise MediaError("Формат аудиофайла не поддерживается.")
                    tag_size = (tag_size << 7) | byte
                offset = 10 + tag_size + (10 if prefix[5] & 0x10 else 0)
                if offset > 512 * 1024 or (size is not None and offset + 4 > size):
                    raise MediaError("Слишком большой заголовок MP3.")
                remaining = offset + 4 - len(prefix)
                if remaining > 0:
                    prefix += await response.content.readexactly(remaining)
            valid = _mp3_frame(prefix[offset:])
        elif kind == "wav":
            valid = prefix.startswith(b"RIFF") and prefix[8:] == b"WAVE"
        elif kind == "flac":
            valid = prefix.startswith(b"fLaC")
        else:
            valid = prefix.startswith(b"OggS\x00")
    except asyncio.IncompleteReadError:
        valid = False
    if not valid:
        raise MediaError("Содержимое не соответствует формату аудио.")
    return prefix


@dataclass(frozen=True, slots=True)
class PreparedMedia:
    url: str
    title: str
    source: str
    is_stream: bool


@dataclass(slots=True)
class _Entry:
    scope: tuple[int, int]
    bytes: int = 0
    path: Path | None = None
    writer: BinaryIO | None = None
    origin: URL | None = field(default=None, repr=False)
    mime: str = ""
    published: PreparedMedia | None = None
    readers: set[asyncio.Task] = field(default_factory=set)


class MediaRelay:
    """Publishes validated audio on opaque URLs inside the Lavalink network."""

    def __init__(self, url: str, port: int, *, directory: Path | None = None) -> None:
        self._url = url.rstrip("/")
        self._port = port
        self._directory = directory
        self._temporary: TemporaryDirectory | None = None
        self._client: aiohttp.ClientSession | None = None
        self._runner: web.AppRunner | None = None
        self._entries: dict[str, _Entry] = {}

    async def start(self) -> None:
        try:
            if self._directory is None:
                self._temporary = TemporaryDirectory(prefix="music-media-")
            app = web.Application()
            app.router.add_get("/media/{token}", self._serve)
            self._runner = web.AppRunner(app, access_log=None, handler_cancellation=True)
            await self._runner.setup()
            await web.TCPSite(self._runner, "0.0.0.0", self._port).start()
            self._client = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False, limit=24),
                timeout=aiohttp.ClientTimeout(total=None, connect=10, sock_connect=10, sock_read=15),
                auto_decompress=False,
                cookie_jar=aiohttp.DummyCookieJar(),
                trust_env=False,
                headers={"Accept-Encoding": "identity"},
            )
        except (OSError, RuntimeError, ValueError):
            await self.close()
            raise MediaError("Сервис аудиофайлов недоступен.") from None

    async def close(self) -> None:
        for token in tuple(self._entries):
            self._discard(token)
        client, self._client = self._client, None
        if client is not None:
            await client.close()
        runner, self._runner = self._runner, None
        if runner is not None:
            await runner.cleanup()
        if self._temporary is not None:
            self._temporary.cleanup()
            self._temporary = None

    @asynccontextmanager
    async def _open(self, url: URL, *, attachment: bool) -> AsyncIterator[aiohttp.ClientResponse]:
        client = self._client
        if client is None:
            raise MediaError("Сервис аудиофайлов недоступен.")
        try:
            for _ in range(5):
                async with client.get(_validate_url(url, attachment), allow_redirects=False) as response:
                    if response.status in _REDIRECTS:
                        location = response.headers.get("Location")
                        if location:
                            url = url.join(URL(location, encoded=True))
                            continue
                    if response.status != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity":
                        raise _open_error(attachment)
                    yield response
                    return
        except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
            raise _open_error(attachment) from None
        raise _open_error(attachment)

    async def prepare(
        self, scope: tuple[int, int], url: str, *, attachment: discord.Attachment | None = None
    ) -> PreparedMedia:
        expected = None
        if attachment is not None:
            url = attachment.url
            expected = attachment.size
            if not 0 < expected <= _FILE_LIMIT:
                raise MediaError("Размер вложения должен быть от 1 байта до 25 МиБ.")
        try:
            origin = _validate_url(URL(url, encoded=True), attachment is not None)
        except ValueError:
            raise MediaError("Некорректная ссылка на аудио.") from None
        if (
            len(self._entries) >= _TOTAL_ENTRIES
            or sum(entry.scope == scope for entry in self._entries.values()) >= _SESSION_ENTRIES
        ):
            raise MediaError("Достигнут лимит аудиофайлов и радиопотоков.")
        if self._client is None:
            raise MediaError("Сервис аудиофайлов недоступен.")

        token = secrets.token_urlsafe(32)
        entry = self._entries[token] = _Entry(scope)
        try:
            async with asyncio.timeout(60):
                async with self._open(origin, attachment=attachment is not None) as response:
                    length = response.content_length
                    if expected is not None and length not in (None, expected):
                        raise MediaError("Размер ответа отличается от размера вложения.")
                    size = expected if expected is not None else length
                    if size is not None:
                        if size <= 0 or size > _FILE_LIMIT:
                            raise MediaError("Размер аудиофайла должен быть от 1 байта до 25 МиБ.")
                        self._reserve(token, entry, size)
                    kind, entry.mime = self._format(response, attachment=attachment)
                    prefix = await _audio_prefix(response, kind, size)
                    self._check(token, entry)
                    if size is None:
                        entry.origin = origin
                    else:
                        await self._download(token, entry, response, prefix, size)
            self._check(token, entry)
            source = "Вложение" if attachment is not None else ("Интернет-радио" if entry.origin else "HTTPS-аудио")
            title = attachment.filename if attachment is not None else source
            entry.published = PreparedMedia(f"{self._url}/media/{token}", title, source, entry.origin is not None)
            return entry.published
        except TimeoutError:
            raise MediaError("Получение аудио заняло слишком много времени.") from None
        finally:
            if entry.published is None:
                self._discard(token)

    @staticmethod
    def _format(response: aiohttp.ClientResponse, attachment: discord.Attachment | None = None) -> tuple[str, str]:
        media_format = _MIME.get(response.content_type)
        if media_format is None and attachment is not None and response.content_type == "application/octet-stream":
            extension = Path(attachment.filename).suffix.lower()
            media_format = {
                ".mp3": _MIME["audio/mpeg"], ".wav": _MIME["audio/wav"], ".flac": _MIME["audio/flac"],
                ".ogg": _MIME["audio/ogg"], ".opus": _MIME["audio/ogg"],
            }.get(extension)
        if media_format is None:
            raise MediaError("Поддерживаются прямые потоки и файлы MP3, WAV, FLAC и Ogg.")
        return media_format

    def _check(self, token: str, entry: _Entry) -> None:
        if self._entries.get(token) is not entry:
            raise MediaError("Музыкальная сессия завершилась.")

    def _reserve(self, token: str, entry: _Entry, size: int) -> None:
        self._check(token, entry)
        if (
            size + sum(item.bytes for item in self._entries.values() if item.scope == entry.scope) > _SESSION_LIMIT
            or size + sum(item.bytes for item in self._entries.values()) > _TOTAL_LIMIT
        ):
            raise MediaError("Недостаточно места для аудиофайла в музыкальной сессии.")
        entry.bytes = size

    async def _download(
        self, token: str, entry: _Entry, response: aiohttp.ClientResponse, prefix: bytes, size: int
    ) -> None:
        directory = self._directory
        if directory is None:
            assert self._temporary is not None
            directory = Path(self._temporary.name)
        path = directory / token
        try:
            with path.open("xb") as writer:
                entry.path = path
                entry.writer = writer
                count = len(prefix)
                if count > size:
                    raise MediaError("Ответ превышает заявленный размер аудиофайла.")
                writer.write(prefix)
                async for chunk in response.content.iter_chunked(_CHUNK):
                    self._check(token, entry)
                    count += len(chunk)
                    if count > size:
                        raise MediaError("Ответ превышает заявленный размер аудиофайла.")
                    writer.write(chunk)
                if count != size:
                    raise MediaError("Сервер прислал неполный аудиофайл.")
        except OSError:
            raise MediaError("Не удалось сохранить аудиофайл.") from None
        finally:
            entry.writer = None

    def get(self, url: str) -> PreparedMedia | None:
        entry = self._entries.get(url.rsplit("/", 1)[-1])
        if entry is None or entry.published is None or entry.published.url != url:
            return None
        return entry.published

    def discard(self, media: PreparedMedia) -> None:
        if self.get(media.url) is media:
            self._discard(media.url.rsplit("/", 1)[-1])

    def release(self, scope: tuple[int, int]) -> None:
        for token, entry in tuple(self._entries.items()):
            if entry.scope == scope:
                self._discard(token)

    def _discard(self, token: str) -> None:
        entry = self._entries.pop(token, None)
        if entry is None:
            return
        for reader in entry.readers:
            reader.cancel()
        if entry.writer is not None:
            entry.writer.close()
        if entry.path is not None:
            entry.path.unlink(missing_ok=True)

    async def _serve(self, request: web.Request) -> web.StreamResponse:
        token = request.match_info["token"]
        entry = self._entries.get(token)
        if entry is None or entry.published is None:
            raise web.HTTPNotFound()
        if entry.path is not None:
            return web.FileResponse(entry.path, headers={"Content-Type": entry.mime})
        if request.method == "HEAD":
            return web.Response(headers={"Content-Type": entry.mime})
        if len(entry.readers) >= 2:
            raise web.HTTPServiceUnavailable()
        task = asyncio.current_task()
        assert task is not None and entry.origin is not None
        entry.readers.add(task)
        outgoing = web.StreamResponse(headers={"Content-Type": entry.mime})
        outgoing.force_close()
        try:
            async with self._open(entry.origin, attachment=False) as incoming:
                kind, mime = self._format(incoming)
                if mime != entry.mime or incoming.content_length is not None:
                    raise MediaError("Формат радиопотока изменился.")
                prefix = await _audio_prefix(incoming, kind)
                try:
                    await outgoing.prepare(request)
                    await outgoing.write(prefix)
                except ConnectionError:
                    return outgoing
                async for chunk in incoming.content.iter_chunked(_CHUNK):
                    try:
                        await outgoing.write(chunk)
                    except ConnectionError:
                        return outgoing
        except MediaError:
            if not outgoing.prepared:
                raise web.HTTPBadGateway() from None
            # An upstream failure must not reach Lavalink as an ordinary end of track.
            if request.transport is not None:
                request.transport.abort()
        finally:
            entry.readers.discard(task)
        return outgoing
