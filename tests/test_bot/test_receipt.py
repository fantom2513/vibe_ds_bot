import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.bot.music.queue_ui import QueueView
from src.bot.music.receipt import ReceiptView, playlist_duration, queued_text
from src.bot.music.service import MusicService
from src.bot.music.session import MusicSession, Track


def song(title="A", duration=90000, *, stream=False, user=7):
    return Track("id", title, "YouTube", user, duration, True, is_stream=stream)


def playing(current=None):
    session = MusicSession(10)
    session.enqueue(current or song())
    session.start_next()
    session.position_ms = 30000
    return session


def test_receipt_counts_only_remaining_time_and_earlier_tracks():
    session = playing()
    session.enqueue(song("B", 185000))
    target = song("Июль - Ночь *live* (Official Video)", 198000)
    session.enqueue(target)
    session.enqueue(song("Later", None))
    text = queued_text(session, target, 2)
    assert "✅ Добавлено в очередь" in text
    assert r"**Ночь \*live\***" in text and "Июль" in text and "Official Video" not in text
    assert "3:18" in text and "№2" in text and "≈ 4:05" in text
    assert "≈ 1:00" in queued_text(session, session.pending[0], 1)


@pytest.mark.parametrize("state", ["paused", "repeat_one", "recovery_deadline", "retrying"])
def test_no_wait_estimate_while_playback_is_uncertain(state):
    session = playing()
    setattr(session, state, True)
    target = song("B")
    session.enqueue(target)
    assert "≈" not in queued_text(session, target, 1)


@pytest.mark.parametrize("unknown", [song(duration=None), song(duration=0), song(stream=True)])
def test_missing_duration_or_stream_never_produces_a_misleading_estimate(unknown):
    target = song("B")
    session = playing(unknown)
    session.enqueue(target)
    assert "≈" not in queued_text(session, target, 1)
    session = playing()
    session.enqueue(unknown)
    session.enqueue(target)
    assert "≈" not in queued_text(session, target, 2)
    assert "≈" not in queued_text(session, unknown, 1)
    assert playlist_duration([unknown]) == "неизвестна"
    assert playlist_duration([target, unknown]) == "не менее 1:30"


def test_playlist_total_and_safe_media_label():
    assert playlist_duration([song(duration=3600000), song()]) == "1:01:30"
    assert playlist_duration([]) == "0:00"
    session = playing()
    item = replace(song("https://example.invalid/?token=private"), source="HTTPS-аудио")
    session.enqueue(item)
    text = queued_text(session, item, 1)
    assert "Аудиофайл" in text and "private" not in text


def receipt(session, item):
    request = SimpleNamespace(session=session, guild=SimpleNamespace(id=1))
    cog = SimpleNamespace(
        service=MusicService(Mock(), Mock()),
        _request=AsyncMock(return_value=request),
        _validate=AsyncMock(return_value=(session, None)),
    )
    return ReceiptView(cog, session, 7, item)


def click(user=7):
    return SimpleNamespace(
        user=SimpleNamespace(id=user), response=AsyncMock(), followup=AsyncMock(), edit_original_response=AsyncMock()
    )


def button(view, label):
    return next(b for b in view.children if b.label == label)


@pytest.mark.parametrize("playlist", [True, False])
async def test_open_replaces_private_receipt_and_retires_old_controls(playlist):
    session = playing()
    item = song("B")
    session.enqueue(item)
    view = receipt(session, None if playlist else item)
    assert view.timeout == 120
    assert [b.label for b in view.children] == (["Открыть очередь"] if playlist else ["Открыть очередь", "Убрать трек"])
    event = click()
    await button(view, "Открыть очередь").callback(event)
    event.response.defer.assert_awaited_once_with()
    edit = event.edit_original_response.await_args.kwargs
    assert edit["content"] is None and isinstance(edit["view"], QueueView)
    assert edit["view"].session is session and edit["view"].user_id == 7
    assert view.is_finished()
    event.followup.send.assert_not_awaited()
    if not playlist:
        await button(view, "Убрать трек").callback(click())
        assert session.pending == (item,)


async def test_remove_tracks_identity_after_reordering_and_ignores_racing_click():
    session = playing()
    original, duplicate = song("B"), song("B")
    session.enqueue(original)
    view = receipt(session, original)
    session.enqueue(duplicate, next_up=True)
    first, second = click(), click()
    ready = asyncio.Event()
    first.response.defer.side_effect = ready.set
    remove = button(view, "Убрать трек")
    async with view.cog.service.locks[1]:
        task = asyncio.create_task(remove.callback(first))
        await asyncio.wait_for(ready.wait(), 1)
        assert len(session.pending) == 2
        other = asyncio.create_task(remove.callback(second))
        await asyncio.sleep(0)
    await asyncio.gather(task, other)
    assert len(session.pending) == 1 and session.pending[0] is duplicate
    view.cog.service.changed.assert_called_once_with(session)
    assert view.is_finished()
    assert first.edit_original_response.await_args.kwargs["view"] is None
    second.edit_original_response.assert_not_awaited()


@pytest.mark.parametrize("case", ["playing", "replaced", "foreign", "session", "room", "other_user"])
async def test_stale_or_unauthorized_receipt_never_removes_tracks(case):
    session = playing()
    item = song("B", user=8 if case == "foreign" else 7)
    session.enqueue(item)
    view = receipt(session, item)
    if case == "playing":
        session.skip(session.current.id)
    elif case == "replaced":
        session.edit_queue(0, "remove")
        session.enqueue(replace(item))
    elif case == "session":
        view.cog._request.return_value.session = playing()
    elif case == "room":
        view.cog._validate.return_value = (session, "Канал изменился")
    event = click(8 if case == "other_user" else 7)
    before = session.pending
    await button(view, "Убрать трек").callback(event)
    assert session.pending == before
    view.cog.service.changed.assert_not_called()
    if case in ("playing", "replaced"):
        assert event.edit_original_response.await_args.kwargs["view"] is None
    elif case == "room":
        event.followup.send.assert_awaited_once_with("Канал изменился", ephemeral=True)
    else:
        assert event.response.send_message.await_args.kwargs["ephemeral"]
