import asyncio
import logging
from collections import defaultdict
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
from src.bot.music.session import MusicSession, PlaybackAttempt, Track
from src.config.settings import get_settings

if TYPE_CHECKING:
    import wavelink


logger = logging.getLogger(__name__)
_AUDIO_UNAVAILABLE = "Аудиосервер недоступен. Попробуйте ещё раз позже."
_NO_ROOM = "Войдите в голосовой канал, чтобы управлять музыкой."
_NO_TRACK = "Сейчас ничего не играет."
_NO_MENTIONS = discord.AllowedMentions.none()


def voice_channel(member: discord.User | discord.Member) -> discord.VoiceChannel | None:
    voice = getattr(member, "voice", None)
    return voice.channel if voice is not None else None


def track_label(track: Track) -> str:
    title = discord.utils.escape_markdown(" ".join(track.title.split())[:60])
    return f"{title} ({track.source})"


class Music(commands.Cog):
    def __init__(self, bot: commands.Bot, audio: AudioAdapter) -> None:
        self.bot = bot
        self._audio = audio
        self._sessions: dict[int, MusicSession] = {}
        self._locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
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
        await self._audio.close()

    def _room_error(self, guild_id: int, channel: discord.VoiceChannel | None) -> str | None:
        if channel is None:
            return _NO_ROOM
        session = self._sessions.get(guild_id)
        if session is not None and session.channel_id != channel.id:
            return f"Музыкальная сессия уже идёт в <#{session.channel_id}>."
        return None

    @app_commands.command(name="play", description="Поставить трек из SoundCloud")
    @app_commands.describe(query="Название трека или ссылка на трек SoundCloud")
    @app_commands.guild_only()
    async def play(self, interaction: discord.Interaction, query: str) -> None:
        guild = interaction.guild
        if guild is None:
            return

        channel = voice_channel(interaction.user)
        error = self._room_error(guild.id, channel)
        if error is not None:
            await interaction.response.send_message(error, ephemeral=True)
            return

        initial_session = self._sessions.get(guild.id)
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
                message = await self._enqueue(guild, interaction.user, channel, initial_session, track)
        await interaction.followup.send(message, allowed_mentions=_NO_MENTIONS)

    async def _enqueue(
        self,
        guild: discord.Guild,
        member: discord.User | discord.Member,
        channel: discord.VoiceChannel,
        initial_session: MusicSession | None,
        track: Track,
    ) -> str:
        async with self._locks[guild.id]:
            current_channel = voice_channel(member)
            if current_channel is None or current_channel.id != channel.id:
                return "Вы сменили голосовой канал. Повторите /play в текущем канале."
            error = self._room_error(guild.id, current_channel)
            if error is not None:
                return error
            session = self._sessions.get(guild.id)
            if initial_session is not None and initial_session is not session:
                return "Музыкальная сессия завершилась за время поиска. Повторите /play."

            try:
                if session is None:
                    connection = await self._audio.connect(guild, current_channel)
                    current_channel = voice_channel(member)
                    if current_channel is None or current_channel.id != channel.id:
                        if connection is not None:
                            await self._audio.disconnect(guild, connection)
                        return "Вы сменили голосовой канал. Повторите /play в текущем канале."
                    session = self._sessions[guild.id] = MusicSession(current_channel.id)

                position = len(session.pending) + 1
                session.enqueue(track)
                attempt = session.start_next()
                if attempt is not None:
                    await self._play_attempt(guild, session, attempt)
            except AudioUnavailable:
                return _AUDIO_UNAVAILABLE

            if attempt is not None and position == 1:
                return f"Сейчас играет **{track_label(track)}**."
            if attempt is not None:
                position -= 1
            return f"В очереди под номером {position} **{track_label(track)}**."

    async def _play_attempt(
        self, guild: discord.Guild, session: MusicSession, attempt: PlaybackAttempt
    ) -> None:
        try:
            await self._audio.play(guild, attempt)
        except AudioUnavailable:
            session.requeue_current(attempt.id)
            raise

    @app_commands.command(name="queue", description="Показать музыкальную очередь")
    @app_commands.guild_only()
    async def queue(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            return

        error = self._room_error(guild.id, voice_channel(interaction.user))
        if error is not None:
            await interaction.response.send_message(error, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        async with self._locks[guild.id]:
            error = self._room_error(guild.id, voice_channel(interaction.user))
            session = self._sessions.get(guild.id)
            if error is not None:
                message = error
            elif session is None:
                message = _NO_TRACK
            else:
                current = session.current
                pending = session.pending
                lines = [f"Сейчас играет **{track_label(current.track)}**." if current else _NO_TRACK]
                lines.extend(f"{index}. {track_label(track)}" for index, track in enumerate(pending[:10], 1))
                if len(pending) > 10:
                    lines.append(f"Ещё треков в очереди: {len(pending) - 10}.")
                message = "\n".join(lines)
        await interaction.followup.send(message, allowed_mentions=_NO_MENTIONS)

    @app_commands.command(name="skip", description="Пропустить текущий трек")
    @app_commands.guild_only()
    async def skip(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            return

        error = self._room_error(guild.id, voice_channel(interaction.user))
        if error is not None:
            await interaction.response.send_message(error, ephemeral=True)
            return

        session = self._sessions.get(guild.id)
        current = session.current if session else None
        if current is None:
            await interaction.response.send_message(_NO_TRACK, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        async with self._locks[guild.id]:
            error = self._room_error(guild.id, voice_channel(interaction.user))
            if error is not None:
                message = error
            elif self._sessions.get(guild.id) is not session or session.current is not current:
                message = "Этот трек уже закончился."
            else:
                try:
                    await self._audio.stop(guild)
                    attempt = session.skip(current.id)
                    if attempt is not None:
                        await self._play_attempt(guild, session, attempt)
                except AudioUnavailable:
                    message = _AUDIO_UNAVAILABLE
                else:
                    message = f"Пропущен **{track_label(current.track)}**."
        await interaction.followup.send(message, allowed_mentions=_NO_MENTIONS)

    async def track_ended(self, guild: discord.Guild, attempt_id: UUID) -> None:
        async with self._locks[guild.id]:
            session = self._sessions.get(guild.id)
            if session is None:
                return
            attempt = session.complete(attempt_id)
            if attempt is not None:
                try:
                    await self._play_attempt(guild, session, attempt)
                except AudioUnavailable:
                    logger.warning("Lavalink could not start the next track for guild %s", guild.id)

    @commands.Cog.listener()
    async def on_wavelink_track_end(self, payload: "wavelink.TrackEndEventPayload") -> None:
        if payload.player is None or payload.player.guild is None or payload.reason == "cleanup":
            return
        attempt_id = event_attempt_id(payload)
        if attempt_id is not None:
            await self.track_ended(payload.player.guild, attempt_id)

    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        if self.bot.user is None or member.id != self.bot.user.id or before.channel == after.channel:
            return

        guild_id = member.guild.id
        session = self._sessions.get(guild_id)
        if session is None:
            return
        async with self._locks[guild_id]:
            if self._sessions.get(guild_id) is not session or voice_channel(member) != after.channel:
                return
            if after.channel is None:
                self._sessions.pop(guild_id)
            else:
                session.channel_id = after.channel.id


async def setup(bot: commands.Bot) -> None:
    settings = get_settings()
    audio = LavalinkAudio(settings.LAVALINK_URL, settings.LAVALINK_PASSWORD, settings.MUSIC_SAMPLE_PATH)
    await bot.add_cog(Music(bot, audio))
