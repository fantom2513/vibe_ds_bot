"""Probe Lavalink HTTP playback with a local WAV, without Discord voice."""

import asyncio
import io
import math
import os
import struct
import subprocess
import uuid
import wave

import aiohttp
from aiohttp import web

GUILD_ID = "1"
PORT = 18050


def make_wav() -> bytes:
    sample_rate = 16_000
    pcm = b"".join(
        struct.pack("<h", round(5_000 * math.sin(math.tau * 440 * index / sample_rate)))
        for index in range(sample_rate // 5)
    )
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    return output.getvalue()


class Fixture:
    def __init__(self) -> None:
        self.wav = make_wav()
        self.playback = set()
        self.read = asyncio.Event()
        self.forbidden = asyncio.Event()

    async def serve(self, request: web.Request) -> web.Response:
        case = request.match_info["case"]
        if case in self.playback and case == "forbidden":
            self.forbidden.set()
            return web.Response(status=403)
        if case in self.playback and request.method == "GET":
            response = web.Response(body=self.wav, content_type="audio/wav")
            await response.prepare(request)
            await response.write_eof()
            self.read.set()
            return response
        return web.Response(body=self.wav, content_type="audio/wav")


async def connect(session: aiohttp.ClientSession, base: str) -> aiohttp.ClientWebSocketResponse:
    async with asyncio.timeout(90):
        while True:
            try:
                return await session.ws_connect(
                    f"{base}/v4/websocket",
                    headers={"User-Id": "1", "Client-Name": "VibeProbe/1.0"},
                )
            except aiohttp.ClientConnectionError:
                await asyncio.sleep(1)


async def load_track(session: aiohttp.ClientSession, base: str, url: str) -> str:
    async with session.get(f"{base}/v4/loadtracks", params={"identifier": url}) as response:
        response.raise_for_status()
        payload = await response.json()
    assert payload["loadType"] == "track", f"Expected track metadata, got {payload['loadType']}"
    track = payload["data"]
    info = track["info"]
    assert info["sourceName"] == "http" and info["uri"] == url, info
    assert info["length"] == 200 and not info["isStream"], info
    assert track["encoded"], "Missing encoded track"
    return track["encoded"]


async def observe(
    ws: aiohttp.ClientWebSocketResponse, track: str, *, readable_track: str | None
) -> None:
    readable = track if readable_track is None else readable_track
    expected = "TrackStartEvent"
    try:
        async with asyncio.timeout(15):
            while True:
                event = await ws.receive_json()
                if event.get("guildId") != GUILD_ID:
                    continue
                kind = event.get("type")
                event_track = (event.get("track") or {}).get("encoded")
                if kind == "TrackExceptionEvent":
                    if event_track == readable:
                        raise AssertionError(f"Readable WAV raised an exception: {event['exception']}")
                    if event_track == track and expected == "TrackStartEvent":
                        raise AssertionError("HTTP 403 raised TrackExceptionEvent before TrackStartEvent")
                if event_track != track or kind != expected:
                    continue
                if readable_track is None or expected == "TrackExceptionEvent":
                    return
                expected = "TrackExceptionEvent"
    except TimeoutError:
        raise AssertionError(f"Missing Lavalink event: {expected}") from None


async def play(
    session: aiohttp.ClientSession,
    ws: aiohttp.ClientWebSocketResponse,
    base: str,
    player: str,
    fixture: Fixture,
    fixture_url: str,
) -> None:
    readable_track = None
    for case, served in (("readable", fixture.read), ("forbidden", fixture.forbidden)):
        track = await load_track(session, base, f"{fixture_url}/{case}.wav")
        # Metadata probing must succeed before the server switches its playback response.
        fixture.playback.add(case)
        async with session.patch(player, json={"track": {"encoded": track}}) as response:
            response.raise_for_status()
        await observe(ws, track, readable_track=readable_track)
        await asyncio.wait_for(served.wait(), timeout=15)
        if case == "readable":
            readable_track = track
        print(f"PASS {case}: metadata, playback HTTP request and expected Lavalink events")


async def main() -> None:
    base = os.environ.get("LAVALINK_URL", "http://lavalink:2333").rstrip("/")
    fixture_base = os.environ.get("MUSIC_STREAM_FIXTURE_URL", f"http://bot-api:{PORT}").rstrip("/")
    fixture = Fixture()
    decoded = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "wav", "-i", "pipe:0", "-f", "s16le", "pipe:1"],
        input=fixture.wav,
        stdout=subprocess.PIPE,
        timeout=10,
        check=True,
    )
    assert any(decoded.stdout), "FFmpeg decoded no non-silent PCM from the fixture"
    path = f"/music-stream-{uuid.uuid4().hex}"
    app = web.Application()
    app.router.add_get(f"{path}/{{case:readable|forbidden}}.wav", fixture.serve)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "0.0.0.0", PORT).start()
        async with aiohttp.ClientSession(
            headers={"Authorization": os.environ["LAVALINK_PASSWORD"]},
            timeout=aiohttp.ClientTimeout(total=15, connect=5),
        ) as session:
            ws = await connect(session, base)
            async with ws:
                async with asyncio.timeout(15):
                    while (ready := await ws.receive_json()).get("op") != "ready":
                        pass
                player = f"{base}/v4/sessions/{ready['sessionId']}/players/{GUILD_ID}"
                try:
                    await play(session, ws, base, player, fixture, f"{fixture_base}{path}")
                finally:
                    async with session.delete(player) as response:
                        if response.status != 404:
                            response.raise_for_status()
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
