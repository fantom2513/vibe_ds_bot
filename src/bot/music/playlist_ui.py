from collections.abc import Awaitable, Callable

import discord


class PlaylistChoice(discord.ui.View):
    def __init__(
        self,
        requester_id: int,
        guild_id: int,
        single_label: str,
        submit: Callable[[discord.Interaction, bool], Awaitable[None]],
    ) -> None:
        super().__init__(timeout=120)
        self.requester_id = requester_id
        self.guild_id = guild_id
        self.single_label = single_label
        self.submit = submit
        self._render(whole=True)

    def _render(self, whole: bool) -> None:
        # Each callback belongs to the choice the user saw when clicking.
        self.clear_items()
        self.select = select = discord.ui.Select(
            row=0,
            options=[
                discord.SelectOption(label="Весь плейлист", value="whole", default=whole),
                discord.SelectOption(label=self.single_label, value="single", default=not whole),
            ],
        )
        self.start = start = discord.ui.Button(label="Запустить", style=discord.ButtonStyle.primary, row=1)

        async def allowed(interaction: discord.Interaction) -> bool:
            if interaction.user.id != self.requester_id or getattr(interaction.guild, "id", None) != self.guild_id:
                await interaction.response.send_message("Выбор доступен только автору команды.", ephemeral=True)
                return False
            if self.is_finished() or self.select is not select:
                await interaction.response.send_message("Этот выбор уже недоступен.", ephemeral=True)
                return False
            return True

        async def choose(interaction: discord.Interaction) -> None:
            if not await allowed(interaction):
                return
            value = interaction.data["values"][0]
            if value not in ("whole", "single"):
                await interaction.response.send_message("Выберите вариант из списка.", ephemeral=True)
                return
            self._render(whole=value == "whole")
            await interaction.response.edit_message(view=self)

        async def confirm(interaction: discord.Interaction) -> None:
            if not await allowed(interaction):
                return
            self.stop()
            content = "Загружаю плейлист…" if whole else "Загружаю трек…"
            await interaction.response.edit_message(content=content, view=None)
            await self.submit(interaction, whole)

        select.callback = choose
        start.callback = confirm
        self.add_item(select)
        self.add_item(start)
