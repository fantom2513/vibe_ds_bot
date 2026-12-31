import asyncio
from types import SimpleNamespace

import discord
import pytest
from fastapi import HTTPException

from src.bot.music import debug as module
from tests.test_bot import test_music_cog
from tests.test_bot.test_music_cog import interaction, invoke, track_event


music_bot = test_music_cog.music_bot
TRACK = "https://soundcloud.com/test-artist/test-recording"


@pytest.fixture
async def setup(music_bot, monkeypatch):
    bot, cog, audio = music_bot
    guild = SimpleNamespace(id=1)
    room = object.__new__(discord.VoiceChannel)
    room.id = 2
    listeners = []
    monkeypatch.setattr(discord.VoiceChannel, "members", property(lambda _: listeners))
    request = interaction(guild, room)
    listeners.append(request.user)
    guild.get_channel = lambda channel_id: room if channel_id == room.id else None
    monkeypatch.setattr(bot, "guild_id", guild.id)
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild if guild_id == guild.id else None)
    debug = module.MusicDebug(bot)
    yield debug, bot, cog, audio, guild, room, request
    await debug.close()


@pytest.mark.parametrize("query", [
    "sample", "a track name", "https://example.test/a.mp3",
    "https://soundcloud.com/test-artist/sets/test-collection",
    "https://www.youtube.com/watch?v=abcdefghijk&list=PLabcdefghijk",
])
async def test_only_exact_single_track_links(setup, query):
    debug, _, _, audio, _, room, _ = setup
    with pytest.raises(HTTPException) as error:
        await debug.play(room.id, query)
    assert error.value.status_code == 422
    audio.resolve.assert_not_awaited()


async def test_unrelated_channel_and_existing_playback_are_left_alone(setup):
    debug, bot, cog, audio, guild, room, request = setup
    with pytest.raises(HTTPException) as error:
        await debug.play(room.id + 1, TRACK)
    assert error.value.status_code == 404
    await invoke(bot, "play", request, query="Normal playback")
    normal = cog.service.sessions[guild.id]
    with pytest.raises(HTTPException) as error:
        await debug.play(room.id, TRACK)
    assert error.value.status_code == 409
    assert await debug.stop() == {"stopped": False}
    assert cog.service.sessions[guild.id] is normal
    assert normal.current.track.title == "Normal playback"
    audio.resolve.assert_awaited_once()
    audio.disconnect.assert_not_awaited()


async def test_gateway_progress_is_preserved_after_auto_stop(setup, monkeypatch):
    monkeypatch.setattr(module, "PLAY_SECONDS", 0.1)
    debug, bot, cog, audio, guild, room, request = setup
    assert (await debug.play(room.id, TRACK))["stage"] == "play_requested"
    test = debug._test
    session = cog.service.sessions[guild.id]
    assert not cog._statuses
    await invoke(bot, "play", request, query="Normal playback")
    audio.resolve.assert_awaited_once()
    await cog.on_wavelink_track_start(track_event(session.connection, session.current.id))
    await cog._player_connection(session.connection, connected=True, position=500)
    assert debug.playback()["stage"] == "progress_confirmed"
    await asyncio.wait_for(test.timer, timeout=1)
    assert guild.id not in cog.service.sessions
    audio.disconnect.assert_awaited_once()
    snapshot = debug.logs()["playback"]
    assert snapshot["stage"] == "auto_stopped"
    assert snapshot["result"] == "progress_confirmed"
    assert snapshot["progress_confirmed"]
    assert snapshot["position_ms"] == 500


async def test_gateway_failure_reports_safe_reason_after_stop(setup):
    debug, _, cog, audio, guild, room, _ = setup
    await debug.play(room.id, TRACK)
    session = cog.service.sessions[guild.id]
    event = track_event(session.connection, session.current.id)
    event.reason = "loadFailed"
    await cog.on_wavelink_track_end(event)
    event.exception = {"cause": "Unknown file format from https://example.invalid/?secret=TOKEN"}
    await cog.on_wavelink_track_exception(event)
    await debug.stop()
    snapshot = debug.logs()["playback"]
    assert snapshot["result"] == "playback_failed"
    assert snapshot["failure"] == "unsupported_audio_format"
    assert "TOKEN" not in repr(debug.logs())
    audio.refresh.assert_not_awaited()


@pytest.mark.parametrize("move", [True, False])
async def test_debug_does_not_follow_moves_or_stay_in_empty_room(setup, move):
    debug, _, cog, audio, guild, room, request = setup
    await debug.play(room.id, TRACK)
    if move:
        guild.me.voice.channel = SimpleNamespace(id=3, members=[request.user])
    else:
        room.members.clear()
    member = guild.me if move else request.user
    await cog.on_voice_state_update(member, SimpleNamespace(channel=room), SimpleNamespace(channel=None))
    audio.disconnect.assert_awaited_once()
    assert not debug.playback()["active"]


async def test_failed_disconnect_is_reported(setup):
    debug, _, _, audio, _, room, _ = setup
    await debug.play(room.id, TRACK)
    audio.disconnect.side_effect = module.AudioUnavailable()
    assert await debug.stop() == {"stopped": False}
    assert debug.playback()["stage"] == "disconnect_failed"


async def test_cancelled_connection_cleans_up_created_player(monkeypatch):
    import sys
    from unittest.mock import AsyncMock
    from src.bot.music import lavalink

    monkeypatch.setitem(sys.modules, "wavelink", SimpleNamespace(WavelinkException=RuntimeError))
    audio = lavalink.LavalinkAudio("http://localhost", "unused")
    player = SimpleNamespace(disconnect=AsyncMock())
    guild = SimpleNamespace(voice_client=None)
    monkeypatch.setattr(audio, "_connected_node", lambda: object())
    monkeypatch.setattr(lavalink, "_player_type", lambda: lambda *a, **kw: player)

    async def connect(*, cls, **kwargs):
        guild.voice_client = cls(None, None)
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await audio.connect(guild, SimpleNamespace(connect=connect))
    player.disconnect.assert_awaited_once()
