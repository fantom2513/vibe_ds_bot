from __future__ import annotations

from typing import TYPE_CHECKING

import discord

from src.bot.music.display import track_parts

if TYPE_CHECKING:
    from src.bot.cogs.music import Music
    from src.bot.music.session import MusicSession, Track


def _track_row(index: int, track: Track) -> discord.ui.TextDisplay:
    from src.bot.cogs.music import elapsed

    title, artist = track_parts(track)
    title = discord.utils.escape_markdown(title[:150])
    artist = discord.utils.escape_markdown(artist[:100])
    duration = "Прямой эфир" if track.is_stream else ""
    if not track.is_stream and track.duration_ms:
        duration = elapsed(track.duration_ms)
    details = " · ".join(part for part in (artist, duration) if part)
    text = f"{index + 1}. **{title}**"
    return discord.ui.TextDisplay(f"{text}\n-# {details}" if details else text)


class QueueView(discord.ui.LayoutView):
    """Private controls bound to one rendering of the pending queue."""

    page_size = 4

    def __init__(self, cog: Music, session: MusicSession, user_id: int) -> None:
        super().__init__(timeout=120)
        self.cog, self.session, self.user_id = cog, session, user_id
        self.page = 0
        self.selected: int | None = None
        self.snapshot = session.pending
        self._render()

    def _render(self, *, stale: bool = False) -> None:
        self.clear_items()
        count = len(self.snapshot)
        pages = max(1, (count + self.page_size - 1) // self.page_size)
        self.page = max(0, min(self.page, pages - 1))
        start = self.page * self.page_size
        panel = discord.ui.Container(discord.ui.TextDisplay(f"### Очередь · {count}"), accent_colour=0xA7AFFF)

        if self.session.current:
            now, _ = track_parts(self.session.current.track)
            panel.add_item(discord.ui.TextDisplay(f"-# Сейчас · **{discord.utils.escape_markdown(now[:80])}**"))

        def button(label: str, action: str, index: int, disabled: bool = False) -> discord.ui.Button:
            item = discord.ui.Button(label=label, disabled=disabled, style=discord.ButtonStyle.secondary)

            async def click(interaction: discord.Interaction) -> None:
                await self._act(interaction, panel, action, index)

            item.callback = click
            return item

        if stale:
            panel.add_item(discord.ui.TextDisplay("Очередь изменилась. Проверьте список и повторите действие."))
        if count:
            panel.add_item(discord.ui.Separator())
        if not count:
            panel.add_item(discord.ui.TextDisplay("Очередь пуста."))
        for index, track in enumerate(self.snapshot[start:start + self.page_size], start):
            selected = self.selected == index
            menu = button("Скрыть" if selected else "•••", "select", index)
            panel.add_item(discord.ui.Section(_track_row(index, track), accessory=menu))
            if selected:
                remove = button("Убрать", "remove", index)
                remove.style = discord.ButtonStyle.danger
                panel.add_item(discord.ui.ActionRow(
                    button("↑ Выше", "up", index, index == 0),
                    button("↓ Ниже", "down", index, index == count - 1),
                    remove,
                ))
        if pages > 1:
            panel.add_item(discord.ui.ActionRow(
                button("←", "page", self.page - 1, self.page == 0),
                discord.ui.Button(label=f"{self.page + 1} / {pages}", disabled=True),
                button("→", "page", self.page + 1, self.page == pages - 1),
            ))
        self.add_item(panel)

    async def _act(
        self, interaction: discord.Interaction, panel: discord.ui.Container, action: str, index: int
    ) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Управлять очередью может только тот, кто её открыл.", ephemeral=True)
            return
        request = await self.cog._request(interaction)
        if request is None:
            return
        if request.session is not self.session:
            await interaction.response.send_message("Музыкальная сессия завершилась. Повторите команду.", ephemeral=True)
            return
        await interaction.response.defer()
        async with self.cog.service.locks[request.guild.id]:
            # A second click may already be queued when the first one replaces the panel.
            if self.is_finished() or panel is not self.children[0]:
                return
            session, error = await self.cog._validate(request, interaction.user)
            if error is not None or session is not self.session:
                await interaction.followup.send(error or "Музыкальная сессия завершилась. Повторите команду.", ephemeral=True)
                return
            pending = session.pending
            stale = len(pending) != len(self.snapshot) or any(a is not b for a, b in zip(pending, self.snapshot))
            if stale:
                self.snapshot = pending
                self.selected = None
            elif action == "select":
                self.selected = None if self.selected == index else index
            elif action == "page":
                self.selected = None
                self.page = index
            elif self.selected == index and self.cog.service.edit_queue(session, index, action):
                self.snapshot = session.pending
                self.selected = None if action == "remove" else index + (-1 if action == "up" else 1)
                if self.selected is not None:
                    self.page = self.selected // self.page_size
            self._render(stale=stale)
        await interaction.edit_original_response(view=self, allowed_mentions=discord.AllowedMentions.none())
