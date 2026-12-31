import asyncio
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

import discord
from fastapi import HTTPException

from src.bot.music.lavalink import AudioUnavailable
from src.bot.music.service import MusicService
from src.bot.music.session import MusicSession, PlaybackAttempt, Track
from src.bot.music.sources import SourceUnavailable, UnsupportedSource, playlist_options, source_lookups

if TYPE_CHECKING:
    from src.bot.client import VoiceBot


PLAY_SECONDS = 30


@dataclass(slots=True)
class TestPlayback:
    guild: discord.Guild
    service: MusicService
    session: MusicSession
    attempt: PlaybackAttempt
    deadline: float
    timer: asyncio.Task[None] | None = None


class MusicDebug:
    """Runs a short, isolated MusicService session for the configured guild."""

    def __init__(self, bot: "VoiceBot") -> None:
        self._bot = bot
        self._lock = asyncio.Lock()
        self._test: TestPlayback | None = None
        self._events: deque[str] = deque(maxlen=50)
        self._stage = "idle"
        self._last_playback: dict = {}
        self._closed = False

    def _record(self, stage: str) -> None:
        self._stage = stage
        self._events.append(stage)

    def playback(self) -> dict:
        test = self._test
        if test is None:
            return {**self._last_playback, "stage": self._stage, "active": False}
        session = test.session
        started = session.position_attempt is not None and session.position_attempt[0] == test.attempt.id
        progressing = session.progress_attempt == test.attempt.id
        active = not session.ended and session.current is test.attempt
        stage = self._stage
        if session.debug_disconnect_failed:
            stage = "disconnect_failed"
        elif session.ended:
            stage = "disconnected"
        elif session.debug_failure is not None:
            stage = "playback_failed"
        elif session.current is None:
            stage = "track_ended"
        elif session.recovery_deadline is not None:
            stage = "recovering"
        elif progressing:
            stage = "progress_confirmed"
        elif started:
            stage = "track_started"
        return {
            "stage": stage,
            "active": active,
            "channel_id": session.channel_id,
            "source": test.attempt.track.source,
            "track_started": started,
            "progress_confirmed": progressing,
            "position_ms": session.position_ms if active else None,
            "failure": session.debug_failure[1] if session.debug_failure is not None else None,
        }

    def logs(self) -> dict:
        return {"events": list(self._events), "playback": self.playback()}

    async def play(self, channel_id: int, query: str) -> dict:
        try:
            (lookup,) = source_lookups(query, "")
            if not lookup.exact or lookup.source == "local" or playlist_options(query) is not None:
                raise UnsupportedSource()
        except (UnsupportedSource, ValueError):
            raise HTTPException(422, "A single supported track link is required") from None

        async with self._lock:
            if self._closed:
                raise HTTPException(503, "Music diagnostics are shutting down")
            guild_id = self._bot.guild_id
            guild = self._bot.get_guild(guild_id) if guild_id is not None else None
            cog = self._bot.get_cog("Music")
            if guild is None or guild.me is None or cog is None:
                raise HTTPException(503, "Music or the configured guild is unavailable")
            channel = guild.get_channel(channel_id)
            if not isinstance(channel, discord.VoiceChannel):
                raise HTTPException(404, "Voice channel not found in configured guild")
            service = cog.service
            async with service.locks[guild.id]:
                self._check_room(service, guild, channel)
            if self._test is not None:
                await self._stop("session_ended")
            self._events.clear()
            self._last_playback = {}
            self._record("resolving")
            try:
                result = await service.audio.resolve(lookup.value, guild.me.id, limit=1)
            except SourceUnavailable:
                self._record("source_unavailable")
                raise HTTPException(422, "Track could not be resolved") from None
            except AudioUnavailable:
                self._record("audio_unavailable")
                raise HTTPException(503, "Audio transport unavailable") from None
            if result.playlist or len(result.tracks) != 1:
                self._record("source_unavailable")
                raise HTTPException(422, "Track could not be resolved")
            self._record("track_resolved")
            async with service.locks[guild.id]:
                self._check_room(service, guild, channel)
                await self._start(service, guild, channel, result.tracks[0])
            return self.playback()

    @staticmethod
    def _check_room(service: MusicService, guild: discord.Guild, channel: discord.VoiceChannel) -> None:
        if guild.id in service.sessions or guild.voice_client is not None:
            raise HTTPException(409, "The bot already has a voice session")
        if not any(not member.bot for member in channel.members):
            raise HTTPException(409, "The voice channel needs a human listener")

    async def _start(
        self, service: MusicService, guild: discord.Guild, channel: discord.VoiceChannel, track: Track,
    ) -> None:
        deadline = asyncio.get_running_loop().time() + PLAY_SECONDS
        self._record("connecting")
        try:
            connection = await service.audio.connect(guild, channel)
        except AudioUnavailable:
            self._record("connection_failed")
            raise HTTPException(503, "Voice connection failed") from None
        if connection is None:
            self._record("connection_unavailable")
            raise HTTPException(409, "Could not obtain an isolated voice connection")
        if service.current_room(guild) != channel or not any(not member.bot for member in channel.members):
            try:
                await service.audio.disconnect(guild, connection)
            except AudioUnavailable:
                self._record("disconnect_failed")
                raise HTTPException(503, "Voice disconnect failed") from None
            self._record("room_changed")
            raise HTTPException(409, "Voice channel changed during connection")

        self._record("voice_connected")
        session = service.create(guild, channel, connection, debug=True)
        session.enqueue(track)
        attempt = session.start_next()
        assert attempt is not None
        test = self._test = TestPlayback(guild, service, session, attempt, deadline)
        try:
            async with asyncio.timeout_at(deadline):
                await service.play_attempt(guild, session, attempt)
        except (AudioUnavailable, TimeoutError):
            await service.end(guild, session)
            self._test = None
            self._record("start_failed")
            raise HTTPException(503, "Audio transport could not start the track") from None
        except asyncio.CancelledError:
            await service.end(guild, session)
            self._test = None
            self._record("cancelled")
            raise
        self._record("play_requested")
        test.timer = asyncio.create_task(self._auto_stop(test))

    async def _auto_stop(self, test: TestPlayback) -> None:
        await asyncio.sleep(max(0, test.deadline - asyncio.get_running_loop().time()))
        async with self._lock:
            if self._test is test:
                await self._stop("auto_stopped")

    async def _stop(self, stage: str) -> bool:
        test = self._test
        if test is None:
            return False
        service, guild, session = test.service, test.guild, test.session
        async with service.locks[guild.id]:
            owned = service.sessions.get(guild.id) is session
            self._last_playback = self.playback()
            self._last_playback["result"] = self._last_playback["stage"]
            if owned:
                await service.end(guild, session)
            self._test = None
            if test.timer is not None and test.timer is not asyncio.current_task():
                test.timer.cancel()
            if session.debug_disconnect_failed:
                self._record("disconnect_failed")
                return False
            self._record(stage if owned else "session_ended")
        return owned

    async def stop(self) -> dict:
        async with self._lock:
            return {"stopped": await self._stop("stopped")}

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            await self._stop("closed")
