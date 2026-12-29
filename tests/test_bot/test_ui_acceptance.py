import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord.ui.view import ViewStore

from src.bot.cogs.music import Music, StatusMessage
from src.bot.music.search_ui import SearchModal
from src.bot.music.session import MusicSession, Track


async def test_progress_edit_keeps_a_dispatched_button_live_until_track_change():
    cog = Music(Mock(), Mock())
    cog._button = AsyncMock()
    session = MusicSession(1)
    for title in ("A", "B"):
        session.enqueue(Track(title, title, "YouTube", 42, 60000, True))
    first = session.start_next()
    store = ViewStore(None)
    panel = SimpleNamespace(id=12)

    async def publish(*args, **kwargs):
        if "view" in kwargs:
            store.add_view(kwargs["view"], panel.id)
        return panel

    panel.edit = publish
    status = StatusMessage(SimpleNamespace(send=publish), dirty=True)
    await cog._refresh_status(session, status)
    skip = status.view.skip.custom_id
    session.position_ms = 5000
    status.dirty = True
    await cog._refresh_status(session, status)
    click = SimpleNamespace(message=panel, data={})
    store.dispatch_view(2, skip, click)
    await asyncio.sleep(0)
    cog._button.assert_awaited_once_with(click, session, first, "skip")

    session.skip(first.id)
    status.dirty = True
    await cog._refresh_status(session, status)
    store.dispatch_view(2, skip, click)
    await asyncio.sleep(0)
    cog._button.assert_awaited_once()
    status.view.stop()


async def test_dismissed_search_expires_from_discord_registry():
    modal = SearchModal(Mock(), MusicSession(1))
    assert modal.timeout == 120
    modal.timeout = 0.01
    store = ViewStore(None)
    store.add_view(modal)
    assert modal.custom_id in store._modals
    assert await asyncio.wait_for(modal.wait(), 2)
    assert modal.custom_id not in store._modals


async def test_expired_radio_retry_cannot_replay_discarded_media():
    audio = Mock(play=AsyncMock(), stop=AsyncMock())
    media = Mock()
    cog = Music(Mock(), audio, media=media)
    session = MusicSession(1)
    radio = Track("encoded", "Радио", "Интернет-радио", 42, None, False, "relay", is_stream=True)
    session.enqueue(radio)
    guild = SimpleNamespace(id=2)
    await cog.service._discard_failed(guild, session, session.start_next(), "Ошибка воспроизведения")
    media.discard.assert_called_once_with(media.get.return_value)
    cog._request = AsyncMock(return_value=SimpleNamespace(guild=guild, session=session))
    cog._validate = AsyncMock(return_value=(session, None))
    click = SimpleNamespace(user=SimpleNamespace(id=42), response=AsyncMock(), followup=AsyncMock())
    await cog._control(click, "retry", bound_session=session, failed=radio)
    audio.play.assert_not_awaited()
    assert session.current is None and not session.pending
    assert click.followup.send.await_args.kwargs["ephemeral"]


@pytest.mark.parametrize("existing", [True, False])
async def test_missing_attach_permission_keeps_player_buttons(existing):
    denied = discord.Forbidden(SimpleNamespace(status=403, reason="Missing Permissions"), "Missing Permissions")
    cog = Music(Mock(), Mock())
    session = MusicSession(1)
    session.enqueue(Track("ref", "Песня", "YouTube", 42, 60000, True))
    session.start_next()
    message = SimpleNamespace(edit=AsyncMock())
    channel = SimpleNamespace(send=AsyncMock(return_value=message))
    publish = message.edit if existing else channel.send
    publish.side_effect = [denied, message]
    status = StatusMessage(channel, message=message if existing else None, dirty=True)
    await cog._refresh_status(session, status)
    assert publish.await_count == 2
    call = publish.await_args
    assert "Песня" in (call.kwargs["content"] if existing else call.args[0])
    assert not call.kwargs["attachments" if existing else "files"]
    assert call.kwargs["view"] is status.view and not status.view.skip.disabled
    message.edit.side_effect = None
    status.dirty = True
    await cog._refresh_status(session, status)
    assert message.edit.await_args.kwargs["attachments"] == []
    status.view.stop()
