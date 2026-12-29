import asyncio
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from src.bot.music.queue_ui import QueueView
from src.bot.music.session import MusicSession, Track


def track(title):
    return Track(title, title, "Вложение", 1, None, False)


@pytest.mark.asyncio
async def test_stale_snapshot_does_not_edit_queue():
    session = MusicSession(10)
    session.enqueue(track("A"))
    request = SimpleNamespace(session=session, guild=SimpleNamespace(id=1))
    service = SimpleNamespace(locks=defaultdict(asyncio.Lock), edit_queue=Mock())
    cog = SimpleNamespace(service=service, _request=AsyncMock(return_value=request), _validate=AsyncMock(return_value=(session, None)))
    view = QueueView(cog, session, 7)
    view.selected = 0
    session.enqueue(track("B"))
    interaction = SimpleNamespace(user=SimpleNamespace(id=7), edit_original_response=AsyncMock(), response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()))
    deferred = asyncio.Event()
    interaction.response.defer.side_effect = deferred.set
    async with service.locks[1]:
        click = asyncio.create_task(view._act(interaction, "remove"))
        await asyncio.wait_for(deferred.wait(), 1)
        interaction.edit_original_response.assert_not_awaited()
    await click
    service.edit_queue.assert_not_called()
    assert "Очередь изменилась" in interaction.edit_original_response.await_args.kwargs["content"]
    assert view.selected is None


@pytest.mark.asyncio
async def test_selection_and_page_navigation():
    session = MusicSession(10)
    for i in range(11):
        session.enqueue(track(str(i)))
    request = SimpleNamespace(session=session, guild=SimpleNamespace(id=1))
    service = SimpleNamespace(locks=defaultdict(asyncio.Lock), edit_queue=Mock())
    cog = SimpleNamespace(service=service, _request=AsyncMock(return_value=request), _validate=AsyncMock(return_value=(session, None)))
    view = QueueView(cog, session, 7)
    interaction = SimpleNamespace(user=SimpleNamespace(id=7), edit_original_response=AsyncMock(), response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()))
    await view._act(interaction, "next")
    assert "11. 10" in view.text()
    await view._act(interaction, "select", 10)
    assert view.selected == 10
    await view._act(interaction, "up")
    service.edit_queue.assert_called_once_with(session, 10, "up")


@pytest.mark.asyncio
async def test_old_remove_button_cannot_delete_new_selection():
    session = MusicSession(10)
    for title in ("A", "B", "C"):
        session.enqueue(track(title))
    request = SimpleNamespace(session=session, guild=SimpleNamespace(id=1))
    service = SimpleNamespace(locks=defaultdict(asyncio.Lock), edit_queue=Mock())
    cog = SimpleNamespace(service=service, _request=AsyncMock(return_value=request), _validate=AsyncMock(return_value=(session, None)))
    view = QueueView(cog, session, 7)
    response = SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock())
    click = SimpleNamespace(user=SimpleNamespace(id=7), edit_original_response=AsyncMock(), response=response)
    await view._act(click, "select", 1)
    old = next(button for button in view.children if getattr(button, "label", None) == "Убрать")
    await view._act(click, "select", 2)
    await old.callback(click)
    service.edit_queue.assert_not_called()
    assert view.selected == 2


@pytest.mark.asyncio
async def test_old_select_cannot_replace_new_selection():
    session = MusicSession(10)
    for title in ("A", "B", "C"):
        session.enqueue(track(title))
    request = SimpleNamespace(session=session, guild=SimpleNamespace(id=1))
    service = SimpleNamespace(locks=defaultdict(asyncio.Lock), edit_queue=Mock())
    cog = SimpleNamespace(service=service, _request=AsyncMock(return_value=request), _validate=AsyncMock(return_value=(session, None)))
    view = QueueView(cog, session, 7)
    response = SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock())
    click = SimpleNamespace(user=SimpleNamespace(id=7), data={"values": ["0"]}, edit_original_response=AsyncMock(), response=response)
    old = next(item for item in view.children if isinstance(item, discord.ui.Select))
    await view._act(click, "select", 2)
    await old.callback(click)
    assert view.selected == 2
    assert click.edit_original_response.await_count == 1
