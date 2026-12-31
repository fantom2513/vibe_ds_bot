import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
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
    event_attempt_id,
    playable_attempt_id,
)
from src.bot.music.media import MediaError, MediaRelay, PreparedMedia
from src.bot.music.player_card import fetch_cover, player_card
from src.bot.music.playlist_ui import PlaylistChoice
from src.bot.music.queue_ui import QueueView
from src.bot.music.receipt import ReceiptView, playlist_duration, queued_text
from src.bot.music.search_ui import SearchChoices, SearchModal
from src.bot.music.service import MusicService
from src.bot.music.session import MusicSession, PlaybackAttempt, Track
from src.bot.music.sources import SourceUnavailable, TrackResults, UnsupportedSource, direct_media_url, playlist_options
from src.config.settings import get_settings

if TYPE_CHECKING:
    import wavelink


PlayResult = str | tuple[str, ReceiptView]

logger = logging.getLogger(__name__)
_AUDIO_UNAVAILABLE = "Музыка временно недоступна. Попробуйте ещё раз позже."
_RECOVERING = "Переподключаюсь. Очередь сохранена."
_NO_ROOM = "Войдите в голосовой канал, чтобы управлять музыкой."
_NO_TRACK = "Сейчас ничего не играет."
_SOURCE_PLAYBACK_FAILED = "Не удалось включить трек"
_SESSION_ENDED = "Музыкальная сессия завершилась. Повторите команду."
_MOVED = "Вы или бот сменили голосовой канал. Повторите команду в текущем канале."
_NO_RESULTS = "Трек не найден."
_PLAYLIST_BATCH_SIZE = 25
_TEMPORARY_SOURCES = {"Вложение", "HTTPS-аудио", "Интернет-радио"}
_PROGRESS_INTERVAL_MS = 5_000
_NO_MENTIONS = discord.AllowedMentions.none()


def voice_channel(member: discord.User | discord.Member) -> discord.VoiceChannel | None:
    voice = getattr(member, "voice", None)
    return voice.channel if voice is not None else None


def track_label(track: Track) -> str:
    if track.source == "HTTPS-аудио":
        return "Аудиофайл"
    title = " ".join(track.title.split())
    label = discord.utils.escape_markdown(title[:60])
    return label if title == track.source or track.source == "Вложение" else f"{label} ({track.source})"


@dataclass
class PlayTrace:
    steps: list[str]
    attempt: UUID | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)

    def report(self) -> str:
        return "**Диагностика запуска** · только вам\n" + " → ".join(self.steps)


@dataclass(frozen=True)
class SessionRequest:
    guild: discord.Guild
    channel: discord.VoiceChannel
    session: MusicSession | None
    epoch: int
    room_revision: int
    trace: PlayTrace | None = None


@dataclass
class StatusMessage:
    channel: discord.abc.Messageable
    message: discord.Message | None = None
    view: "MusicControls | None" = None
    task: asyncio.Task[None] | None = None
    dirty: bool = False
    repost: bool = False
    text_only: bool = False
    cover_url: str | None = None
    cover: bytes | None = None


def elapsed(ms: int) -> str:
    hours, seconds = divmod(ms // 1000, 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


class VolumeControls(discord.ui.View):
    def __init__(self, cog: "Music", session: MusicSession) -> None:
        super().__init__(timeout=120)
        for level in (0, 25, 50, 75, 100):
            button = discord.ui.Button(label=f"{level}%")

            async def apply(interaction: discord.Interaction, value: int = level) -> None:
                await cog._control(interaction, "volume", value=value, bound_session=session)

            button.callback = apply
            self.add_item(button)


class MusicControls(discord.ui.View):
    def __init__(self, cog: "Music", session: MusicSession) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.session = session
        self.state = self.control_state(session)
        self.attempt = session.current
        self.paused = session.paused
        self.toggle.label = "Продолжить" if self.paused else "Пауза"
        self.toggle.disabled = self.skip.disabled = self.attempt is None or session.recovery_deadline is not None

        self.repeat.disabled = self.toggle.disabled or self.attempt is None or self.attempt.track.is_stream
        self.repeat.label = "Повтор ✓" if session.repeat_one else "Повтор"
        self.repeat.style = discord.ButtonStyle.primary if session.repeat_one else discord.ButtonStyle.secondary
        self.volume.label = f"Громкость {session.volume}%"
        self.volume.disabled = session.recovery_deadline is not None
        self.queue.label = f"Очередь · {len(session.pending)}"
        self.failed = session.failed_track
        if self.attempt or not self.failed or self.failed.source in _TEMPORARY_SOURCES or self.volume.disabled:
            self.remove_item(self.retry)
        else:
            self.remove_item(self.toggle)
            self.remove_item(self.skip)
            self.remove_item(self.repeat)

    @staticmethod
    def control_state(session: MusicSession) -> tuple:
        return (
            session.current.id if session.current else None, session.paused, session.repeat_one,
            session.recovery_deadline is not None, len(session.pending), session.volume, id(session.failed_track),
        )

    @discord.ui.button(label="Пауза", style=discord.ButtonStyle.primary, row=0)
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._button(interaction, self.session, self.attempt, "resume" if self.paused else "pause")

    @discord.ui.button(label="Пропустить", style=discord.ButtonStyle.secondary, row=0)
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._button(interaction, self.session, self.attempt, "skip")

    @discord.ui.button(label="Повтор", row=0)
    async def repeat(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._button(interaction, self.session, self.attempt, "repeat")

    @discord.ui.button(label="Громкость", row=1)
    async def volume(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._button(interaction, self.session, None, "volume_menu")

    @discord.ui.button(label="Очередь", style=discord.ButtonStyle.secondary, row=1)
    async def queue(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._button(interaction, self.session, None, "queue")

    @discord.ui.button(label="Поиск", row=1)
    async def search(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        request = await self.cog._request(interaction)
        if request is None:
            return
        if request.session is not self.session:
            await interaction.response.send_message(_SESSION_ENDED, ephemeral=True)
            return
        await interaction.response.send_modal(SearchModal(self.cog, self.session))

    @discord.ui.button(label="Попробовать снова", style=discord.ButtonStyle.primary, row=0)
    async def retry(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._control(interaction, "retry", bound_session=self.session, failed=self.failed)



def search_description(track: Track) -> str:
    duration = None
    if track.is_stream:
        duration = "Прямой эфир"
    elif track.duration_ms is not None:
        duration = elapsed(track.duration_ms)
    separator = " · "
    details = separator.join(value for value in (duration, track.source) if value)
    metadata = [" ".join(value.split()) for value in (track.artist, track.version) if value and value.strip()]
    if metadata:
        budget = (100 - len(details)) // len(metadata) - len(separator)
        details = separator.join([*(value[:budget].rstrip() for value in metadata), details])
    return details


class Music(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        audio: AudioAdapter,
        *,
        media: MediaRelay | None = None,
        now: Callable[[], float] = monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.bot = bot
        self._audio = audio
        self._media = media
        self._debug_until: dict[tuple[int, int], float] = {}
        self._traces: dict[UUID, PlayTrace] = {}
        self._statuses: dict[MusicSession, StatusMessage] = {}
        self.service = MusicService(audio, self._status_changed, media=media, now=now, sleep=sleep)
        self._startup_task: asyncio.Task[None] | None = None

    async def cog_load(self) -> None:
        self._startup_task = asyncio.create_task(self._start_audio())

    async def _start_audio(self) -> None:
        await self.bot.wait_until_ready()
        if self._media is not None:
            try:
                await self._media.start()
            except MediaError:
                logger.warning("Could not start the private music media relay")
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
        try:
            await self._audio.close()
        finally:
            if self._media is not None:
                await self._media.close()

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
        text_only = status.text_only
        try:
            while status.dirty:
                status.dirty = False
                if session.ended:
                    if status.view is not None:
                        status.view.stop()
                    if status.message is not None:
                        await status.message.edit(content="Музыкальная сессия завершена.", view=None, attachments=[])
                    return

                current = session.current
                cover_url = current.track.artwork if current and not text_only else None
                if status.cover_url != cover_url:
                    status.cover_url = cover_url
                    status.cover = await fetch_cover(cover_url)
                    if session.current is not current or session.ended:
                        status.dirty = True
                        continue

                previous = status.message if status.repost else None
                view = None if previous is not None else status.view
                if view is None or view.state != MusicControls.control_state(session):
                    view = MusicControls(self, session)
                text = [] if current else [_NO_TRACK]
                if session.recovery_deadline is not None:
                    text.append(_RECOVERING)
                if session.failed_track is not None:
                    text.append(f"{session.failure_reason} — **{track_label(session.failed_track)}**.")
                    if session.failed_track.source in _TEMPORARY_SOURCES:
                        text.append("Отправьте файл или ссылку заново через /play.")
                    elif session.failed_track.source == "YouTube":
                        text.append("Эта запись YouTube сейчас недоступна. Выберите другую запись через «Поиск».")
                files = []
                if current and text_only:
                    text.insert(0, f"{self._playback_state(session)} · **{track_label(current.track)}**")
                    if session.pending:
                        text.append(f"Далее · {track_label(session.pending[0])}")
                elif current:
                    pending = session.pending
                    card = await asyncio.to_thread(
                        player_card, current.track, pending[0] if pending else None,
                        self._playback_state(session), session.position_ms, status.cover,
                    )
                    if session.current is not current or session.ended:
                        card.close()
                        status.dirty = True
                        continue
                    files.append(card)
                content = "\n".join(text) or None
                try:
                    if status.message is None or previous is not None:
                        status.message = await status.channel.send(
                            content, files=files, view=view, allowed_mentions=_NO_MENTIONS, silent=previous is not None
                        )
                    else:
                        components = {} if view is status.view else {"view": view}
                        await status.message.edit(
                            content=content, attachments=files, allowed_mentions=_NO_MENTIONS, **components
                        )
                except discord.NotFound:
                    if status.message is None or previous is not None:
                        raise
                    status.message = None
                    status.dirty = True
                    continue
                except discord.Forbidden:
                    if not files:
                        raise
                    text_only = True
                    status.dirty = True
                    continue
                if status.view is not None and status.view is not view:
                    status.view.stop()
                status.text_only = text_only
                status.view = view
                if previous is not None:
                    try:
                        await previous.delete()
                    except discord.NotFound:
                        pass
                    except discord.HTTPException:
                        await previous.edit(content="Плеер перемещён вниз.", attachments=[], view=None)
                    status.repost = False
        except discord.HTTPException:
            logger.warning("Could not update music status message")
        finally:
            status.repost = False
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
        if session is not None and session.debug:
            await interaction.response.send_message("Выполняется тестовое воспроизведение.", ephemeral=True)
            return None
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
        if session is not None and session.debug:
            return session, "Выполняется тестовое воспроизведение."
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

    async def _lookup(self, query: str, requester_id: int, *, limit: int) -> tuple[TrackResults | None, str | None]:
        try:
            return await self._audio.resolve(query, requester_id, limit=limit), None
        except UnsupportedSource as exc:
            if exc.provider:
                return None, f"Ссылка {exc.provider} не поддерживается. Введите имя исполнителя и название трека."
            return None, "Введите название трека или используйте ссылку YouTube, SoundCloud или Bandcamp."
        except SourceUnavailable as exc:
            if exc.provider:
                return None, f"{exc.provider} не смог загрузить запись по этой ссылке."
            return None, "Источники не смогли завершить поиск. Попробуйте ещё раз позже."
        except AudioUnavailable:
            return None, _AUDIO_UNAVAILABLE

    def _watch_start(self, request: SessionRequest, attempt: PlaybackAttempt) -> None:
        trace = request.trace
        if trace is not None and trace.attempt is None:
            trace.attempt = attempt.id
            trace.steps.append("запрос плееру")
            self._traces[attempt.id] = trace

    def _record(self, attempt: UUID, step: str, *, final: bool = True) -> None:
        trace = self._traces.get(attempt)
        if trace and not trace.done.is_set():
            if step not in trace.steps:
                trace.steps.append(step)
            if final:
                trace.done.set()

    @app_commands.command(name="play", description="Поставить трек, плейлист, аудиофайл или радио")
    @app_commands.describe(debug="Личная диагностика на 15 минут (владелец бота)")
    @app_commands.describe(query="Название трека или ссылка", next="Поставить следующим", attachment="Аудиофайл")
    @app_commands.guild_only()
    async def play(
        self,
        interaction: discord.Interaction,
        query: str | None = None,
        next: bool = False,
        attachment: discord.Attachment | None = None,
        debug: bool | None = None,
    ) -> None:
        request = await self._request(interaction)
        if request is None:
            return
        query = (query or "").strip()
        if (query and attachment is not None) or (not query and attachment is None and debug is None):
            await interaction.response.send_message("Укажите название, ссылку или один аудиофайл.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        key = request.guild.id, interaction.user.id
        now = self.service.now()
        if self._debug_until.get(key, 0) <= now:
            self._debug_until.pop(key, None)
        if debug is not None or key in self._debug_until:
            if not await self.bot.is_owner(interaction.user):
                self._debug_until.pop(key, None)
                if debug is not None:
                    await interaction.followup.send("Диагностика доступна только владельцу бота.", ephemeral=True)
                    return
            elif debug is True:
                self._debug_until[key] = now + 900
            elif debug is False:
                self._debug_until.pop(key, None)
        if not query and attachment is None:
            state = "включена на 15 минут" if debug else "выключена"
            await interaction.followup.send(f"Личная диагностика {state}.", ephemeral=True)
            return
        url = direct_media_url(query)
        trace = None
        if key in self._debug_until:
            trace = PlayTrace(["вложение" if attachment else "ссылка" if url else "поиск"])
            request = replace(request, trace=trace)
        options = playlist_options(query) if query and url is None else None
        if options:
            playlist, video = options

            async def submit(click: discord.Interaction, whole: bool) -> None:
                async with self.service.locks[request.guild.id]:
                    _, error = await self._validate(request, click.user)
                if error:
                    await click.edit_original_response(content=error)
                    return
                await self._start_play(
                    request, click, playlist if whole or not video else video, next,
                    playlist_choice=whole,
                )

            label = "Только этот трек" if video else "Только первый доступный трек"
            view = PlaylistChoice(interaction.user.id, request.guild.id, label, submit)
            await interaction.followup.send("Что поставить в очередь?", view=view, ephemeral=True)
            return
        await self._start_play(request, interaction, query, next, url=url, attachment=attachment)

    async def _start_play(
        self, request: SessionRequest, interaction: discord.Interaction, query: str, next_up: bool,
        *, url: str | None = None, attachment: discord.Attachment | None = None,
        playlist_choice: bool | None = None,
    ) -> None:
        trace = request.trace
        try:
            if attachment is not None or url is not None:
                message = await self._play_media(request, interaction, url or "", attachment, next_up=next_up)
            else:
                message = await self._play_query(request, interaction, query, next_up, playlist_choice)
            message, receipt = message if isinstance(message, tuple) else (message, None)
            content = f"{message}\n{trace.report()}" if trace else message
            if playlist_choice is not None:
                reply = await interaction.edit_original_response(content=content, view=receipt, allowed_mentions=_NO_MENTIONS)
            else:
                reply = await interaction.followup.send(
                    content, ephemeral=True, wait=trace is not None, allowed_mentions=_NO_MENTIONS,
                    **({"view": receipt} if receipt else {}),
                )
            if trace and trace.attempt is not None:
                try:
                    await asyncio.wait_for(trace.done.wait(), timeout=12)
                except TimeoutError:
                    trace.steps.append("за 12 с прогресс не подтверждён")
                if receipt is not None and receipt.is_finished():
                    return
                await reply.edit(content=f"{message}\n{trace.report()}", allowed_mentions=_NO_MENTIONS)
        finally:
            if trace and trace.attempt is not None:
                self._traces.pop(trace.attempt, None)

    async def _play_query(
        self, request: SessionRequest, interaction: discord.Interaction, query: str, next_up: bool,
        playlist_choice: bool | None = None,
    ) -> PlayResult:
        result, message = await self._lookup(query, interaction.user.id, limit=1)
        if request.trace:
            request.trace.steps.append(f"найдено {len(result.tracks)}" if result else "поиск не удался")
        if result is not None:
            if result.playlist and not result.tracks:
                return "В плейлисте нет доступных треков."
            if result.playlist and playlist_choice is not False:
                message = await self._import_playlist(request, interaction, result, next_up=next_up)
            elif result.tracks:
                message = await self._enqueue(request, interaction, result.tracks[0], next_up=next_up)
            else:
                message = _NO_RESULTS
        return message

    async def _play_media(
        self,
        request: SessionRequest,
        interaction: discord.Interaction,
        url: str,
        attachment: discord.Attachment | None,
        *,
        next_up: bool,
    ) -> PlayResult:
        if self._media is None:
            return "Сейчас не получается открыть файл. Попробуйте позже."
        guild_id = request.guild.id
        async with self.service.locks[guild_id]:
            _, error = await self._validate(request, interaction.user)
        if error is not None:
            return error
        prepared: PreparedMedia | None = None
        track: Track | None = None
        try:
            prepared = await self._media.prepare((guild_id, request.epoch), url, attachment=attachment)
            if request.trace:
                request.trace.steps.append("файл или поток доступен")
            track = await self._audio.resolve_media(prepared, interaction.user.id)
            return await self._enqueue(request, interaction, track, next_up=next_up)
        except MediaError as exc:
            if request.trace:
                request.trace.steps.append("ошибка чтения аудио")
            return str(exc)
        except SourceUnavailable:
            if self.service.epoch(guild_id) != request.epoch:
                return _SESSION_ENDED
            return "Не удалось включить аудио. Попробуйте другой файл."
        except AudioUnavailable:
            return _AUDIO_UNAVAILABLE
        finally:
            session = self.service.sessions.get(guild_id)
            if prepared is not None and (
                track is None or session is None or not (
                    (session.current is not None and session.current.track is track)
                    or any(pending is track for pending in session.pending)
                )
            ):
                self._media.discard(prepared)

    @app_commands.command(name="search", description="Найти трек и выбрать запись")
    @app_commands.describe(query="Исполнитель и название трека")
    @app_commands.guild_only()
    async def search(self, interaction: discord.Interaction, query: str) -> None:
        await self.run_search(interaction, query)

    async def run_search(self, interaction: discord.Interaction, query: str, bound_session: MusicSession | None = None) -> None:
        request = await self._request(interaction)
        if request is None:
            return
        if bound_session is not None and request.session is not bound_session:
            await interaction.response.send_message(_SESSION_ENDED, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        result, message = await self._lookup(query, interaction.user.id, limit=5)
        if result is not None:
            async with self.service.locks[request.guild.id]:
                session, message = await self._validate(request, interaction.user)
                if session is not None:
                    request = replace(request, session=session, room_revision=session.room_revision)
            if message is None and result.playlist:
                message = "Чтобы добавить плейлист, используйте /play."
            if message is None and result.tracks:
                view = SearchChoices(self, request, interaction.user.id, result.tracks[:5])
                await interaction.followup.send("Выберите трек.", view=view, ephemeral=True, allowed_mentions=_NO_MENTIONS)
                return
        await interaction.followup.send(message or _NO_RESULTS, ephemeral=True, allowed_mentions=_NO_MENTIONS)

    async def _import_playlist(
        self, request: SessionRequest, interaction: discord.Interaction, result: TrackResults, *, next_up: bool
    ) -> PlayResult:
        guild = request.guild
        added = 0
        after = None
        error = None
        for offset in range(0, len(result.tracks), _PLAYLIST_BATCH_SIZE):
            batch = result.tracks[offset:offset + _PLAYLIST_BATCH_SIZE]
            async with self.service.locks[guild.id]:
                session, error = await self._validate(request, interaction.user)
                if error is not None:
                    break
                try:
                    if session is None:
                        session, error = await self._open(request, interaction.user)
                        if error is not None:
                            break
                    request = replace(request, session=session, room_revision=session.room_revision)
                    session.enqueue_batch(batch, next_up=next_up, after=after)
                    added += len(batch)
                    after = batch[-1]
                    self._show_status(session, interaction)
                    if session.recovery_deadline is None and (attempt := session.start_next()) is not None:
                        self._watch_start(request, attempt)
                        await self.service.play_attempt(guild, session, attempt)
                except AudioUnavailable:
                    error = _AUDIO_UNAVAILABLE
                    break
            await asyncio.sleep(0)
        duration = playlist_duration(result.tracks[:added])
        summary = f"Добавлено треков: {added} · Длительность: {duration}"
        if result.unavailable:
            summary += f"\nНедоступно: {result.unavailable}. Учтены записи, которые вернул источник."
        if error or not added or self.service.sessions.get(guild.id) is not request.session:
            return f"{error}\n{summary}" if error else summary
        return f"✅ **Плейлист добавлен**\n{summary}", ReceiptView(self, request.session, interaction.user.id, None)

    async def _enqueue(
        self, request: SessionRequest, interaction: discord.Interaction, track: Track, *, next_up: bool
    ) -> PlayResult:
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
                # Receipts target a single queue entry, even for cached search results.
                if any(item is track for item in session.pending) or (session.current and session.current.track is track):
                    track = replace(track)
                session.enqueue(track, next_up=next_up)
                self._show_status(session, interaction)
                attempt = None
                if session.recovery_deadline is None:
                    attempt = session.start_next()
                    if attempt is not None:
                        self._watch_start(request, attempt)
                        await self.service.play_attempt(guild, session, attempt)
            except AudioUnavailable:
                return _AUDIO_UNAVAILABLE

            if attempt is not None and attempt.track is track:
                return f"Запускаю **{track_label(track)}**."
            if attempt is not None:
                position -= 1
            return queued_text(session, track, position), ReceiptView(self, session, interaction.user.id, track)

    @app_commands.command(name="player", description="Вернуть плеер вниз чата")
    @app_commands.guild_only()
    async def player(self, interaction: discord.Interaction) -> None:
        request = await self._request(interaction)
        if request is None:
            return
        await interaction.response.defer(ephemeral=True)
        status = None
        async with self.service.locks[request.guild.id]:
            session, error = await self._validate(request, interaction.user)
            if error is None and (session is None or session is not request.session):
                error = _NO_TRACK
            if error is None:
                status = self._statuses.get(session)
                if status is None or interaction.channel is None:
                    error = "Плеер ещё не открыт."
                elif status.channel.id != interaction.channel.id:
                    error = f"Вызовите /player в <#{status.channel.id}>."
                elif status.message is None or status.repost:
                    error = "Плеер уже обновляется."
                elif getattr(status.channel, "last_message_id", None) == status.message.id:
                    error = "Плеер уже внизу чата."
                else:
                    previous = status.message
                    status.repost = True
                    self._status_changed(session)
                    task = status.task
        if error is not None:
            message = error
        else:
            await asyncio.shield(task)
            if session.ended:
                message = _SESSION_ENDED
            elif status.message is None or status.message is previous:
                message = "Не удалось переместить плеер."
            else:
                message = "Плеер внизу чата."
        await interaction.followup.send(message, ephemeral=True, allowed_mentions=_NO_MENTIONS)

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
        failed: Track | None = None,
    ) -> None:
        request = await self._request(interaction)
        if request is None:
            return

        if bound_session is not None and bound_session is not request.session:
            await interaction.response.send_message(_SESSION_ENDED, ephemeral=True)
            return
        attempt = bound_attempt if bound_session is not None else request.session.current if request.session else None

        view = None
        await interaction.response.defer(ephemeral=True, thinking=bound_session is not None)
        async with self.service.locks[request.guild.id]:
            session, message = await self._validate(request, interaction.user)
            if message is None:
                if session is None or request.session is None:
                    message = _NO_TRACK
                elif action == "queue":
                    view = QueueView(self, session, interaction.user.id)
                    message = None
                elif action == "volume_menu":
                    view = VolumeControls(self, session)
                    message = f"Громкость для всех · {session.volume}%. Для точной настройки используйте /volume."
                elif action == "retry":
                    if session.recovery_deadline is not None:
                        message = _RECOVERING
                    elif failed is None or session.failed_track is not failed or session.current is not None or failed.source in _TEMPORARY_SOURCES:
                        message = "Плеер уже обновился."
                    else:
                        session.enqueue(replace(failed, requester_id=interaction.user.id), next_up=True)
                        try:
                            attempt = session.start_next()
                            assert attempt is not None
                            await self.service.play_attempt(request.guild, session, attempt)
                            message = f"Запускаю **{track_label(failed)}**."
                        except AudioUnavailable:
                            self.service.transport_lost(request.guild, session)
                            message = _RECOVERING
                else:
                    try:
                        message = await self._apply_control(request.guild, session, action, attempt, value)
                    except AudioUnavailable:
                        message = _AUDIO_UNAVAILABLE
        if isinstance(view, QueueView):
            await interaction.followup.send(view=view, ephemeral=True, allowed_mentions=_NO_MENTIONS)
        else:
            await interaction.followup.send(message, ephemeral=True, allowed_mentions=_NO_MENTIONS, **({"view": view} if view else {}))

    async def _apply_control(
        self, guild: discord.Guild, session: MusicSession, action: str, attempt: PlaybackAttempt | None, value: int
    ) -> str:
        if action == "stop":
            await self.service.end(guild, session)
            return "Музыка остановлена, очередь очищена."
        if session.recovery_deadline is not None:
            return _RECOVERING
        if action == "volume":
            await self._audio.volume(guild, value)
            session.volume = value
            self._status_changed(session)
            return f"Громкость {value}%."
        if attempt is None:
            return _NO_TRACK
        if session.current is not attempt:
            return "Этот трек уже закончился."

        if action == "repeat":
            session.repeat_one = not session.repeat_one
            self._status_changed(session)
            return "Повтор трека включён." if session.repeat_one else "Повтор выключен."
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
            self._status_changed(session)
            return f"Воспроизведение с {value} с."

        paused = action == "pause"
        if session.paused != paused:
            await self._audio.pause(guild, paused)
            session.paused = paused
            self._status_changed(session)
        return "Воспроизведение приостановлено." if paused else "Воспроизведение продолжено."

    @staticmethod
    def _playback_state(session: MusicSession) -> str:
        if session.paused:
            return "На паузе"
        if session.current and session.progress_attempt == session.current.id:
            return "Сейчас играет"
        return "Запускаю"

    async def track_ended(self, guild: discord.Guild, attempt_id: UUID, *, finished: bool = True) -> None:
        async with self.service.locks[guild.id]:
            session = self.service.sessions.get(guild.id)
            if (
                session is None
                or session.current is None
                or session.current.id != attempt_id
                or session.retrying == attempt_id
                or not await self.service.synchronize(guild, session)
            ):
                return
            if not finished:
                session.repeat_one = False
            await self.service.track_ended(guild, session, attempt_id)

    @commands.Cog.listener()
    async def on_wavelink_track_start(self, payload: "wavelink.TrackStartEventPayload") -> None:
        player = payload.player
        if player is None or player.guild is None:
            return
        session = self.service.sessions.get(player.guild.id)
        if session is None or session.connection is not player or session.current is None:
            return
        attempt_id = playable_attempt_id(payload.track)
        node_id = self._audio.node_session_id(player)
        if attempt_id == session.current.id and node_id is not None:
            session.position_attempt = attempt_id, node_id
            self._record(attempt_id, "TrackStart", final=False)

    @commands.Cog.listener()
    async def on_wavelink_track_end(self, payload: "wavelink.TrackEndEventPayload") -> None:
        if payload.player is None or payload.player.guild is None or payload.reason in {"cleanup", "replaced"}:
            return
        attempt_id = event_attempt_id(payload)
        if attempt_id is not None:
            if payload.reason.casefold() == "loadfailed":
                # The exception with the provider reason can follow the end event.
                self._record(attempt_id, "TrackEnd (loadFailed)", final=False)
                if trace := self._traces.get(attempt_id):
                    asyncio.get_running_loop().call_later(0.5, trace.done.set)
                await self.service.track_failed(
                    payload.player.guild, attempt_id, reason="Не удалось загрузить запись", diagnostic="load_failed",
                )
            else:
                finished = payload.reason.casefold() == "finished"
                session = self.service.sessions.get(payload.player.guild.id)
                if (
                    finished and session is not None and session.current is not None
                    and session.current.id == attempt_id and session.current.track.source == "YouTube"
                    and session.progress_attempt != attempt_id
                ):
                    # YouTube may send finished just before the matching TrackException.
                    # Let it claim the attempt without holding the guild lock.
                    await asyncio.sleep(0.5)
                self._record(attempt_id, "TrackEnd до подтверждения прогресса")
                await self.track_ended(payload.player.guild, attempt_id, finished=finished)

    @commands.Cog.listener()
    async def on_wavelink_track_exception(self, payload: "wavelink.TrackExceptionEventPayload") -> None:
        if payload.player is None or payload.player.guild is None:
            return
        attempt_id = playable_attempt_id(payload.track)
        if attempt_id is not None:
            cause = payload.exception.get("cause") or ""
            all_clients_failed = "AllClientsFailed" in cause
            self._record(attempt_id, "AllClientsFailed" if all_clients_failed else "TrackException")
            reason = _SOURCE_PLAYBACK_FAILED if all_clients_failed else "Ошибка воспроизведения"
            error = f"{cause} {payload.exception.get('message') or ''}".casefold()
            diagnostic = "track_exception"
            if all_clients_failed:
                diagnostic = "all_clients_failed"
            elif any(marker in error for marker in ("unsupported format", "unknown file format", "unsupported audio format")):
                diagnostic = "unsupported_audio_format"
            await self.service.track_failed(
                payload.player.guild, attempt_id, retry=payload.exception.get("severity") != "common", reason=reason,
                diagnostic=diagnostic,
            )

    @commands.Cog.listener()
    async def on_wavelink_track_stuck(self, payload: "wavelink.TrackStuckEventPayload") -> None:
        if payload.player is None or payload.player.guild is None:
            return
        attempt_id = playable_attempt_id(payload.track)
        if attempt_id is not None:
            self._record(attempt_id, "TrackStuck")
            await self.service.track_failed(
                payload.player.guild, attempt_id, reason="Воспроизведение зависло", diagnostic="track_stuck",
            )

    async def _player_connection(self, player: "wavelink.Player", *, connected: bool, position: int = 0) -> None:
        if player is None or player.guild is None:
            return
        guild = player.guild
        session = self.service.sessions.get(guild.id)
        if session is None or session.connection is not player:
            return
        attempt = session.current
        confirmed = session.position_attempt
        seek_revision = session.seek_revision
        async with self.service.locks[guild.id]:
            if self.service.sessions.get(guild.id) is not session or not await self.service.synchronize(guild, session):
                return
            if not connected:
                if attempt:
                    self._record(attempt.id, "нет голосового подключения")
                self.service.transport_lost(guild, session)
            elif session.recovery_deadline is not None:
                await self.service.recover(guild, session)
            elif (
                attempt is not None
                and session.current is attempt
                and session.seek_revision == seek_revision
                and confirmed is not None
                and confirmed == (attempt.id, self._audio.node_session_id(player))
            ):
                if not session.paused and position > session.position_ms and session.progress_attempt != attempt.id:
                    session.progress_attempt = attempt.id
                    session.failed_track = None
                    self._record(attempt.id, f"голос подключён, позиция {position} мс")
                    self._status_changed(session)
                if not session.paused and attempt.track.duration_ms and position // _PROGRESS_INTERVAL_MS != session.position_ms // _PROGRESS_INTERVAL_MS:
                    self._status_changed(session)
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
    media = MediaRelay(settings.MUSIC_MEDIA_URL, settings.MUSIC_MEDIA_PORT)
    audio = LavalinkAudio(settings.LAVALINK_URL, settings.LAVALINK_PASSWORD, settings.MUSIC_SAMPLE_PATH, media=media)
    await bot.add_cog(Music(bot, audio, media=media))
