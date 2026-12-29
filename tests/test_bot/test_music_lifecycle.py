import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.bot.music.lavalink import LavalinkAudio, _player_type
from src.bot.music.session import MusicSession, Track
from src.bot.music.sources import TrackResults
from tests.test_bot import test_music_cog
from tests.test_bot.test_music_cog import interaction, invoke

music_bot = test_music_cog.music_bot


class Clock:
    def __init__(self):
        self.time = 0
        self.waiters = []

    def now(self):
        return self.time

    async def sleep(self, delay):
        future = asyncio.get_running_loop().create_future()
        self.waiters.append((self.time + delay, future))
        await future

    async def advance(self, seconds):
        await asyncio.sleep(0)
        self.time += seconds
        for deadline, future in self.waiters[:]:
            if deadline <= self.time and not future.done():
                future.set_result(None)
        await asyncio.sleep(0)
        await asyncio.sleep(0)


def voice_state(channel):
    return SimpleNamespace(channel=channel)


async def move(cog, member, new_room):
    previous = member.voice.channel
    if previous is not None and member in previous.members:
        previous.members.remove(member)
    if new_room is not None and member not in new_room.members:
        new_room.members.append(member)
    member.voice.channel = new_room
    if member.bot and member.guild.voice_client is not None:
        member.guild.voice_client.channel = new_room
    await cog.on_voice_state_update(member, voice_state(previous), voice_state(new_room))


@pytest.fixture
def rooms(music_bot, monkeypatch):
    bot, cog, audio = music_bot
    clock = Clock()
    cog.service.now = clock.now
    cog.service.sleep = clock.sleep
    guild = SimpleNamespace(id=1)
    room_a, room_b = SimpleNamespace(id=2), SimpleNamespace(id=3, members=[])
    request = interaction(guild, room_a)
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild if guild_id == guild.id else None)
    return bot, cog, audio, clock, guild, room_a, room_b, request.user


async def enqueue(rooms, titles=("A1", "A2")):
    bot, cog, audio, clock, guild, room, destination, listener = rooms
    for title in titles:
        await invoke(bot, "play", interaction(guild, room), query=title)
    return cog.service.sessions[guild.id]


async def confirm_current_track(cog, session):
    track = SimpleNamespace(extras=SimpleNamespace(attempt_id=str(session.current.id)))
    await cog.on_wavelink_track_start(SimpleNamespace(player=session.connection, track=track))


async def test_position_update_before_new_track_start_cannot_update_new_attempt(rooms):
    bot, cog, _, _, guild, room, _, _ = rooms
    session = await enqueue(rooms)
    await confirm_current_track(cog, session)
    await invoke(bot, "skip", interaction(guild, room))
    update = SimpleNamespace(player=session.connection, connected=True, position=900)
    async with cog.service.locks[guild.id]:
        old_update = asyncio.create_task(cog.on_wavelink_player_update(update))
        await asyncio.sleep(0)
        await confirm_current_track(cog, session)
    await old_update
    assert session.position_ms == 0
    await cog.on_wavelink_player_update(update)
    assert session.position_ms == 900


async def test_transfer_preserves_track_position_and_queue_and_replaces_idle_deadline(rooms):
    bot, cog, audio, clock, guild, room_a, room_b, listener = rooms
    session = await enqueue(rooms)
    current = session.current
    await confirm_current_track(cog, session)
    await cog.on_wavelink_player_update(SimpleNamespace(player=session.connection, connected=True, position=420))
    await move(cog, listener, None)
    await clock.advance(600)

    await move(cog, guild.me, room_b)
    assert session.channel_id == room_b.id
    assert session.position_ms == 420
    assert session.current is current
    assert [track.title for track in session.pending] == ["A2"]
    audio.play.assert_awaited_once()
    request = interaction(guild, room_a)
    await invoke(bot, "join", request)
    assert "<#3>" in request.response.send_message.await_args.args[0]

    await clock.advance(300)
    assert cog.service.sessions[guild.id] is session
    await clock.advance(599)
    assert cog.service.sessions[guild.id] is session
    await clock.advance(1)
    assert guild.id not in cog.service.sessions
    assert session.current is None and not session.pending
    audio.disconnect.assert_awaited_once_with(guild, session.connection)


async def test_listener_return_cancels_idle_and_new_departure_gets_full_window(rooms):
    bot, cog, audio, clock, guild, room_a, room_b, listener = rooms
    session = await enqueue(rooms)
    await move(cog, listener, None)
    await clock.advance(899)
    await move(cog, listener, room_a)
    await clock.advance(1)
    assert cog.service.sessions[guild.id] is session
    await move(cog, listener, None)
    await clock.advance(899)
    audio.disconnect.assert_not_awaited()
    await clock.advance(1)
    audio.disconnect.assert_awaited_once()


async def test_brief_listener_return_under_guild_lock_restarts_idle_deadline(rooms):
    bot, cog, audio, clock, guild, room_a, room_b, listener = rooms
    session = await enqueue(rooms)
    await move(cog, listener, None)
    old_timer = session.idle_task
    await clock.advance(899)

    async with cog.service.locks[guild.id]:
        # Discord's shared after state already reflects the second transition.
        after = listener.voice
        enter = asyncio.create_task(cog.on_voice_state_update(listener, voice_state(None), after))
        leave = asyncio.create_task(cog.on_voice_state_update(listener, voice_state(room_a), after))
        await asyncio.sleep(0)
        assert session.idle_task is not old_timer
        await clock.advance(1)
    await asyncio.gather(enter, leave)

    assert cog.service.sessions[guild.id] is session
    await clock.advance(898)
    audio.disconnect.assert_not_awaited()
    await clock.advance(1)
    audio.disconnect.assert_awaited_once()


async def test_bot_room_round_trip_under_guild_lock_invalidates_pending_play(rooms):
    bot, cog, audio, clock, guild, room_a, room_b, listener = rooms
    session = await enqueue(rooms)
    searching = asyncio.Event()
    resolved = asyncio.Event()
    original_resolve = audio.resolve.side_effect

    async def resolve(query, requester, *, limit):
        searching.set()
        await resolved.wait()
        return original_resolve(query, requester, limit=limit)

    audio.resolve.side_effect = resolve
    request = interaction(guild, room_a)
    play = asyncio.create_task(invoke(bot, "play", request, query="late"))
    await searching.wait()
    try:
        async with cog.service.locks[guild.id]:
            after = guild.me.voice
            move_out = asyncio.create_task(cog.on_voice_state_update(guild.me, voice_state(room_a), after))
            move_back = asyncio.create_task(cog.on_voice_state_update(guild.me, voice_state(room_b), after))
            await asyncio.sleep(0)
            assert session.room_revision > 0
        await asyncio.gather(move_out, move_back)
    finally:
        resolved.set()
        await play
    assert "сменили голосовой канал" in request.followup.send.await_args.args[0]
    assert [track.title for track in session.pending] == ["A2"]


@pytest.mark.parametrize("ready_at", [119, 120])
async def test_node_recovery_at_deadline(rooms, ready_at):
    bot, cog, audio, clock, guild, room_a, room_b, listener = rooms
    session = await enqueue(rooms)
    current, pending = session.current, session.pending
    await confirm_current_track(cog, session)
    await cog.on_wavelink_player_update(SimpleNamespace(player=session.connection, connected=True, position=760))
    node = SimpleNamespace()
    live_id = None
    audio.node_session_id = lambda connection: live_id
    await cog.on_wavelink_node_disconnected(SimpleNamespace(node=node))
    assert session.recovery_deadline == 120
    await clock.advance(ready_at)
    live_id = session.node_session_id or "node-session"
    audio.recover.return_value = live_id
    await cog.on_wavelink_node_ready(SimpleNamespace(node=node, session_id=live_id, resumed=True))

    if ready_at == 119:
        assert cog.service.sessions[guild.id] is session
        assert session.current is current and session.pending == pending and session.position_ms == 760
        assert session.recovery_deadline is None
        await clock.advance(1)
        audio.disconnect.assert_not_awaited()
    else:
        assert guild.id not in cog.service.sessions
        assert session.current is None and not session.pending
        audio.disconnect.assert_awaited_once()


@pytest.mark.parametrize("explicit_stop", [True, False])
async def test_stop_or_discord_disconnect_cancels_recovery_and_ignores_old_player(rooms, explicit_stop):
    bot, cog, audio, clock, guild, room_a, room_b, listener = rooms
    old = await enqueue(rooms)
    old_attempt = old.current
    await cog.on_wavelink_websocket_closed(SimpleNamespace(player=old.connection))
    assert old.recovery_deadline == 120
    if explicit_stop:
        await invoke(bot, "stop", interaction(guild, room_a))
        audio.disconnect.assert_awaited_once_with(guild, old.connection)
    else:
        await move(cog, guild.me, None)
        audio.disconnect.assert_not_awaited()
    assert guild.id not in cog.service.sessions
    assert old.recovery_deadline is None and old.current is None and not old.pending

    replacement = await enqueue(rooms, ["new"])
    await cog.on_wavelink_websocket_closed(SimpleNamespace(player=old.connection))
    await cog.track_ended(guild, old_attempt.id)
    await clock.advance(120)
    assert cog.service.sessions[guild.id] is replacement
    assert replacement.current.track.title == "new"
    assert replacement.recovery_deadline is None


@pytest.mark.parametrize("begin_empty", [True, False])
async def test_lookup_cannot_enter_replacement_session(rooms, begin_empty):
    bot, cog, audio, clock, guild, room_a, room_b, listener = rooms
    if not begin_empty:
        await enqueue(rooms)

    searching = asyncio.Event()
    resolved = asyncio.Event()
    original_resolve = audio.resolve.side_effect

    async def resolve(query, requester, *, limit):
        if query == "late":
            searching.set()
            await resolved.wait()
        return original_resolve(query, requester, limit=limit)

    audio.resolve.side_effect = resolve
    late = interaction(guild, room_a)
    pending = asyncio.create_task(invoke(bot, "play", late, query="late"))
    await searching.wait()
    try:
        if begin_empty:
            await enqueue(rooms)
        await invoke(bot, "stop", interaction(guild, room_a))
        await enqueue(rooms, ["replacement"])
    finally:
        resolved.set()
        await pending
    assert "сессия завершилась" in late.followup.send.await_args.args[0]
    assert not cog.service.sessions[guild.id].pending


async def test_lookup_and_deferred_button_revalidate_after_transfer(rooms):
    bot, cog, audio, clock, guild, room_a, room_b, listener = rooms
    session = await enqueue(rooms)
    original = audio.resolve.side_effect

    async def resolve(query, requester, *, limit):
        await move(cog, guild.me, room_b)
        return original(query, requester, limit=limit)

    audio.resolve.side_effect = resolve
    request = interaction(guild, room_a)
    await invoke(bot, "play", request, query="stale")
    assert "<#3>" in request.followup.send.await_args.args[0]
    assert [track.title for track in session.pending] == ["A2"]

    request = interaction(guild, room_b)

    async def defer(**kwargs):
        await move(cog, guild.me, room_a)

    request.response.defer.side_effect = defer
    await cog._button(request, session, session.current, "skip")
    assert "<#2>" in request.followup.send.await_args.args[0]
    audio.stop.assert_not_awaited()


async def test_slash_commands_and_single_status_controls(rooms):
    bot, cog, audio, clock, guild, room_a, room_b, listener = rooms
    status_message = SimpleNamespace(edit=AsyncMock())
    text_channel = SimpleNamespace(send=AsyncMock(return_value=status_message))
    request = interaction(guild, room_a, text_channel=text_channel)
    await invoke(bot, "join", request)
    session = cog.service.sessions[guild.id]
    status = cog._statuses[session]
    await status.task

    audio.resolve.side_effect = lambda query, requester, *, limit: TrackResults((Track(query, query, "SoundCloud", requester, 9000, True),))
    for title in ("A1", "A2", "A3"):
        await invoke(bot, "play", request, query=title, next=(title == "A3"))
    assert [track.title for track in session.pending] == ["A3", "A2"]
    await status.task
    assert "Запускаю **A1" in status_message.edit.await_args.kwargs["content"]
    await confirm_current_track(cog, session)
    await cog._player_connection(session.connection, connected=True, position=0)
    assert "Запускаю **A1" in cog._queue_text(session)
    await cog._player_connection(session.connection, connected=True, position=250)
    await status.task
    assert "Сейчас играет **A1" in cog._queue_text(session)
    assert "Сейчас играет **A1 (SoundCloud)**" in status_message.edit.await_args.kwargs["content"]
    assert "<@42>" in status_message.edit.await_args.kwargs["content"]
    assert "Следующий трек — **A3 (SoundCloud)**" in status_message.edit.await_args.kwargs["content"]

    audio.connect.assert_awaited_once()
    await invoke(bot, "pause", request)
    await status.task
    assert "На паузе" in status_message.edit.await_args.kwargs["content"]
    assert status.view.toggle.label == "Продолжить"
    await status.view.toggle.callback(request)
    await status.task
    assert [call.args[1] for call in audio.pause.await_args_list] == [True, False]
    await invoke(bot, "pause", request)
    await invoke(bot, "resume", request)
    assert [call.args[1] for call in audio.pause.await_args_list] == [True, False, True, False]
    await invoke(bot, "volume", request, percent=0)
    await invoke(bot, "seek", request, seconds=4)
    audio.volume.assert_awaited_once_with(guild, 0)
    audio.seek.assert_awaited_once_with(guild, 4000)
    assert session.position_ms == 4000
    await invoke(bot, "seek", request, seconds=9)
    assert "в пределах трека" in request.followup.send.await_args.args[0]
    audio.seek.assert_awaited_once()

    await status.task
    old_view = status.view
    await old_view.queue.callback(request)
    request.response.defer.assert_awaited_with(ephemeral=True, thinking=True)
    assert request.followup.send.await_args.kwargs["ephemeral"] is True
    assert "A3" in request.followup.send.await_args.args[0]
    await old_view.skip.callback(request)
    await cog._button(request, old_view.session, old_view.attempt, "skip")
    assert session.current.track.title == "A3"
    audio.stop.assert_awaited_once()

    await invoke(bot, "stop", request)
    await status.task
    text_channel.send.assert_awaited_once()
    assert status_message.edit.await_args.kwargs["view"] is None
    assert old_view.is_finished()


async def test_seek_rejects_radio(rooms):
    bot, cog, audio, clock, guild, room_a, room_b, listener = rooms
    audio.resolve.side_effect = lambda query, requester, *, limit: TrackResults((Track(query, query, "radio", requester, None, False),))
    await enqueue(rooms, ["live"])
    request = interaction(guild, room_a)
    await invoke(bot, "seek", request, seconds=1)
    assert "нельзя перемотать" in request.followup.send.await_args.args[0]
    audio.seek.assert_not_awaited()


@pytest.mark.parametrize("resumed", [True, False])
async def test_lavalink_recovery_reuses_retained_playback_or_restores_fresh_player(resumed):
    room = SimpleNamespace(id=3)
    player = SimpleNamespace(channel=room, volume=42, refresh_voice=AsyncMock(return_value=True), set_volume=AsyncMock())
    guild = SimpleNamespace(id=1, voice_client=player)
    session = MusicSession(room.id)
    session.connection = player
    session.volume = 42
    session.paused = True
    session.position_ms = 4000
    session.enqueue(Track("raw data", "A1", "SoundCloud", 42, 9000, True))
    session.enqueue(Track("raw data 2", "A2", "SoundCloud", 42, 9000, True))
    current = session.start_next()
    session.position_ms = 4000

    node = SimpleNamespace(session_id="resumed" if resumed else "fresh", fetch_player_info=AsyncMock())
    node.fetch_player_info.return_value = SimpleNamespace(
        track=SimpleNamespace(extras=SimpleNamespace(attempt_id=str(current.id))),
        state=SimpleNamespace(connected=True, position=4200),
    ) if resumed else None
    audio = LavalinkAudio("http://test", "test")
    audio._connected_node = Mock(return_value=node)
    audio.node_session_id = Mock(return_value=node.session_id)
    audio._play = AsyncMock()

    async def operation(awaitable):
        return await awaitable

    audio._player_operation = operation
    result = await audio.recover(guild, room, session)
    assert [track.title for track in session.pending] == ["A2"]
    if resumed:
        assert result == node.session_id
        assert session.current is current
        assert session.position_ms == 4200
        player.refresh_voice.assert_not_awaited()
        audio._play.assert_not_awaited()
    else:
        assert result is None
        assert session.current.id != current.id and session.current.track == current.track
        player.refresh_voice.assert_awaited_once()
        player.set_volume.assert_awaited_once_with(42)
        audio._play.assert_awaited_once_with(player, session.current, position=4000, paused=True)


async def test_voice_server_event_before_room_state_still_refreshes_native_move(monkeypatch):
    room_a, room_b = SimpleNamespace(id=2), SimpleNamespace(id=3)
    node = SimpleNamespace(_update_player=AsyncMock(), _players={})
    guild = SimpleNamespace(id=1, me=SimpleNamespace(voice=voice_state(room_b)))

    class Player:
        def __init__(self):
            self.guild = guild
            self.node = node
            self._connection_event = asyncio.Event()
            self._connection_event.set()
            self._voice_state = {
                "channel_id": str(room_a.id),
                "voice": {"session_id": "discord-session", "token": "new-token", "endpoint": "test.endpoint"},
            }

        async def on_voice_state_update(self, data):
            self._voice_state["channel_id"] = data["channel_id"]

    monkeypatch.setitem(sys.modules, "wavelink", SimpleNamespace(Player=Player))
    _player_type.cache_clear()
    try:
        player = guild.voice_client = _player_type()()
        assert not await player.refresh_voice()
        await player.on_voice_state_update({"channel_id": str(room_b.id)})
        node._update_player.assert_awaited_once_with(
            guild.id,
            data={"voice": {
                "sessionId": "discord-session",
                "token": "new-token",
                "endpoint": "test.endpoint",
                "channelId": str(room_b.id),
            }},
        )
    finally:
        _player_type.cache_clear()
