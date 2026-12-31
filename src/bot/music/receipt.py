from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

import discord

from src.bot.music.display import track_parts
from src.bot.music.queue_ui import QueueView
from src.bot.music.session import MusicSession, Track

if TYPE_CHECKING:
    from src.bot.cogs.music import Music


def _duration(track: Track) -> int | None:
    if track.is_stream or not track.duration_ms or track.duration_ms < 0:
        return None
    return track.duration_ms


def playlist_duration(tracks: Sequence[Track]) -> str:
    from src.bot.cogs.music import elapsed

    total = 0
    complete = True
    for track in tracks:
        duration = _duration(track)
        if duration is None:
            complete = False
        else:
            total += duration
    if complete:
        return elapsed(total)
    return f"не менее {elapsed(total)}" if total else "неизвестна"


def _wait_ms(session: MusicSession, position: int) -> int | None:
    if (
        session.current is None or session.paused or session.repeat_one
        or session.recovery_deadline is not None or session.retrying is not None
    ):
        return None
    current = _duration(session.current.track)
    if current is None:
        return None
    wait = max(0, current - session.position_ms)
    for earlier in session.pending[:position - 1]:
        duration = _duration(earlier)
        if duration is None:
            return None
        wait += duration
    return wait


def queued_text(session: MusicSession, track: Track, position: int) -> str:
    from src.bot.cogs.music import elapsed

    title, artist = track_parts(track)
    title = discord.utils.escape_markdown(title[:150])
    artist = discord.utils.escape_markdown(artist[:100])
    duration = _duration(track)
    length = "Прямой эфир" if track.is_stream else "Длительность неизвестна"
    if duration is not None:
        length = elapsed(duration)
    details = " · ".join(part for part in (artist, length) if part)
    timing = f"Позиция №{position}"
    wait = _wait_ms(session, position) if duration is not None else None
    if wait is not None:
        timing += f" · Ожидание ≈ {elapsed(wait)}"
    return f"✅ Добавлено в очередь\n**{title}**\n{details}\n{timing}"


class ReceiptView(discord.ui.View):
    def __init__(self, cog: Music, session: MusicSession, user_id: int, track: Track | None) -> None:
        super().__init__(timeout=120)
        self.cog, self.session, self.user_id, self.track = cog, session, user_id, track
        if track is None:
            self.remove_item(self.remove_track)

    @discord.ui.button(label="Открыть очередь", style=discord.ButtonStyle.primary)
    async def open_queue(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._act(interaction, remove=False)

    @discord.ui.button(label="Убрать трек", style=discord.ButtonStyle.secondary)
    async def remove_track(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._act(interaction, remove=True)

    async def _act(self, interaction: discord.Interaction, *, remove: bool) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Это подтверждение для другого слушателя.", ephemeral=True)
            return
        if remove and (self.track is None or self.track.requester_id != self.user_id):
            await interaction.response.send_message("Можно убрать только свой трек.", ephemeral=True)
            return
        request = await self.cog._request(interaction)
        if request is None:
            return
        if request.session is not self.session:
            await interaction.response.send_message("Музыкальная сессия завершилась.", ephemeral=True)
            return

        await interaction.response.defer()
        async with self.cog.service.locks[request.guild.id]:
            if self.is_finished():
                return
            session, error = await self.cog._validate(request, interaction.user)
            if error is None and session is self.session:
                self.stop()
                if remove:
                    content, view = self._remove_pending(), None
                else:
                    content, view = None, QueueView(self.cog, session, self.user_id)
            else:
                error = error or "Музыкальная сессия завершилась."

        if error:
            await interaction.followup.send(error, ephemeral=True)
            return
        await interaction.edit_original_response(content=content, view=view, allowed_mentions=discord.AllowedMentions.none())

    def _remove_pending(self) -> str:
        if self.session.current and self.session.current.track is self.track:
            return "Этот трек уже играет."
        for index, item in enumerate(self.session.pending):
            if item is self.track and self.cog.service.edit_queue(self.session, index, "remove"):
                return "Трек убран из очереди."
        return "Этого трека уже нет в очереди."
