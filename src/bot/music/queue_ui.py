from __future__ import annotations

from typing import TYPE_CHECKING

import discord

if TYPE_CHECKING:
    from src.bot.cogs.music import Music
    from src.bot.music.session import MusicSession


_PAGE_SIZE = 10


class QueueView(discord.ui.View):
    """A private, snapshot-bound editor for the pending queue."""

    page_size = _PAGE_SIZE

    def __init__(self, cog: Music, session: MusicSession, user_id: int) -> None:
        super().__init__(timeout=120)
        self.cog, self.session, self.user_id = cog, session, user_id
        self.revision = 0
        self.page = 0
        self.selected: int | None = None
        self.snapshot = session.pending
        self._render()

    def text(self) -> str:
        from src.bot.cogs.music import Music

        return Music._queue_text(self.session, self.page)

    def _render(self) -> None:
        from src.bot.cogs.music import track_label

        revision = self.revision
        self.clear_items()
        pages = max(1, (len(self.snapshot) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        self.page = max(0, min(self.page, pages - 1))
        start = self.page * _PAGE_SIZE
        if self.snapshot:
            select = discord.ui.Select(placeholder="Выберите трек", options=[
                discord.SelectOption(label=f"{i + 1}. {track_label(track)}"[:100], value=str(i), default=i == self.selected)
                for i, track in enumerate(self.snapshot[start:start + _PAGE_SIZE], start)
            ], row=0)
            async def select_track(interaction: discord.Interaction) -> None:
                await self._act(interaction, "select", int(interaction.data["values"][0]), revision=revision)

            select.callback = select_track
            self.add_item(select)
        if not self.snapshot:
            return
        for label, action, disabled in (
            ("←", "previous", self.page == 0),
            ("→", "next", self.page + 1 >= pages),
            ("Вверх", "up", self.selected is None or self.selected == 0),
            ("Вниз", "down", self.selected is None or self.selected >= len(self.snapshot) - 1),
            ("Убрать", "remove", self.selected is None),
        ):
            if pages == 1 and action in ("previous", "next"):
                continue
            button = discord.ui.Button(label=label, disabled=disabled, style=discord.ButtonStyle.secondary, row=1)
            async def callback(interaction: discord.Interaction, action: str = action) -> None:
                await self._act(interaction, action, revision=revision)
            button.callback = callback
            self.add_item(button)

    async def _act(
        self, interaction: discord.Interaction, action: str, selected: int | None = None, *, revision: int | None = None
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
        if revision is None:
            revision = self.revision
        await interaction.response.defer()
        async with self.cog.service.locks[request.guild.id]:
            if revision != self.revision:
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
                self.selected = selected if selected is not None and 0 <= selected < len(pending) else None
            elif action in ("previous", "next"):
                self.page += -1 if action == "previous" else 1
                self.selected = None
            elif self.selected is not None and action in ("up", "down", "remove"):
                index = self.selected
                if self.cog.service.edit_queue(session, index, action):
                    self.snapshot = session.pending
                    self.selected = None if action == "remove" else index + (-1 if action == "up" else 1)
                    if self.selected is not None:
                        self.page = self.selected // _PAGE_SIZE
            self.revision += 1
            self._render()
            content = self.text()
            if stale:
                content += "\nОчередь изменилась. Выберите трек заново."
        await interaction.edit_original_response(content=content, view=self, allowed_mentions=discord.AllowedMentions.none())
