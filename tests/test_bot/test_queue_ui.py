import asyncio
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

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
