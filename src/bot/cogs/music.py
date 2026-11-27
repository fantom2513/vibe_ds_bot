import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING
from uuid import UUID

import discord
from discord import app_commands
from discord.ext import commands

from src.bot.music.lavalink import (
    AudioAdapter,
    AudioUnavailable,
    LavalinkAudio,
    SourceUnavailable,
    UnsupportedSource,
    event_attempt_id,
)
from src.bot.music.service import MusicService
from src.bot.music.session import MusicSession, PlaybackAttempt, Track
from src.config.settings import get_settings

if TYPE_CHECKING:
    import wavelink


logger = logging.getLogger(__name__)
_AUDIO_UNAVAILABLE = "Аудиосервер недоступен. Попробуйте ещё раз позже."
_RECOVERING = "Восстанавливаю подключение к аудиосерверу."
_NO_ROOM = "Войдите в голосовой канал, чтобы управлять музыкой."
_NO_TRACK = "Сейчас ничего не играет."
_SESSION_ENDED = "Музыкальная сессия завершилась. Повторите команду."
_MOVED = "Вы или бот сменили голосовой канал. Повторите команду в текущем канале."
_NO_MENTIONS = discord.AllowedMentions.none()


def voice_channel(member: discord.User | discord.Member) -> discord.VoiceChannel | None:
    voice = getattr(member, "voice", None)
    return voice.channel if voice is not None else None


def track_label(track: Track) -> str:
    title = discord.utils.escape_markdown(" ".join(track.title.split())[:60])
    return f"{title} ({track.source})"


@dataclass(frozen=True)
class SessionRequest:
    guild: discord.Guild
    channel: discord.VoiceChannel
    session: MusicSession | None
    epoch: int
    room_revision: int


@dataclass
class StatusMessage:
    channel: discord.abc.Messageable
    message: discord.Message | None = None
    view: "MusicControls | None" = None
    task: asyncio.Task[None] | None = None
    dirty: bool = False


class MusicControls(discord.ui.View):
    def __init__(self, cog: "Music", session: MusicSession) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.session = session
        self.attempt = session.current
        self.paused = session.paused
        self.toggle.label = "Продолжить" if self.paused else "Пауза"
        self.toggle.disabled = self.skip.disabled = self.attempt is None or session.recovery_deadline is not None

    @discord.ui.button(label="Пауза", style=discord.ButtonStyle.secondary)
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._button(interaction, self.session, self.attempt, "resume" if self.paused else "pause")

    @discord.ui.button(label="Пропустить", style=discord.ButtonStyle.secondary)
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._button(interaction, self.session, self.attempt, "skip")

    @discord.ui.button(label="Очередь", style=discord.ButtonStyle.secondary)
    async def queue(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._button(interaction, self.session, None, "queue")


class Music(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        audio: AudioAdapter,
        *,
        now: Callable[[], float] = monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.bot = bot
        self._audio = audio
        self._statuses: dict[MusicSession, StatusMessage] = {}
        self.service = MusicService(audio, self._status_changed, now=now, sleep=sleep)
        self._startup_task: asyncio.Task[None] | None = None

    async def cog_load(self) -> None:
        self._startup_task = asyncio.create_task(self._start_audio())

    async def _start_audio(self) -> None:
        await self.bot.wait_until_ready()
        try:
            await self._audio.start(self.bot)
        except Exception as exc:
            logger.warning("Could not initialize music audio adapter (%s)", type(exc).__name__)

    async def cog_unload(self) -> None:
        if self._startup_task is not None:
            self._startup_task.cancel()
            try:
                await self._startup_task
            except asyncio.CancelledError:
                pass
        for guild_id, session in list(self.service.sessions.items()):
            guild = self.bot.get_guild(guild_id)
            if guild is not None:
                async with self.service.locks[guild_id]:
                    await self.service.end(guild, session)
            else:
                self.service.remove(guild_id, session)
        tasks = [status.task for status in self._statuses.values() if status.task is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self._audio.close()

    def _status_changed(self, session: MusicSession) -> None:
        status = self._statuses.get(session)
        if status is None:
            return
        if session.ended and status.view is not None:
            status.view.stop()
        status.dirty = True
        if status.task is None:
            status.task = asyncio.create_task(self._refresh_status(session, status))

    def _show_status(self, session: MusicSession, interaction: discord.Interaction) -> None:
        if session not in self._statuses and interaction.channel is not None:
            self._statuses[session] = StatusMessage(interaction.channel)
        self._status_changed(session)

    async def _refresh_status(self, session: MusicSession, status: StatusMessage) -> None:
        try:
            while status.dirty:
                status.dirty = False
                if session.ended:
                    if status.view is not None:
                        status.view.stop()
                    if status.message is not None:
                        await status.message.edit(content="Музыкальная сессия завершена.", view=None)
                    return

                view = MusicControls(self, session)
                current, pending = session.current, session.pending
                text = [f"Музыка в <#{session.channel_id}>"]
                if current is None:
                    text.append(_NO_TRACK)
                else:
                    state = "На паузе" if session.paused else "Сейчас играет"
                    text.extend([f"{state} **{track_label(current.track)}**.", f"Поставил <@{current.track.requester_id}>."])
                if pending:
                    text.append(f"Следующий трек — **{track_label(pending[0])}**.")
                if session.recovery_deadline is not None:
                    text.append(_RECOVERING)
                content = "\n".join(text)
                if status.message is not None:
                    try:
                        await status.message.edit(content=content, view=view, allowed_mentions=_NO_MENTIONS)
                    except discord.NotFound:
                        status.message = None
                if status.message is None:
                    status.message = await status.channel.send(content, view=view, allowed_mentions=_NO_MENTIONS)
                if status.view is not None:
                    status.view.stop()
                status.view = view
        except discord.HTTPException:
            logger.warning("Could not update music status message")
        finally:
            status.task = None
            if session.ended:
                self._statuses.pop(session, None)

    async def _request(self, interaction: discord.Interaction) -> SessionRequest | None:
        guild = interaction.guild
        if guild is None:
            return None
        channel = voice_channel(interaction.user)
        if channel is None:
            await interaction.response.send_message(_NO_ROOM, ephemeral=True)
            return None
        session = self.service.sessions.get(guild.id)
        bot_room = self.service.current_room(guild) if session is not None else None
        error = self._room_error(channel, bot_room.id if bot_room is not None else None)
        snapshot = SessionRequest(
            guild, channel, session, self.service.epoch(guild.id), session.room_revision if session else 0
        )
        if error is not None:
            await interaction.response.send_message(error, ephemeral=True)
            return None
        return snapshot

    @staticmethod
    def _room_error(channel: discord.VoiceChannel, channel_id: int | None) -> str | None:
        if channel_id is not None and channel_id != channel.id:
            return f"Музыкальная сессия уже идёт в <#{channel_id}>."
        return None

    async def _validate(
        self, request: SessionRequest, member: discord.User | discord.Member
    ) -> tuple[MusicSession | None, str | None]:
        guild = request.guild
        session = self.service.sessions.get(guild.id)
        if session is not None and not await self.service.synchronize(guild, session):
            session = None

        channel = voice_channel(member)
        if channel is None or channel.id != request.channel.id:
            return session, _MOVED
        if self.service.epoch(guild.id) != request.epoch or (request.session is not None and request.session is not session):
            return session, _SESSION_ENDED
        room_error = self._room_error(channel, session.channel_id if session is not None else None)
        if request.session is not None and request.room_revision != request.session.room_revision:
            return session, room_error or _MOVED
        return session, room_error

    async def _open(
        self, request: SessionRequest, member: discord.User | discord.Member
    ) -> tuple[MusicSession | None, str | None]:
        guild, channel = request.guild, request.channel
        connection = await self._audio.connect(guild, channel)
        current_channel = voice_channel(member)
        bot_channel = voice_channel(guild.me)
        if current_channel is None or channel.id != current_channel.id or bot_channel is None or bot_channel.id != channel.id:
            if connection is not None and bot_channel is not None:
                await self._audio.disconnect(guild, connection)
            return None, _MOVED
        return self.service.create(guild, bot_channel, connection), None

    @app_commands.command(name="join", description="Подключить музыкального бота")
    @app_commands.guild_only()
    async def join(self, interaction: discord.Interaction) -> None:
        request = await self._request(interaction)
        if request is None:
            return
        await interaction.response.defer(ephemeral=True)
        async with self.service.locks[request.guild.id]:
            session, message = await self._validate(request, interaction.user)
            if message is None and session is None:
                try:
                    session, message = await self._open(request, interaction.user)
                except AudioUnavailable:
                    message = _AUDIO_UNAVAILABLE
            if message is None:
                self._show_status(session, interaction)
                message = f"Музыкальный бот в <#{session.channel_id}>."
        await interaction.followup.send(message, allowed_mentions=_NO_MENTIONS)

    @app_commands.command(name="play", description="Поставить трек из SoundCloud")
    @app_commands.describe(query="Название трека или ссылка на трек SoundCloud", next="Поставить трек следующим")
    @app_commands.guild_only()
    async def play(self, interaction: discord.Interaction, query: str, next: bool = False) -> None:
        request = await self._request(interaction)
        if request is None:
            return

        await interaction.response.defer(ephemeral=True)
        try:
            track = await self._audio.resolve(query, interaction.user.id)
        except UnsupportedSource:
            message = "Введите название трека или используйте ссылку на отдельный трек в SoundCloud."
        except SourceUnavailable:
            message = "Источник не смог загрузить трек. Попробуйте ещё раз позже."
        except AudioUnavailable:
            message = _AUDIO_UNAVAILABLE
        else:
            if track is None:
                message = "Трек не найден."
            else:
                message = await self._enqueue(request, interaction, track, next_up=next)
        await interaction.followup.send(message, allowed_mentions=_NO_MENTIONS)

    async def _enqueue(
        self, request: SessionRequest, interaction: discord.Interaction, track: Track, *, next_up: bool
    ) -> str:
        guild = request.guild
        async with self.service.locks[guild.id]:
            session, error = await self._validate(request, interaction.user)
            if error is not None:
                return error

            try:
                if session is None:
                    session, error = await self._open(request, interaction.user)
                    if error is not None:
                        return error
                position = 1 if next_up else len(session.pending) + 1
                session.enqueue(track, next_up=next_up)
                self._show_status(session, interaction)
                attempt = None
                if session.recovery_deadline is None:
                    attempt = session.start_next()
                    if attempt is not None:
                        await self.service.play_attempt(guild, session, attempt)
            except AudioUnavailable:
                return _AUDIO_UNAVAILABLE

            if attempt is not None and attempt.track is track:
                return f"Сейчас играет **{track_label(track)}**."
            if attempt is not None:
                position -= 1
            return f"В очереди под номером {position} **{track_label(track)}**."

    @app_commands.command(name="queue", description="Показать музыкальную очередь")
    @app_commands.guild_only()
    async def queue(self, interaction: discord.Interaction) -> None:
        await self._control(interaction, "queue")

    @app_commands.command(name="skip", description="Пропустить текущий трек")
    @app_commands.guild_only()
    async def skip(self, interaction: discord.Interaction) -> None:
        await self._control(interaction, "skip")

    @app_commands.command(name="stop", description="Остановить музыку, очистить очередь и отключиться")
    @app_commands.guild_only()
    async def stop(self, interaction: discord.Interaction) -> None:
        await self._control(interaction, "stop")

    @app_commands.command(name="pause", description="Приостановить воспроизведение")
    @app_commands.guild_only()
    async def pause(self, interaction: discord.Interaction) -> None:
        await self._control(interaction, "pause")

    @app_commands.command(name="resume", description="Продолжить воспроизведение")
    @app_commands.guild_only()
    async def resume(self, interaction: discord.Interaction) -> None:
        await self._control(interaction, "resume")

    @app_commands.command(name="volume", description="Изменить громкость в процентах")
    @app_commands.guild_only()
    async def volume(self, interaction: discord.Interaction, percent: app_commands.Range[int, 0, 100]) -> None:
        await self._control(interaction, "volume", value=percent)

    @app_commands.command(name="seek", description="Перейти к указанной секунде трека")
    @app_commands.guild_only()
    async def seek(self, interaction: discord.Interaction, seconds: app_commands.Range[int, 0]) -> None:
        await self._control(interaction, "seek", value=seconds)

    async def _button(
        self, interaction: discord.Interaction, session: MusicSession, attempt: PlaybackAttempt | None, action: str
    ) -> None:
        await self._control(interaction, action, bound_session=session, bound_attempt=attempt)

    async def _control(
        self,
        interaction: discord.Interaction,
        action: str,
        *,
        value: int = 0,
        bound_session: MusicSession | None = None,
        bound_attempt: PlaybackAttempt | None = None,
    ) -> None:
        request = await self._request(interaction)
        if request is None:
            return

        if bound_session is not None and bound_session is not request.session:
            await interaction.response.send_message(_SESSION_ENDED, ephemeral=True)
            return
        attempt = bound_attempt if bound_session is not None else request.session.current if request.session else None

        await interaction.response.defer(ephemeral=True, thinking=bound_session is not None)
        async with self.service.locks[request.guild.id]:
            session, message = await self._validate(request, interaction.user)
            if message is None:
                if session is None or request.session is None:
                    message = _NO_TRACK
                else:
                    try:
                        message = await self._apply_control(request.guild, session, action, attempt, value)
                    except AudioUnavailable:
                        message = _AUDIO_UNAVAILABLE
        await interaction.followup.send(message, ephemeral=True, allowed_mentions=_NO_MENTIONS)

    async def _apply_control(
        self, guild: discord.Guild, session: MusicSession, action: str, attempt: PlaybackAttempt | None, value: int
    ) -> str:
        if action == "queue":
            return self._queue_text(session)
        if action == "stop":
            await self.service.end(guild, session)
            return "Музыка остановлена, очередь очищена."
        if session.recovery_deadline is not None:
            return _RECOVERING
        if action == "volume":
            await self._audio.volume(guild, value)
            session.volume = value
            return f"Громкость {value}%."
        if attempt is None:
            return _NO_TRACK
        if session.current is not attempt:
            return "Этот трек уже закончился."

        if action == "skip":
            await self.service.skip(guild, session, attempt)
            return f"Пропущен **{track_label(attempt.track)}**."
        if action == "seek":
            track = attempt.track
            if not track.is_seekable or track.duration_ms is None:
                return "Этот трек нельзя перемотать."
            position = value * 1000
            if position >= track.duration_ms:
                return "Укажите время в пределах трека."
            await self._audio.seek(guild, position)
            session.position_ms = position
            session.seek_revision += 1
            return f"Воспроизведение с {value} с."

        paused = action == "pause"
        if session.paused != paused:
            await self._audio.pause(guild, paused)
            session.paused = paused
            self._status_changed(session)
        return "Воспроизведение приостановлено." if paused else "Воспроизведение продолжено."

    @staticmethod
    def _queue_text(session: MusicSession) -> str:
        current = session.current
        pending = session.pending
        lines = [f"Сейчас играет **{track_label(current.track)}**." if current else _NO_TRACK]
        lines.extend(f"{index}. {track_label(track)}" for index, track in enumerate(pending[:10], 1))
        if len(pending) > 10:
            lines.append(f"Ещё треков в очереди: {len(pending) - 10}.")
        return "\n".join(lines)

    async def track_ended(self, guild: discord.Guild, attempt_id: UUID) -> None:
        async with self.service.locks[guild.id]:
            session = self.service.sessions.get(guild.id)
            if (
                session is None
                or session.current is None
                or session.current.id != attempt_id
                or not await self.service.synchronize(guild, session)
            ):
                return
            await self.service.track_ended(guild, session, attempt_id)

    @commands.Cog.listener()
    async def on_wavelink_track_end(self, payload: "wavelink.TrackEndEventPayload") -> None:
        if payload.player is None or payload.player.guild is None or payload.reason in {"cleanup", "replaced"}:
            return
        attempt_id = event_attempt_id(payload)
        if attempt_id is not None:
            await self.track_ended(payload.player.guild, attempt_id)

    async def _player_connection(self, player: "wavelink.Player", *, connected: bool, position: int = 0) -> None:
        if player is None or player.guild is None:
            return
        guild = player.guild
        session = self.service.sessions.get(guild.id)
        if session is None or session.connection is not player:
            return
        attempt = session.current
        seek_revision = session.seek_revision
        async with self.service.locks[guild.id]:
            if self.service.sessions.get(guild.id) is not session or not await self.service.synchronize(guild, session):
                return
            if not connected:
                self.service.transport_lost(guild, session)
            elif session.recovery_deadline is not None:
                await self.service.recover(guild, session)
            elif attempt is not None and session.current is attempt and session.seek_revision == seek_revision:
                session.position_ms = position

    @commands.Cog.listener()
    async def on_wavelink_player_update(self, payload: "wavelink.PlayerUpdateEventPayload") -> None:
        await self._player_connection(payload.player, connected=payload.connected, position=payload.position)

    @commands.Cog.listener()
    async def on_wavelink_websocket_closed(self, payload: "wavelink.WebsocketClosedEventPayload") -> None:
        await self._player_connection(payload.player, connected=False)

    @commands.Cog.listener()
    async def on_music_voice_transport_lost(self, player: "wavelink.Player") -> None:
        await self._player_connection(player, connected=False)

    async def _node_connection(self, node: "wavelink.Node", ready_id: str | None) -> None:
        if not self._audio.owns_node(node):
            return
        for guild_id, session in list(self.service.sessions.items()):
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            async with self.service.locks[guild_id]:
                if self.service.sessions.get(guild_id) is not session or not await self.service.synchronize(guild, session):
                    continue
                live_id = self._audio.node_session_id(session.connection)
                if ready_id != live_id:
                    continue
                if live_id is None or live_id != session.node_session_id:
                    self.service.transport_lost(guild, session)
                if live_id is not None:
                    await self.service.recover(guild, session)

    @commands.Cog.listener()
    async def on_wavelink_node_disconnected(self, payload: "wavelink.NodeDisconnectedEventPayload") -> None:
        await self._node_connection(payload.node, None)

    @commands.Cog.listener()
    async def on_wavelink_node_ready(self, payload: "wavelink.NodeReadyEventPayload") -> None:
        await self._node_connection(payload.node, payload.session_id)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        async with self.service.locks[guild.id]:
            session = self.service.sessions.get(guild.id)
            if session is not None:
                await self.service.end(guild, session, disconnect=False)

    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        if before.channel == after.channel:
            return
        guild = member.guild
        session = self.service.sessions.get(guild.id)
        if session is None:
            return
        self.service.observe_voice_change(member, before, after, session)
        async with self.service.locks[guild.id]:
            if self.service.sessions.get(guild.id) is session:
                await self.service.synchronize(guild, session)


async def setup(bot: commands.Bot) -> None:
    settings = get_settings()
    audio = LavalinkAudio(settings.LAVALINK_URL, settings.LAVALINK_PASSWORD, settings.MUSIC_SAMPLE_PATH)
    await bot.add_cog(Music(bot, audio))
