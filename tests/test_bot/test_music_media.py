import asyncio
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientPayloadError, web
from aiohttp.test_utils import make_mocked_request

from src.bot.music import media
from src.bot.music.lavalink import LavalinkAudio
from src.bot.music.sources import SourceUnavailable, direct_media_url
from tests.test_bot import test_music_cog
from tests.test_bot.test_music_cog import interaction, invoke

_MP3 = b"\xff\xfb\x90\x64" + b"\x00" * 24
_URL = "https://audio.example.com/live?signature=secret-value"
music_bot = test_music_cog.music_bot


class Body:
    def __init__(self, payload, pause=None):
        self.payload = payload
        self.pause = pause

    async def readexactly(self, size):
        head, self.payload = self.payload[:size], self.payload[size:]
        if len(head) != size:
            raise asyncio.IncompleteReadError(head, size)
        return head

    async def iter_chunked(self, size):
        if self.pause is not None:
            started, resume = self.pause
            started.set()
            await resume.wait()
        while self.payload:
            chunk, self.payload = self.payload[:size], self.payload[size:]
            yield chunk


class Response:
    def __init__(self, payload=_MP3, *, length=None, mime="audio/mpeg", status=200, headers=None, pause=None):
        self.status = status
        self.headers = {} if headers is None else headers
        self.content_length = length
        self.content_type = mime
        self.content = Body(payload, pause)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass


class Client:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requested = []

    def get(self, url, *, allow_redirects):
        assert allow_redirects is False
        self.requested.append(str(url))
        return next(self.responses)

    async def close(self):
        pass


class Stream:
    def __init__(self, headers):
        self.headers = headers
        self.prepared = False
        self.data = bytearray()

    def force_close(self):
        pass

    async def prepare(self, request):
        self.prepared = True

    async def write(self, data):
        self.data.extend(data)


@pytest.fixture
def relay(tmp_path):
    return media.MediaRelay("http://bot-api:8010", 8010, directory=tmp_path)


@pytest.mark.asyncio
async def test_finite_audio_uses_private_seekable_file_and_revokes_by_scope(relay, tmp_path):
    relay._client = Client([Response(length=len(_MP3)), Response(length=len(_MP3))])
    first = await relay.prepare((9, 1), _URL)
    second = await relay.prepare((9, 2), _URL)
    assert first.url.startswith("http://bot-api:8010/media/")
    assert "secret-value" not in repr(first)
    assert first.url != second.url and not first.is_stream
    assert relay.get(first.url) is first
    assert relay.get(first.url.replace("bot-api", "outside.example.com")) is None
    response = await relay._serve(request(first))
    assert isinstance(response, web.FileResponse)
    assert response.headers["Content-Type"] == "audio/mpeg"
    assert len(list(tmp_path.iterdir())) == 2
    relay.release((9, 1))
    with pytest.raises(web.HTTPNotFound):
        await relay._serve(request(first))
    assert len(list(tmp_path.iterdir())) == 1
    await relay.close()
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_ephemeral_attachment_wav_is_downloaded_with_signed_url(relay, tmp_path):
    wav = b"RIFF" + b"\x00" * 4 + b"WAVE" + b"\x00" * 16
    url = "https://cdn.discordapp.com/ephemeral-attachments/10/20/audio.wav?ex=123&hm=secret"
    upload = SimpleNamespace(url=url, size=len(wav), filename="audio.wav")
    relay._client = Client([Response(wav, length=len(wav), mime="audio/wav")])
    result = await relay.prepare((9, 0), "", attachment=upload)
    assert relay._client.requested == [url]
    assert not result.is_stream and result.title == "audio.wav"
    assert next(tmp_path.iterdir()).read_bytes() == wav


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [
    "https://cdn.discordapp.com.evil.example/ephemeral-attachments/10/20/a.wav",
    "https://cdn.discordapp.com/ephemeral-attachments-extra/10/20/a.wav",
    "https://127.0.0.1/ephemeral-attachments/10/20/a.wav",
])
async def test_attachment_redirect_rejects_untrusted_target(relay, target):
    url = "https://cdn.discordapp.com/ephemeral-attachments/10/20/a.wav"
    upload = SimpleNamespace(url=url, size=28, filename="a.wav")
    relay._client = Client([Response(status=302, headers={"Location": target})])
    with pytest.raises(media.MediaError, match="Загрузите файл ещё раз"):
        await relay.prepare((9, 0), "", attachment=upload)
    assert relay._client.requested == [url]


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [403, 404])
async def test_expired_upload_prompts_reupload(relay, code):
    upload = SimpleNamespace(url="https://cdn.discordapp.com/attachments/10/20/song.mp3", size=28, filename="song.mp3")
    relay._client = Client([Response(status=code)])
    with pytest.raises(media.MediaError, match="Загрузите файл ещё раз"):
        await relay.prepare((9, 0), "", attachment=upload)


@pytest.mark.asyncio
async def test_attachment_uses_cdn_and_enforces_actual_size(relay, tmp_path):
    url = "https://cdn.discordapp.com/attachments/10/20/music.mp3?signature=secret-value"
    upload = SimpleNamespace(url=url, size=len(_MP3), filename="music.mp3")
    relay._client = Client([Response(_MP3 + b"overflow", mime="application/octet-stream")])
    with pytest.raises(media.MediaError, match="превышает заявленный размер"):
        await relay.prepare((9, 0), "", attachment=upload)
    assert relay._client.requested == [url]
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_pending_download_is_revoked_and_cannot_reappear(relay, tmp_path):
    started, resume = asyncio.Event(), asyncio.Event()
    relay._client = Client([Response(length=len(_MP3), pause=(started, resume))])
    task = asyncio.create_task(relay.prepare((9, 0), _URL))
    await started.wait()
    relay.release((9, 0))
    assert not list(tmp_path.iterdir())
    resume.set()
    with pytest.raises(media.MediaError, match="сессия завершилась"):
        await task
    assert not relay._entries


@pytest.mark.asyncio
async def test_session_reservation_applies_before_parallel_downloads(relay, monkeypatch):
    monkeypatch.setattr(media, "_SESSION_LIMIT", len(_MP3))
    started, resume = asyncio.Event(), asyncio.Event()
    relay._client = Client([
        Response(length=len(_MP3), pause=(started, resume)), Response(length=len(_MP3)), Response(length=len(_MP3)),
    ])
    task = asyncio.create_task(relay.prepare((9, 0), _URL))
    await started.wait()
    with pytest.raises(media.MediaError, match="Недостаточно места"):
        await relay.prepare((9, 0), _URL)
    resume.set()
    finished = await task
    relay.discard(finished)
    await relay.prepare((9, 0), _URL)


@pytest.mark.asyncio
async def test_bad_content_is_rejected_before_exposing_any_bytes(relay):
    relay._client = Client([Response(b"#EXTM3U\nhttps://audio.example.com/other.audio")])
    with pytest.raises(media.MediaError, match="Содержимое"):
        await relay.prepare((9, 0), _URL)
    assert not relay._entries


@pytest.mark.asyncio
async def test_radio_is_nonseekable_and_revalidates_before_each_get(relay):
    bad = Response(b"#EXTM3U\nhttps://audio.example.com/other.audio")
    relay._client = Client([Response(), bad])
    radio = await relay.prepare((9, 0), _URL)
    assert radio.is_stream
    head = await relay._serve(request(radio, "HEAD"))
    assert head.headers["Content-Type"] == "audio/mpeg"
    assert "Accept-Ranges" not in head.headers and head.content_length == 0
    with pytest.raises(web.HTTPBadGateway):
        await relay._serve(request(radio))
    assert relay._client.requested == [_URL, _URL]


@pytest.mark.asyncio
async def test_radio_relays_audio_without_upstream_headers(relay, monkeypatch):
    target = "https://station.example.com/stream?signature=another-secret"
    relay._client = Client([
        Response(status=302, headers={"Location": target}),
        Response(),
        Response(status=302, headers={"Location": target}),
        Response(headers={"Location": _URL, "Set-Cookie": "upstream=value"}),
    ])
    monkeypatch.setattr(media.web, "StreamResponse", Stream)
    radio = await relay.prepare((9, 0), _URL)
    incoming_request = request(radio)
    outgoing = await relay._serve(incoming_request)
    assert outgoing.data == _MP3
    assert outgoing.headers == {"Content-Type": "audio/mpeg"}
    assert relay._client.requested == [_URL, target, _URL, target]
    incoming_request.transport.abort.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError, ClientPayloadError, ConnectionResetError])
async def test_radio_aborts_started_response_on_upstream_failure(relay, monkeypatch, failure):
    class BrokenBody(Body):
        async def iter_chunked(self, size):
            async for chunk in super().iter_chunked(size):
                yield chunk
            raise failure

    broken = Response()
    broken.content = BrokenBody(_MP3)
    relay._client = Client([Response(), broken])
    monkeypatch.setattr(media.web, "StreamResponse", Stream)
    radio = await relay.prepare((9, 0), _URL)
    incoming_request = request(radio)
    outgoing = await relay._serve(incoming_request)
    assert outgoing.prepared and outgoing.data == _MP3
    incoming_request.transport.abort.assert_called_once_with()


@pytest.mark.asyncio
async def test_radio_ignores_disconnected_downstream_client(relay, monkeypatch):
    class ClosedStream(Stream):
        async def write(self, data):
            raise ConnectionResetError

    relay._client = Client([Response(), Response()])
    monkeypatch.setattr(media.web, "StreamResponse", ClosedStream)
    radio = await relay.prepare((9, 0), _URL)
    incoming_request = request(radio)
    await relay._serve(incoming_request)
    incoming_request.transport.abort.assert_not_called()


@pytest.mark.asyncio
async def test_redirect_to_nonpublic_is_never_requested(relay):
    relay._client = Client([Response(status=302, headers={"Location": "https://127.0.0.1/path"})])
    with pytest.raises(media.MediaError, match="Прикрепите аудиофайл"):
        await relay.prepare((9, 0), _URL)
    assert relay._client.requested == [_URL]


@pytest.mark.asyncio
async def test_public_resolver_returns_pinned_addresses_and_rejects_mixed_dns(monkeypatch):
    public = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443))
    private = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.22", 443))
    getaddrinfo = AsyncMock(side_effect=[[public], [public, private]])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)
    resolver = media.PublicResolver()
    assert (await resolver.resolve("audio.example.com", 443))[0]["host"] == "93.184.216.34"
    with pytest.raises(OSError, match="Public media"):
        await resolver.resolve("audio.example.com", 443)


@pytest.mark.parametrize("url", [
    "https://youtu.be/example", "https://www.youtube.com/watch?v=abcdefghijk",
    "https://soundcloud.com./artist/track", "https://artist.bandcamp.com/track/example",
    "https://open.spotify.com/track/example", "https://music.apple.com/album/example",
    "https://music.yandex.ru/track/123",
])
def test_provider_links_cannot_fall_through_to_media_relay(url):
    assert direct_media_url(url) is None


@pytest.mark.asyncio
async def test_adapter_loads_only_registered_relay_urls_and_disables_radio_seek(relay):
    relay._client = Client([Response()])
    radio = await relay.prepare((9, 0), _URL)
    adapter = LavalinkAudio("", "", media=relay)
    adapter._load = AsyncMock(return_value=[
        SimpleNamespace(source="http", uri=radio.url, raw_data={}, is_stream=False, length=123, is_seekable=True),
    ])
    track = await adapter.resolve_media(radio, 42)
    adapter._load.assert_awaited_once_with(radio.url)
    assert track.is_stream and not track.is_seekable and track.duration_ms is None
    assert (await adapter.refresh(track)).source_url == radio.url
    relay.release((9, 0))
    with pytest.raises(SourceUnavailable):
        await adapter.resolve_media(radio, 42)
    assert adapter._load.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["skip", "retry_exhausted"])
async def test_discord_attachment_reaches_queue_and_is_released(music_bot, relay, tmp_path, finish):
    bot, cog, audio = music_bot
    cog._media = cog.service.media = relay
    relay._client = Client([Response(length=len(_MP3))])
    adapter = LavalinkAudio("", "", media=relay)

    async def load(url):
        return [SimpleNamespace(source="http", uri=url, raw_data={}, is_stream=False, length=10, is_seekable=True)]

    adapter._load = AsyncMock(side_effect=load)
    audio.resolve_media = adapter.resolve_media
    audio.refresh = adapter.refresh
    attachment = SimpleNamespace(
        url="https://cdn.discordapp.com/attachments/10/20/song.mp3?signature=secret",
        size=len(_MP3),
        filename="song.mp3",
    )
    guild, room = SimpleNamespace(id=1), SimpleNamespace(id=2)
    play = interaction(guild, room)
    await invoke(bot, "play", play, attachment=attachment)
    play.response.defer.assert_awaited_once()
    assert "song.mp3" in play.followup.send.await_args.args[0]
    assert adapter._load.await_args.args[0].startswith("http://bot-api:8010/media/")
    assert list(tmp_path.iterdir())
    if finish == "skip":
        await invoke(bot, "skip", interaction(guild, room))
    else:
        session = cog.service.sessions[guild.id]
        await cog.service.track_failed(guild, session.current.id)
        assert session.current.retried
        assert list(tmp_path.iterdir())
        await cog.service.track_failed(guild, session.current.id)
        assert session.current is None
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_stop_during_download_revokes_it_before_new_session(music_bot, relay, tmp_path):
    bot, cog, audio = music_bot
    cog._media = cog.service.media = relay
    audio.resolve_media = AsyncMock()
    started, resume = asyncio.Event(), asyncio.Event()
    relay._client = Client([Response(length=len(_MP3), pause=(started, resume))])
    guild, room = SimpleNamespace(id=1), SimpleNamespace(id=2)
    await invoke(bot, "play", interaction(guild, room), query="First track")
    play = interaction(guild, room)
    command = asyncio.create_task(invoke(bot, "play", play, query=_URL))
    await started.wait()
    try:
        await invoke(bot, "stop", interaction(guild, room))
        assert not list(tmp_path.iterdir())
        await invoke(bot, "play", interaction(guild, room), query="New track")
    finally:
        resume.set()
        await command
    assert "сессия завершилась" in play.followup.send.await_args.args[0]
    audio.resolve_media.assert_not_awaited()
    assert not cog.service.sessions[guild.id].pending


def request(item, method="GET"):
    return make_mocked_request(method, f"/media/{Path(item.url).name}", match_info={"token": Path(item.url).name})
