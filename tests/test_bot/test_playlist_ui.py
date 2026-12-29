import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.bot.music.playlist_ui import PlaylistChoice


def click(user=1, guild=2, value="single"):
    return SimpleNamespace(
        user=SimpleNamespace(id=user),
        guild=SimpleNamespace(id=guild),
        data={"values": [value]},
        response=SimpleNamespace(edit_message=AsyncMock(), send_message=AsyncMock()),
    )


@pytest.mark.parametrize("label", ["Только этот трек", "Только первый трек"])
@pytest.mark.parametrize("choices, whole", [((), True), (("single",), False), (("single", "whole"), True)])
async def test_only_confirmation_submits_visible_choice(label, choices, whole):
    confirm = click()

    async def submitted(interaction, selected):
        assert view.is_finished()
        edit = interaction.response.edit_message.await_args.kwargs
        assert edit["content"] and edit["view"] is None

    submit = AsyncMock(side_effect=submitted)
    view = PlaylistChoice(1, 2, label, submit)
    assert view.timeout == 120
    assert view.start.label == "Запустить"
    assert [(o.label, o.default) for o in view.select.options] == [("Весь плейлист", True), (label, False)]
    for value in choices:
        change = click(value=value)
        await view.select.callback(change)
        assert change.response.edit_message.await_args.kwargs["view"] is view
        assert [o.value for o in view.select.options if o.default] == [value]
    submit.assert_not_awaited()
    await view.start.callback(confirm)
    submit.assert_awaited_once_with(confirm, whole)


@pytest.mark.parametrize("user,guild", [(3, 2), (1, 4)])
async def test_foreign_interactions_cannot_change_or_confirm(user, guild):
    submit = AsyncMock()
    view = PlaylistChoice(1, 2, "Только этот трек", submit)
    for control in (view.select, view.start):
        other = click(user, guild)
        await control.callback(other)
        assert other.response.send_message.await_args.kwargs["ephemeral"]
        other.response.edit_message.assert_not_awaited()
    assert not view.is_finished() and view.select.options[0].default
    submit.assert_not_awaited()


async def test_stale_controls_and_expired_view_cannot_submit():
    submit = AsyncMock()
    view = PlaylistChoice(1, 2, "Только этот трек", submit)
    old_select, old_start = view.select, view.start
    await view.select.callback(click())
    await old_select.callback(click(value="whole"))
    await old_start.callback(click())
    assert view.select.options[1].default and not view.is_finished()
    view.stop()
    await view.start.callback(click())
    submit.assert_not_awaited()


async def test_double_click_and_late_selection_during_confirmation():
    submit = AsyncMock()
    view = PlaylistChoice(1, 2, "Только первый трек", submit)
    first = click()
    editing, release = asyncio.Event(), asyncio.Event()

    async def delay(**kwargs):
        editing.set()
        await release.wait()

    first.response.edit_message.side_effect = delay
    task = asyncio.create_task(view.start.callback(first))
    try:
        await asyncio.wait_for(editing.wait(), 1)
        await view.start.callback(click())
        await view.select.callback(click())
        submit.assert_not_awaited()
    finally:
        release.set()
        await task
    submit.assert_awaited_once_with(first, True)
