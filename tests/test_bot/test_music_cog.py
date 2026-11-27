import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.bot.client import VoiceBot
from src.bot.cogs.music import Music
from src.bot.music.lavalink import AudioUnavailable, UnsupportedSource, source_query
from src.bot.music.session import Track


def interaction(guild, channel, *, text_channel=None, user_id=42):
    if not hasattr(guild, "me"):
        guild.me = SimpleNamespace(id=99, bot=True, guild=guild, voice=SimpleNamespace(channel=None))
        guild.voice_client = None
    user = SimpleNamespace(id=user_id, bot=False, guild=guild, voice=SimpleNamespace(channel=channel))
    if channel is not None and not hasattr(channel, "members"):
        channel.members = [user]
    return SimpleNamespace(
        channel=text_channel,
        guild=guild,
        user=user,
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )


async def invoke(bot, name, request, **kwargs):
    command = bot.tree.get_command(name)
    assert command is not None
    await command.callback(command.binding, request, **kwargs)


async def connect(guild, channel):
    guild.voice_client = SimpleNamespace(guild=guild, channel=channel)
    guild.me.voice.channel = channel
    return guild.voice_client


async def disconnect(guild, connection):
    assert guild.voice_client is connection
    guild.voice_client = None
    guild.me.voice.channel = None


@pytest.fixture
async def music_bot():
    async with VoiceBot() as bot:
        audio = SimpleNamespace(
            start=AsyncMock(),
            close=AsyncMock(),
            resolve=AsyncMock(
                side_effect=lambda query, requester: Track(query, query, "SoundCloud", requester, 1, True)
            ),
            connect=AsyncMock(side_effect=connect),
            disconnect=AsyncMock(side_effect=disconnect),
            node_session_id=lambda connection: "node-session",
            owns_node=lambda node: True,
            recover=AsyncMock(return_value=None),
            pause=AsyncMock(),
            volume=AsyncMock(),
            seek=AsyncMock(),
            play=AsyncMock(),
            stop=AsyncMock(),
        )
        cog = Music(bot, audio)
        await bot.add_cog(cog)
        yield bot, cog, audio


async def test_play_queue_skip_and_late_end_advance_once(music_bot):
    bot, cog, audio = music_bot
    guild = SimpleNamespace(id=1)
    room = SimpleNamespace(id=2)

    for title in ("First", "Second", "Third"):
        request = interaction(guild, room)
        await invoke(bot, "play", request, query=title)
        request.response.defer.assert_awaited_once()
        assert title in request.followup.send.await_args.args[0]

    audio.connect.assert_awaited_once_with(guild, room)
    assert audio.play.await_count == 1
    first = audio.play.await_args.args[1]

    request = interaction(guild, room)
    await invoke(bot, "queue", request)
    listing = request.followup.send.await_args.args[0]
    assert listing.index("First") < listing.index("Second") < listing.index("Third")

    request = interaction(guild, room)
    skip_acknowledged = asyncio.Event()
    resume_skip = asyncio.Event()

    async def defer(**kwargs):
        skip_acknowledged.set()
        await resume_skip.wait()

    request.response.defer.side_effect = defer
    skip_task = asyncio.create_task(invoke(bot, "skip", request))
    await skip_acknowledged.wait()
    payload = SimpleNamespace(
        player=SimpleNamespace(guild=guild),
        reason="finished",
        track=SimpleNamespace(extras=SimpleNamespace(attempt_id=str(first.id))),
    )
    try:
        await cog.on_wavelink_track_end(payload)
    finally:
        resume_skip.set()
        await skip_task
    await cog.on_wavelink_track_end(payload)
    audio.stop.assert_not_awaited()
    assert [call.args[1].track.title for call in audio.play.await_args_list] == ["First", "Second"]

    request = interaction(guild, room)
    await invoke(bot, "queue", request)
    listing = request.followup.send.await_args.args[0]
    assert "First" not in listing
    assert listing.index("Second") < listing.index("Third")


async def test_foreign_room_commands_keep_playback_intact(music_bot):
    bot, _, audio = music_bot
    guild = SimpleNamespace(id=1)
    await invoke(bot, "play", interaction(guild, SimpleNamespace(id=2)), query="First")

    for name in ("play", "skip", "queue"):
        request = interaction(guild, SimpleNamespace(id=3))
        kwargs = {"query": "Second"} if name == "play" else {}
        await invoke(bot, name, request, **kwargs)
        assert "<#2>" in request.response.send_message.await_args.args[0]

    assert audio.resolve.await_count == 1
    assert audio.play.await_count == 1
    audio.stop.assert_not_awaited()


async def test_audio_node_unavailable_explains_failure(music_bot):
    bot, _, audio = music_bot
    audio.resolve.side_effect = AudioUnavailable()
    request = interaction(SimpleNamespace(id=1), SimpleNamespace(id=2))

    await invoke(bot, "play", request, query="First")

    assert "Аудиосервер недоступен" in request.followup.send.await_args.args[0]
    audio.connect.assert_not_awaited()


async def test_play_rechecks_requester_room_after_search(music_bot):
    bot, _, audio = music_bot
    guild = SimpleNamespace(id=1)
    request = interaction(guild, SimpleNamespace(id=2))

    async def resolve(query, requester):
        request.user.voice.channel = SimpleNamespace(id=3)
        return Track(query, query, "SoundCloud", requester, 1, True)

    audio.resolve.side_effect = resolve

    await invoke(bot, "play", request, query="First")

    assert "сменили голосовой канал" in request.followup.send.await_args.args[0]
    audio.connect.assert_not_awaited()


async def test_skip_replaces_current_and_ignores_delayed_stopped_event(music_bot):
    bot, cog, audio = music_bot
    guild = SimpleNamespace(id=1)
    room = SimpleNamespace(id=2)
    for title in ("First", "Second", "Third"):
        await invoke(bot, "play", interaction(guild, room), query=title)

    first = audio.play.await_args.args[1]
    await invoke(bot, "skip", interaction(guild, room))
    await cog.track_ended(guild, first.id)
    audio.stop.assert_awaited_once_with(guild)
    assert [call.args[1].track.title for call in audio.play.await_args_list] == ["First", "Second"]


@pytest.mark.parametrize("query", ["https://example.com/audio.mp3", "//example.com/audio.mp3", "http://soundcloud.com/artist/track"])
def test_unsupported_links_are_never_forwarded_to_lavalink(query):
    with pytest.raises(UnsupportedSource):
        source_query(query, "")


def test_only_operator_configured_sample_alias_resolves_to_local_path():
    sample = "/opt/Lavalink/samples/clip.mp3"
    assert source_query("sample", sample) == (sample, "local", True)
    with pytest.raises(UnsupportedSource):
        source_query("sample", "/etc/clip.mp3")
    assert source_query(sample, sample) == (f"scsearch:{sample}", "soundcloud", False)


def test_soundcloud_direct_track_does_not_turn_into_search():
    assert source_query("https://www.soundcloud.com/artist/track?utm_source=link", "") == (
        "https://soundcloud.com/artist/track", "soundcloud", True
    )


@pytest.mark.parametrize("opened_connection", [True, False])
async def test_first_play_when_requester_moves_during_connect(music_bot, opened_connection):
    bot, _, audio = music_bot
    guild = SimpleNamespace(id=1)
    original = SimpleNamespace(id=2)
    destination = SimpleNamespace(id=3)
    request = interaction(guild, original)
    connection = object() if opened_connection else None

    async def connect_during_move(guild, channel):
        guild.voice_client = connection
        guild.me.voice.channel = channel
        request.user.voice.channel = destination
        return connection

    audio.connect.side_effect = connect_during_move
    await invoke(bot, "play", request, query="First")

    assert "сменили голосовой канал" in request.followup.send.await_args.args[0]
    if opened_connection:
        audio.disconnect.assert_awaited_once_with(guild, connection)
    else:
        audio.disconnect.assert_not_awaited()
    audio.play.assert_not_awaited()

    audio.connect.side_effect = connect
    await invoke(bot, "play", interaction(guild, destination), query="Second")
    audio.connect.assert_awaited_with(guild, destination)
    assert audio.play.await_args.args[1].track.title == "Second"
