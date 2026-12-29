from __future__ import annotations

from typing import TYPE_CHECKING

import discord

if TYPE_CHECKING:
    from src.bot.cogs.music import Music, SessionRequest
    from src.bot.music.session import MusicSession, Track


class SearchChoices(discord.ui.View):
    def __init__(self, cog: Music, request: SessionRequest, requester_id: int, tracks: tuple[Track, ...]) -> None:
        super().__init__(timeout=120)
        from src.bot.cogs.music import search_description

        self.cog = cog
        self.request = request
        self.requester_id = requester_id
        self.tracks = tracks
        self.next_up = False
        self.select = discord.ui.Select(
            placeholder="Выберите трек",
            options=[
                discord.SelectOption(
                    label=" ".join(track.title.split())[:100] or "Без названия",
                    description=search_description(track),
                    value=str(index),
                )
                for index, track in enumerate(tracks)
            ],
        )
        self.select.callback = self.choose
        self.add_item(self.select)

    async def _allowed(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.requester_id or getattr(interaction.guild, "id", None) != self.request.guild.id:
            await interaction.response.send_message("Выбрать трек может только автор поиска.", ephemeral=True)
            return False
        if self.is_finished():
            await interaction.response.send_message("Этот выбор уже недоступен.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Следующим: выкл.", style=discord.ButtonStyle.secondary)
    async def toggle_next(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._allowed(interaction):
            return
        self.next_up = not self.next_up
        button.label = "Следующим: вкл." if self.next_up else "Следующим: выкл."
        button.style = discord.ButtonStyle.primary if self.next_up else discord.ButtonStyle.secondary
        await interaction.response.edit_message(view=self)

    async def choose(self, interaction: discord.Interaction) -> None:
        if not await self._allowed(interaction):
            return
        track = self.tracks[int(self.select.values[0])]
        self.stop()
        await interaction.response.edit_message(view=None)
        message = await self.cog._enqueue(self.request, interaction, track, next_up=self.next_up)
        content, receipt = message if isinstance(message, tuple) else (message, None)
        await interaction.edit_original_response(content=content, view=receipt, allowed_mentions=discord.AllowedMentions.none())


class SearchModal(discord.ui.Modal, title="Найти трек"):
    query = discord.ui.TextInput(label="Исполнитель и название", max_length=200)

    def __init__(self, cog: Music, session: MusicSession) -> None:
        super().__init__(timeout=120)
        self.cog = cog
        self.session = session

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.run_search(interaction, str(self.query), self.session)
