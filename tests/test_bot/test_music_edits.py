from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.bot.music.service import MusicService
from src.bot.music.session import MusicSession, Track


def track(name):
    return Track(name, name, "http", 1, 1000, True, source_url=f"https://example.com/{name}")


def test_edit_queue_moves_removes_and_rejects_invalid_edits():
    media = Mock()
    service = MusicService(Mock(), Mock(), media=media)
    session = MusicSession(1)
    a, b, c = map(track, ("a", "b", "c"))
    for item in (a, b, c):
        session.enqueue(item)
    assert service.edit_queue(session, 1, "up")
    assert session.pending == (b, a, c)
    assert service.edit_queue(session, 1, "down")
    assert session.pending == (b, c, a)
    for index, action in ((-1, "remove"), (3, "remove"), (0, "up"), (2, "down"), (0, "bad")):
        assert not service.edit_queue(session, index, action)
    assert service.edit_queue(session, 1, "remove")
    assert session.pending == (b, a)
    media.get.assert_called_once_with(c.source_url)
    media.discard.assert_called_once_with(media.get.return_value)
    assert service.changed.call_count == 3


@pytest.mark.asyncio
async def test_repeat_restarts_with_new_attempt_without_discarding_media():
    audio, media, changed = Mock(), Mock(), Mock()
    audio.play = AsyncMock()
    service = MusicService(audio, changed, media=media)
    session = MusicSession(1)
    first, second = track("first"), track("second")
    session.enqueue(first)
    session.enqueue(second)
    attempt = session.start_next()
    session.repeat_one = True
    session.position_ms = 500
    session.paused = True
    guild = SimpleNamespace(id=1)
    await service.track_ended(guild, session, attempt.id)
    assert session.current.track == first
    assert session.current.id != attempt.id
    assert session.position_ms == 0 and not session.paused
    assert session.pending == (second,)
    media.discard.assert_not_called()
    await service.track_ended(guild, session, attempt.id)
    assert audio.play.await_count == 1
    assert session.skip(session.current.id).track == second
    assert not session.repeat_one


@pytest.mark.asyncio
async def test_automatic_retry_honours_pause_during_refresh():
    audio = Mock()
    audio.play = AsyncMock()
    service = MusicService(audio, Mock())
    guild = SimpleNamespace(id=1)
    session = MusicSession(1)
    session.enqueue(track("first"))
    attempt = session.start_next()
    session.paused = True
    await service._restart_failed(guild, session, attempt, track("fresh"), "failed")
    audio.play.assert_awaited_once_with(guild, session.current, paused=True)
    assert session.paused


@pytest.mark.asyncio
async def test_failed_track_disables_repeat_and_advances():
    audio = Mock()
    audio.play = AsyncMock()
    service = MusicService(audio, Mock())
    session = MusicSession(1)
    session.enqueue(track("first"))
    session.enqueue(track("second"))
    attempt = session.start_next()
    session.repeat_one = True
    session.paused = True
    await service._discard_failed(SimpleNamespace(id=1), session, attempt, "failed")
    assert not session.repeat_one and not session.paused
    assert session.current.track.title == "second"
