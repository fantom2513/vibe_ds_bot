import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from src.bot.music.queue_ui import QueueView
from src.bot.music.service import MusicService
from src.bot.music.session import MusicSession, Track


def track(title):
    return Track(title, title, "YouTube", 1, 198000, True, artist="Июль")


def queue(*titles):
    session = MusicSession(10)
    for title in titles:
        session.enqueue(track(title))
    request = SimpleNamespace(session=session, guild=SimpleNamespace(id=1))
    cog = SimpleNamespace(
        service=MusicService(Mock(), Mock()),
        _request=AsyncMock(return_value=request),
        _validate=AsyncMock(return_value=(session, None)),
    )
    return QueueView(cog, session, 7)


def interaction(user=7):
    return SimpleNamespace(
        user=SimpleNamespace(id=user),
        response=AsyncMock(),
        followup=AsyncMock(),
        edit_original_response=AsyncMock(),
    )


def button(view, label, row=0):
    return [b for b in view.walk_children() if isinstance(b, discord.ui.Button) and b.label == label][row]


def text(view):
    return "\n".join(item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay))


@pytest.mark.asyncio
async def test_four_rows_metadata_and_component_budget():
    view = queue("A*B", "B", "C", "D", "E")
    assert isinstance(view, discord.ui.LayoutView)
    assert isinstance(view.children[0], discord.ui.Container)
    assert "Очередь · 5" in text(view)
    assert r"1. **A\*B**" in text(view)
    assert "-# Июль · 3:18" in text(view)
    assert "4. **D**" in text(view) and "5. **E**" not in text(view)
    assert len([item for item in view.walk_children() if isinstance(item, discord.ui.Section)]) == 4
    assert not any(getattr(item, "label", None) == "Убрать" for item in view.walk_children())
    await button(view, "•••").callback(interaction())
    assert button(view, "↑ Выше").disabled and not button(view, "↓ Ниже").disabled
    await button(view, "Скрыть").callback(interaction())
    assert view.selected is None
    assert not any(isinstance(item, discord.ui.Select) for item in view.walk_children())
    assert len(list(view.walk_children())) <= 40


@pytest.mark.asyncio
async def test_moves_follow_track_across_pages_and_removal_clamps_page():
    view = queue("A", "B", "C", "D", "E")
    await button(view, "•••", 3).callback(interaction())
    await button(view, "↓ Ниже").callback(interaction())
    assert "5. **D**" in text(view) and button(view, "↓ Ниже").disabled
    await button(view, "↑ Выше").callback(interaction())
    assert "4. **D**" in text(view)
    await button(view, "→").callback(interaction())
    assert "5. **E**" in text(view)
    click = interaction()
    await button(view, "•••").callback(interaction())
    await button(view, "Убрать").callback(click)
    assert [t.title for t in view.session.pending] == list("ABCD")
    assert "Очередь · 4" in text(view) and "4. **D**" in text(view)
    click.edit_original_response.assert_awaited_once()
    edit = click.edit_original_response.await_args.kwargs
    assert edit["view"] is view and "content" not in edit
    assert edit["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()


@pytest.mark.asyncio
async def test_empty_after_last_removal():
    view = queue("A")
    await button(view, "•••").callback(interaction())
    await button(view, "Убрать").callback(interaction())
    assert "Очередь · 0" in text(view) and "Очередь пуста" in text(view)
    assert not any(isinstance(item, discord.ui.Button) for item in view.walk_children())


@pytest.mark.asyncio
async def test_stale_snapshot_does_not_remove_identical_replacement():
    view = queue("A")
    click = interaction()
    await button(view, "•••").callback(interaction())
    deferred = asyncio.Event()
    click.response.defer.side_effect = deferred.set
    async with view.cog.service.locks[1]:
        task = asyncio.create_task(button(view, "Убрать").callback(click))
        await asyncio.wait_for(deferred.wait(), 1)
        click.edit_original_response.assert_not_awaited()
        view.session.edit_queue(0, "remove")
        replacement = track("A")
        view.session.enqueue(replacement)
    await task
    assert view.session.pending[0] is replacement
    assert "Очередь изменилась" in text(view)
    view.cog.service.changed.assert_not_called()


@pytest.mark.asyncio
async def test_old_controls_cannot_act_after_page_change_or_reorder():
    view = queue("A", "B", "C", "D", "E")
    await button(view, "•••").callback(interaction())
    old_remove = button(view, "Убрать")
    old_next = button(view, "→")
    await old_next.callback(interaction())
    await old_remove.callback(interaction())
    assert "5. **E**" in text(view)
    await button(view, "←").callback(interaction())
    await button(view, "•••", 1).callback(interaction())
    old_remove = button(view, "Убрать")
    await button(view, "↑ Выше").callback(interaction())
    await old_remove.callback(interaction())
    await old_next.callback(interaction())
    assert [t.title for t in view.session.pending] == list("BACDE")
    assert "1. **B**" in text(view)
    view.cog.service.changed.assert_called_once()


@pytest.mark.asyncio
async def test_foreign_user_and_changed_room_cannot_edit():
    view = queue("A")
    await button(view, "•••").callback(interaction())
    other = interaction(8)
    await button(view, "Убрать").callback(other)
    assert other.response.send_message.await_args.kwargs["ephemeral"]
    view.cog._request.assert_awaited_once()
    view.cog._validate.return_value = (view.session, "Канал изменился")
    click = interaction()
    await button(view, "Убрать").callback(click)
    click.followup.send.assert_awaited_once_with("Канал изменился", ephemeral=True)
    view.cog.service.changed.assert_not_called()
    assert len(view.session.pending) == 1
