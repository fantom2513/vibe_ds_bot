import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from time import monotonic
from uuid import UUID

import discord

from src.bot.music.lavalink import AudioAdapter, AudioUnavailable
from src.bot.music.media import MediaRelay
from src.bot.music.session import MusicSession, PlaybackAttempt, Track
from src.bot.music.sources import SourceUnavailable

logger = logging.getLogger(__name__)
IDLE_TIMEOUT = 900
RECOVERY_TIMEOUT = 120
RECOVERY_RETRY = 3


class MusicService:
    def __init__(
        self,
        audio: AudioAdapter,
        changed: Callable[[MusicSession], None],
        *,
        media: MediaRelay | None = None,
        now: Callable[[], float] = monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.audio = audio
        self.changed = changed
        self.media = media
        self.now = now
        self.sleep = sleep
        self.sessions: dict[int, MusicSession] = {}
        self.locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._epochs: dict[int, int] = {}

    def epoch(self, guild_id: int) -> int:
        return self._epochs.get(guild_id, 0)

    def create(
        self, guild: discord.Guild, channel: discord.VoiceChannel, connection: discord.VoiceProtocol | None,
        *, debug: bool = False,
    ) -> MusicSession:
        session = self.sessions[guild.id] = MusicSession(channel.id, debug=debug)
        session.connection = connection if connection is not None else guild.voice_client
        session.node_session_id = self.audio.node_session_id(session.connection)
        self.listeners_changed(guild, session, channel)
        return session

    @staticmethod
    def current_room(guild: discord.Guild) -> discord.VoiceChannel | None:
        member = guild.me
        return member.voice.channel if member is not None and member.voice is not None else None

    async def synchronize(self, guild: discord.Guild, session: MusicSession) -> bool:
        room = self.current_room(guild)
        if room is None:
            await self.end(guild, session, disconnect=False)
            return False
        if session.debug and (room.id != session.channel_id or not any(not m.bot for m in room.members)):
            await self.end(guild, session)
            return False
        if room.id != session.channel_id:
            session.channel_id = room.id
            session.room_revision += 1
            self._cancel_idle(session)
            self.changed(session)
        self.listeners_changed(guild, session, room)
        return True

    def observe_voice_change(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState, session: MusicSession
    ) -> None:
        if session.debug:
            # Keep the original room for the check under the guild lock.
            return
        # Observe the boundary before waiting for the guild lock. Several gateway events
        # may run during a single Lavalink request, and Discord's cached after state is mutable.
        guild = member.guild
        room = self.current_room(guild)
        if guild.me is not None and member.id == guild.me.id:
            if before.channel is not None:
                session.room_revision += 1
                self._cancel_idle(session)
            if room is not None and room.id != session.channel_id:
                session.channel_id = room.id
                self.changed(session)
        elif member.bot or room is None:
            return
        elif room in (before.channel, after.channel):
            # A copied before state proves a listener was present even if after has
            # already been updated again by the time this callback starts.
            self._cancel_idle(session)
        else:
            return
        if room is not None:
            self.listeners_changed(guild, session, room)

    def listeners_changed(
        self, guild: discord.Guild, session: MusicSession, room: discord.VoiceChannel
    ) -> None:
        if any(not member.bot for member in room.members):
            self._cancel_idle(session)
        elif session.idle_task is None:
            deadline = self.now() + IDLE_TIMEOUT
            session.idle_task = asyncio.create_task(self._expire_idle(guild, session, deadline))

    @staticmethod
    def _cancel_idle(session: MusicSession) -> None:
        task, session.idle_task = session.idle_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def _expire_idle(self, guild: discord.Guild, session: MusicSession, deadline: float) -> None:
        await self.sleep(max(0, deadline - self.now()))
        async with self.locks[guild.id]:
            if self.sessions.get(guild.id) is not session or session.idle_task is not asyncio.current_task():
                return
            if await self.synchronize(guild, session) and session.idle_task is asyncio.current_task():
                await self.end(guild, session)

    def remove(self, guild_id: int, session: MusicSession) -> None:
        del self.sessions[guild_id]
        if not session.debug:
            epoch = self.epoch(guild_id)
            self._epochs[guild_id] = epoch + 1
            if self.media is not None:
                self.media.release((guild_id, epoch))
        self._cancel_idle(session)
        self._finish_recovery(session)
        session.clear()
        self.changed(session)

    async def end(self, guild: discord.Guild, session: MusicSession, *, disconnect: bool = True) -> None:
        if self.sessions.get(guild.id) is not session:
            return
        self.remove(guild.id, session)
        if disconnect and session.connection is not None:
            try:
                async with asyncio.timeout(5 if session.debug else None):
                    await self.audio.disconnect(guild, session.connection)
            except (AudioUnavailable, TimeoutError):
                if session.debug:
                    session.debug_disconnect_failed = True
                logger.warning("Could not disconnect music voice client for guild %s", guild.id)

    def transport_lost(self, guild: discord.Guild, session: MusicSession) -> None:
        if session.debug:
            if session.current is not None:
                session.debug_failure = session.current.id, "voice_transport_lost"
            return
        if session.recovery_deadline is not None:
            return
        session.recovery_deadline = self.now() + RECOVERY_TIMEOUT
        session.recovery_task = asyncio.create_task(self._recover_until_timeout(guild, session))
        self.changed(session)

    async def recover(self, guild: discord.Guild, session: MusicSession) -> None:
        deadline = session.recovery_deadline
        if deadline is None or not await self.synchronize(guild, session):
            return
        remaining = deadline - self.now()
        if remaining <= 0:
            await self.end(guild, session)
            return
        room = self.current_room(guild)
        if room is None or (session.current is not None and session.current.id == session.retrying):
            return
        try:
            async with asyncio.timeout(remaining):
                node_session_id = await self.audio.recover(guild, room, session)
        except (AudioUnavailable, TimeoutError):
            return
        if self.now() >= deadline:
            await self.end(guild, session)
        elif node_session_id is not None and await self.synchronize(guild, session):
            session.node_session_id = node_session_id
            self._finish_recovery(session)
            self.changed(session)

    async def _recover_until_timeout(self, guild: discord.Guild, session: MusicSession) -> None:
        while (deadline := session.recovery_deadline) is not None:
            await self.sleep(max(0, min(RECOVERY_RETRY, deadline - self.now())))
            async with self.locks[guild.id]:
                if self.sessions.get(guild.id) is not session:
                    return
                await self.recover(guild, session)

    @staticmethod
    def _finish_recovery(session: MusicSession) -> None:
        session.recovery_deadline = None
        task, session.recovery_task = session.recovery_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def play_attempt(self, guild: discord.Guild, session: MusicSession, attempt: PlaybackAttempt) -> None:
        try:
            await self.audio.play(guild, attempt)
        except AudioUnavailable:
            session.requeue_current(attempt.id)
            raise
        finally:
            self.changed(session)

    async def skip(self, guild: discord.Guild, session: MusicSession, attempt: PlaybackAttempt) -> None:
        await self.audio.stop(guild)
        if session.current is attempt:
            self._discard_media(attempt.track)
        next_attempt = session.skip(attempt.id)
        self.changed(session)
        if next_attempt is not None:
            await self.play_attempt(guild, session, next_attempt)

    def edit_queue(self, session: MusicSession, index: int, action: str) -> bool:
        result = session.edit_queue(index, action)
        if result is False:
            return False
        if isinstance(result, Track):
            self._discard_media(result)
        self.changed(session)
        return True

    async def track_failed(
        self, guild: discord.Guild, attempt_id: UUID, *, retry: bool = True, reason: str = "Ошибка воспроизведения",
        diagnostic: str = "track_exception",
    ) -> None:
        async with self.locks[guild.id]:
            session = self.sessions.get(guild.id)
            attempt = session.current if session is not None else None
            if session is not None and session.debug and (
                (attempt is not None and attempt.id == attempt_id)
                or session.debug_failure == (attempt_id, "load_failed")
            ):
                session.debug_failure = attempt_id, diagnostic
            if attempt is None or attempt.id != attempt_id or session.retrying == attempt_id:
                return
            session.repeat_one = False
            if not await self.synchronize(guild, session):
                return
            if session.debug or not retry or attempt.retried or attempt.track.source_url is None:
                await self._discard_failed(guild, session, attempt, reason)
                return
            session.retrying = attempt_id

        transport_lost = False
        try:
            refreshed = await self.audio.refresh(attempt.track)
        except SourceUnavailable:
            refreshed = None
        except AudioUnavailable:
            refreshed = None
            transport_lost = True
        except asyncio.CancelledError:
            async with self.locks[guild.id]:
                if session.retrying == attempt_id:
                    session.retrying = None
            raise

        async with self.locks[guild.id]:
            if session.retrying == attempt_id:
                session.retrying = None
            if (
                self.sessions.get(guild.id) is session
                and session.current is attempt
                and await self.synchronize(guild, session)
            ):
                if transport_lost:
                    # Recovery must not adopt the remote attempt that has already failed.
                    session.restart_current()
                    self.transport_lost(guild, session)
                else:
                    await self._restart_failed(guild, session, attempt, refreshed, reason)

    async def _restart_failed(
        self, guild: discord.Guild, session: MusicSession, attempt: PlaybackAttempt, refreshed: Track | None, reason: str
    ) -> None:
        if refreshed is None:
            await self._discard_failed(guild, session, attempt, reason)
            return
        position = session.position_ms
        replacement = session.retry_current(refreshed)
        if session.recovery_deadline is not None:
            session.position_ms = position
        else:
            try:
                await self.audio.play(guild, replacement, paused=session.paused)
            except AudioUnavailable:
                session.position_ms = position
                self.transport_lost(guild, session)
        self.changed(session)

    async def _discard_failed(
        self, guild: discord.Guild, session: MusicSession, attempt: PlaybackAttempt, reason: str
    ) -> None:
        session.repeat_one = False
        self._discard_media(attempt.track)
        session.failed_track = attempt.track
        session.failure_reason = reason
        recovering = session.recovery_deadline is not None
        replacement = session.complete(attempt.id, advance=not recovering)
        self.changed(session)
        if not recovering:
            try:
                if replacement is None:
                    async with asyncio.timeout(3 if session.debug else None):
                        await self.audio.stop(guild)
                else:
                    await self.play_attempt(guild, session, replacement)
            except (AudioUnavailable, TimeoutError):
                self.transport_lost(guild, session)

    async def track_ended(self, guild: discord.Guild, session: MusicSession, attempt_id: UUID) -> None:
        current = session.current
        if current is None or current.id != attempt_id:
            return
        if session.repeat_one:
            attempt = session.repeat_current()
        else:
            self._discard_media(current.track)
            attempt = session.complete(attempt_id, advance=session.recovery_deadline is None)
        self.changed(session)
        if attempt is not None and session.recovery_deadline is None:
            try:
                await self.play_attempt(guild, session, attempt)
            except AudioUnavailable:
                session.repeat_one = False
                self.transport_lost(guild, session)
                logger.warning("Lavalink could not start the next track for guild %s", guild.id)

    def _discard_media(self, track: Track) -> None:
        if self.media is not None and track.source_url is not None:
            media = self.media.get(track.source_url)
            if media is not None:
                self.media.discard(media)
