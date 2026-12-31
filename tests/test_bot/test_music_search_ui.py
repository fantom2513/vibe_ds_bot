from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.bot.music.search_ui import SearchChoices, SearchModal
from src.bot.music.session import Track


def interaction(user_id=1, guild_id=2):
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id), guild=SimpleNamespace(id=guild_id),
        response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_toggle_and_selection_are_author_only_and_single_use():
    cog = SimpleNamespace(_enqueue=AsyncMock(return_value="Добавлено"))
    request = SimpleNamespace(guild=SimpleNamespace(id=2))
    track = Track("raw", "Song", "SoundCloud", 1, 9000, True)
    view = SearchChoices(cog, request, 1, (track,))
    other = interaction(user_id=3)
    await view.toggle_next.callback(other)
    assert not view.next_up
    other.response.send_message.assert_awaited_once()

    author = interaction()
    await view.toggle_next.callback(author)
    assert view.next_up
    view.select._values = ["0"]
    await view.choose(author)
    cog._enqueue.assert_awaited_once_with(request, author, track, next_up=True)
    author.followup.send.assert_not_awaited()
    assert author.edit_original_response.await_args.kwargs["content"] == "Добавлено"
    again = interaction()
    await view.choose(again)
    again.response.send_message.assert_awaited_once()
    assert cog._enqueue.await_count == 1
    await view.toggle_next.callback(again)
    assert view.next_up


@pytest.mark.asyncio
async def test_modal_passes_search_and_session_to_cog():
    cog = SimpleNamespace(run_search=AsyncMock())
    session = object()
    modal = SearchModal(cog, session)
    modal.query._value = "artist song"
    request = interaction()
    await modal.on_submit(request)
    cog.run_search.assert_awaited_once_with(request, "artist song", session)
