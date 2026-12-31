import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from src.bot.client import VoiceBot
from src.bot.cogs.music import Music
from src.bot.music.lavalink import AudioUnavailable
from src.bot.music.session import Track
from src.bot.music.sources import SourceUnavailable, TrackResults, UnsupportedSource


def interaction(guild, channel, *, text_channel=None, user_id=42):
    if not hasattr(guild, "me"):
        guild.me = SimpleNamespace(id=99, bot=True, guild=guild, voice=SimpleNamespace(channel=None))
        guild.voice_client = None
    user = SimpleNamespace(id=user_id, bot=False, guild=guild, voice=SimpleNamespace(channel=channel))
    if channel is not None and not hasattr(channel, "members"):
        channel.members = [user]
    return SimpleNamespace(
        channel=text_channel, edit_original_response=AsyncMock(),
        guild=guild,
        user=user,
        response=SimpleNamespace(defer=AsyncMock(), edit_message=AsyncMock(), send_message=AsyncMock()),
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
                side_effect=lambda query, requester, *, limit: TrackResults((Track(query, query, "SoundCloud", requester, 1, True),))
            ),
            refresh=AsyncMock(),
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


async def test_panel_progress_controls_and_search(music_bot):
    bot, cog, audio = music_bot
    panel = SimpleNamespace(edit=AsyncMock())
    channel = SimpleNamespace(send=AsyncMock(return_value=panel))
    guild, room = SimpleNamespace(id=1), SimpleNamespace(id=2)
    request = interaction(guild, room, text_channel=channel)
    request.response.send_modal = AsyncMock()
    track = Track("id", "Night", "SoundCloud", 42, 90000, True, artist="Sky", artwork="https://example.org/a.jpg")
    audio.resolve.side_effect = lambda *a, **kw: TrackResults((track,))
    await invoke(bot, "play", request, query="Night")
    session = cog.service.sessions[1]
    status = cog._statuses[session]
    await status.task
    card, = channel.send.await_args.kwargs["files"]
    assert channel.send.await_args.args[0] is None
    assert "Night · Sky" in card.description
    assert status.cover_url == track.artwork
    assert status.view.volume.label == "Громкость 100%"
    await cog.on_wavelink_track_start(track_event(session.connection, session.current.id))
    await cog._player_connection(session.connection, connected=True, position=500)
    await status.task
    original_view = status.view
    for boundary in (5000, 10000, 15000):
        await cog._player_connection(session.connection, connected=True, position=boundary - 1)
        assert status.task is None
        await cog._player_connection(session.connection, connected=True, position=boundary)
        await status.task
        assert status.view is original_view and not original_view.is_finished()
        assert "view" not in panel.edit.await_args.kwargs
        assert f"0:{boundary // 1000:02}" in panel.edit.await_args.kwargs["attachments"][0].description
    await status.view.repeat.callback(request)
    await status.task
    assert session.repeat_one
    await status.view.volume.callback(request)
    levels = request.followup.send.await_args.kwargs["view"]
    await next(button for button in levels.children if button.label == "25%").callback(request)
    await status.task
    audio.volume.assert_awaited_once_with(guild, 25)
    await status.view.search.callback(request)
    modal = request.response.send_modal.await_args.args[0]
    assert modal.timeout == 120
    modal.query._value = "Night"
    await modal.on_submit(request)
    audio.resolve.assert_awaited_with("Night", 42, limit=5)
    request.response.defer.assert_awaited_with(ephemeral=True, thinking=True)
    assert request.followup.send.await_args.kwargs["ephemeral"]


async def test_panel_retry_cannot_duplicate_a_track(music_bot):
    bot, cog, audio = music_bot
    guild, room = SimpleNamespace(id=1), SimpleNamespace(id=2)
    channel = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(edit=AsyncMock())))
    request = interaction(guild, room, text_channel=channel)
    await invoke(bot, "play", request, query="Night")
    session = cog.service.sessions[1]
    status = cog._statuses[session]
    await status.task
    await cog.service.track_failed(guild, session.current.id, retry=False)
    await status.task
    retry = status.view.retry
    await retry.callback(request)
    await retry.callback(request)
    await status.task
    assert audio.play.await_count == 2
    assert session.current.track.title == "Night" and not session.pending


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
    listing = str(request.followup.send.await_args.kwargs["view"].to_components())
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
    listing = str(request.followup.send.await_args.kwargs["view"].to_components())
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

    assert "Музыка временно недоступна" in request.followup.send.await_args.args[0]
    audio.connect.assert_not_awaited()


async def test_play_rechecks_requester_room_after_search(music_bot):
    bot, _, audio = music_bot
    guild = SimpleNamespace(id=1)
    request = interaction(guild, SimpleNamespace(id=2))

    async def resolve(query, requester, *, limit):
        request.user.voice.channel = SimpleNamespace(id=3)
        return TrackResults((Track(query, query, "SoundCloud", requester, 1, True),))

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



@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("whole", [False, True])
async def test_play_confirms_playlist_before_loading(music_bot, mixed, whole):
    bot, cog, audio = music_bot
    guild, room = SimpleNamespace(id=1), SimpleNamespace(id=2)
    request = interaction(guild, room)
    playlist = "https://www.youtube.com/playlist?list=PL49CF3715CB9EF31D"
    video = "https://www.youtube.com/watch?v=5PyLgaqvYhA"
    query = "https://youtu.be/5PyLgaqvYhA?list=PL49CF3715CB9EF31D&t=25s" if mixed else playlist
    items = tracks(4)
    single = mixed and not whole
    audio.resolve.side_effect = [TrackResults((items[2],)) if single else TrackResults(items, playlist=True)]
    await invoke(bot, "play", request, query=query)
    audio.resolve.assert_not_awaited()
    assert request.followup.send.await_args.kwargs["ephemeral"]
    view = request.followup.send.await_args.kwargs["view"]
    assert view.select.options[0].default
    if not whole:
        request.data = {"values": ["single"]}
        await view.select.callback(request)
    request.edit_original_response = AsyncMock()
    await view.start.callback(request)
    audio.resolve.assert_awaited_once_with(video if single else playlist, 42, limit=1)
    session = cog.service.sessions[1]
    assert session.current.track is items[2 if single else 0]
    assert session.pending == (items[1:] if whole else ())


async def test_playlist_confirmation_after_leaving_voice_does_not_load(music_bot):
    bot, _, audio = music_bot
    request = interaction(SimpleNamespace(id=1), SimpleNamespace(id=2))
    await invoke(bot, "play", request, query="https://youtube.com/playlist?list=PL49CF3715CB9EF31D")
    view = request.followup.send.await_args.kwargs["view"]
    request.user.voice.channel = None
    request.edit_original_response = AsyncMock()
    await view.start.callback(request)
    audio.resolve.assert_not_awaited()
    audio.connect.assert_not_awaited()
    request.edit_original_response.assert_awaited_once()


def tracks(count):
    return tuple(Track(str(index), f"Track {index}", "YouTube", 42, 1000, True) for index in range(count))


async def test_play_queues_only_highest_ranked_result(music_bot):
    bot, cog, audio = music_bot
    audio.resolve.side_effect = None
    audio.resolve.return_value = TrackResults(tracks(3))
    guild = SimpleNamespace(id=1)
    await invoke(bot, "play", interaction(guild, SimpleNamespace(id=2)), query="song")
    audio.resolve.assert_awaited_once_with("song", 42, limit=1)
    assert cog.service.sessions[guild.id].current.track.title == "Track 0"
    assert not cog.service.sessions[guild.id].pending


async def test_search_author_can_choose_a_different_result(music_bot):
    bot, cog, audio = music_bot
    guild = SimpleNamespace(id=1)
    room = SimpleNamespace(id=2)
    audio.resolve.side_effect = None
    audio.resolve.return_value = TrackResults(tracks(7))
    requester = interaction(guild, room)
    await invoke(bot, "search", requester, query="song")
    audio.resolve.assert_awaited_once_with("song", 42, limit=5)
    view = requester.followup.send.await_args.kwargs["view"]
    assert len(view.select.options) == 5
    assert len(cog.service.sessions) == 0
    view.select._values = ["2"]

    stranger = interaction(guild, room, user_id=43)
    await view.choose(stranger)
    stranger.response.send_message.assert_awaited_once()
    assert len(cog.service.sessions) == 0

    await view.choose(requester)
    await view.choose(requester)
    requester.response.edit_message.assert_awaited_once_with(view=None)
    assert cog.service.sessions[guild.id].current.track.title == "Track 2"
    assert not cog.service.sessions[guild.id].pending


@pytest.mark.parametrize("ends_session", [False, True])
async def test_search_cannot_apply_after_room_or_session_changes(music_bot, ends_session):
    bot, _, audio = music_bot
    guild = SimpleNamespace(id=1)
    room = SimpleNamespace(id=2)
    await invoke(bot, "join", interaction(guild, room))
    requester = interaction(guild, room)
    await invoke(bot, "search", requester, query="song")
    view = requester.followup.send.await_args.kwargs["view"]
    view.select._values = ["0"]
    if ends_session:
        await invoke(bot, "stop", interaction(guild, room))
        await invoke(bot, "join", interaction(guild, room))
        message = "сессия завершилась"
    else:
        requester.user.voice.channel = SimpleNamespace(id=3)
        message = "сменили голосовой канал"
    await view.choose(requester)
    assert message in requester.edit_original_response.await_args.kwargs["content"]
    audio.play.assert_not_awaited()


async def test_unsupported_service_suggests_manual_title_search(music_bot):
    bot, _, audio = music_bot
    audio.resolve.side_effect = UnsupportedSource("Spotify")
    requester = interaction(SimpleNamespace(id=1), SimpleNamespace(id=2))
    await invoke(bot, "play", requester, query="https://open.spotify.com/track/recording")
    message = requester.followup.send.await_args.args[0]
    assert "Spotify" in message and "исполнителя и название" in message
    audio.play.assert_not_awaited()


@pytest.mark.parametrize("stop_between_batches", [False, True])
async def test_playlist_starts_first_batch_and_keeps_order(music_bot, monkeypatch, stop_between_batches):
    bot, cog, audio = music_bot
    guild = SimpleNamespace(id=1)
    room = SimpleNamespace(id=2)
    await invoke(bot, "play", interaction(guild, room), query="Before")
    await invoke(bot, "play", interaction(guild, room), query="After")
    audio.stop.reset_mock()
    current = cog.service.sessions[guild.id].current
    cog.service.sessions[guild.id].complete(current.id, advance=False)

    playlist = tracks(6)
    audio.resolve.side_effect = None
    audio.resolve.return_value = TrackResults(playlist, playlist=True, unavailable=2)
    monkeypatch.setattr("src.bot.cogs.music._PLAYLIST_BATCH_SIZE", 2)
    stop_task = None

    async def start(guild, attempt):
        nonlocal stop_task
        assert attempt.track is playlist[0]
        assert [track.title for track in cog.service.sessions[guild.id].pending] == ["Track 1", "After"]
        if stop_between_batches:
            stop_task = asyncio.create_task(invoke(bot, "stop", interaction(guild, room)))
            await asyncio.sleep(0)

    audio.play.side_effect = start
    request = interaction(guild, room)
    await invoke(bot, "play", request, query="playlist", next=True)
    message = request.followup.send.await_args.args[0]
    assert "которые вернул источник" in message
    assert "Недоступно: 2" in message
    if stop_between_batches:
        await stop_task
        assert "Добавлено треков: 2" in message
        assert guild.id not in cog.service.sessions
    else:
        assert "Добавлено треков: 6" in message and "0:06" in message
        assert [b.label for b in request.followup.send.await_args.kwargs["view"].children] == ["Открыть очередь"]
        assert cog.service.sessions[guild.id].pending[:-1] == playlist[1:]
        assert cog.service.sessions[guild.id].pending[-1].title == "After"


@pytest.mark.parametrize("fail_refresh", [False, True])
async def test_playback_failure_retries_once_then_advances(music_bot, fail_refresh):
    bot, cog, audio = music_bot
    guild = SimpleNamespace(id=1)
    room = SimpleNamespace(id=2)
    track_url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    first, second = tracks(2)
    first = replace(first, source_url=track_url)
    audio.resolve.side_effect = [TrackResults((first,)), TrackResults((second,))]
    await invoke(bot, "play", interaction(guild, room), query=track_url)
    await invoke(bot, "play", interaction(guild, room), query="second")
    session = cog.service.sessions[guild.id]
    first_attempt = session.current
    refresh_started = asyncio.Event()
    finish_refresh = asyncio.Event()

    async def refresh(track):
        refresh_started.set()
        await finish_refresh.wait()
        if fail_refresh:
            raise SourceUnavailable()
        return replace(track, reference="fresh")

    audio.refresh.side_effect = refresh
    payload = SimpleNamespace(
        player=guild.voice_client, reason="loadFailed",
        track=SimpleNamespace(extras=SimpleNamespace(attempt_id=str(first_attempt.id))),
    )
    retry = asyncio.create_task(cog.on_wavelink_track_end(payload))
    await refresh_started.wait()
    await cog.on_wavelink_track_end(payload)
    assert session.current is first_attempt
    finish_refresh.set()
    await retry
    if not fail_refresh:
        second_attempt = session.current
        assert second_attempt.id != first_attempt.id
        assert second_attempt.track.reference == "fresh"
        assert second_attempt.track.source_url == track_url
        await cog.on_wavelink_track_end(payload)
        assert session.current is second_attempt
        payload.track.extras.attempt_id = str(second_attempt.id)
        await cog.on_wavelink_track_end(payload)
    audio.refresh.assert_awaited_once_with(first)
    assert session.failed_track.title == first.title
    assert session.current.track is second


async def test_retry_cannot_restart_a_track_in_replacement_session(music_bot):
    bot, cog, audio = music_bot
    guild = SimpleNamespace(id=1)
    room = SimpleNamespace(id=2)
    first, second = tracks(2)
    first = replace(first, source_url="https://youtu.be/dQw4w9WgXcQ")
    audio.resolve.side_effect = [TrackResults((first,)), TrackResults((second,))]
    await invoke(bot, "play", interaction(guild, room), query=first.source_url)
    attempt = cog.service.sessions[guild.id].current
    refresh_started = asyncio.Event()
    finish_refresh = asyncio.Event()

    async def refresh(track):
        refresh_started.set()
        await finish_refresh.wait()
        return replace(track, reference="fresh")

    audio.refresh.side_effect = refresh
    task = asyncio.create_task(cog.service.track_failed(guild, attempt.id))
    await refresh_started.wait()
    try:
        await invoke(bot, "stop", interaction(guild, room))
        await invoke(bot, "play", interaction(guild, room), query="second")
    finally:
        finish_refresh.set()
        await task
    assert cog.service.sessions[guild.id].current.track is second
    assert [call.args[1].track for call in audio.play.await_args_list] == [first, second]



@pytest.mark.parametrize("provider_failed", [False, True])
async def test_play_defers_before_provider_lookup(music_bot, provider_failed):
    bot, _, audio = music_bot
    request = interaction(SimpleNamespace(id=1), SimpleNamespace(id=2))

    async def resolve(query, requester, *, limit):
        request.response.defer.assert_awaited_once_with(ephemeral=True)
        request.followup.send.assert_not_awaited()
        if provider_failed:
            raise SourceUnavailable("YouTube")
        return TrackResults(tracks(1))

    audio.resolve.side_effect = resolve
    await invoke(bot, "play", request, query="song")
    request.followup.send.assert_awaited_once()
    message = request.followup.send.await_args.args[0]
    assert ("YouTube не смог загрузить" if provider_failed else "Запускаю") in message


async def test_playback_source_failure_remains_on_existing_panel_until_next_start(music_bot):
    bot, cog, audio = music_bot
    guild = SimpleNamespace(id=1)
    room = SimpleNamespace(id=2)
    panel = SimpleNamespace(edit=AsyncMock())
    text_channel = SimpleNamespace(send=AsyncMock(return_value=panel))
    request = interaction(guild, room, text_channel=text_channel)

    await invoke(bot, "play", request, query="First")
    session = cog.service.sessions[guild.id]
    status = cog._statuses[session]
    await status.task
    first = track_event(guild.voice_client, session.current.id)
    first.exception = {
        "severity": "common",
        "cause": "dev.lavalink.youtube.AllClientsFailed: https://example.invalid/private-source",
    }
    first.reason = "loadFailed"

    await cog.on_wavelink_track_exception(first)
    await cog.on_wavelink_track_exception(first)
    await cog.on_wavelink_track_end(first)
    await status.task
    audio.stop.assert_awaited_once_with(guild)
    panel.edit.assert_awaited_once()
    content = panel.edit.await_args.kwargs["content"]
    assert "Сейчас ничего не играет" in content
    assert "Не удалось включить трек" in content
    assert "First" in content
    assert "private-source" not in content

    await invoke(bot, "play", request, query="Second")
    await status.task
    assert "Не удалось включить трек" in panel.edit.await_args.kwargs["content"]
    await cog.on_wavelink_track_start(track_event(guild.voice_client, session.current.id))
    await cog._player_connection(guild.voice_client, connected=True, position=120)
    await status.task
    assert panel.edit.await_args.kwargs["content"] is None
    text_channel.send.assert_awaited_once()


@pytest.mark.parametrize("label", ["HTTPS-аудио", "Вложение"])
async def test_media_label_omits_duplicate_source_and_signed_url(music_bot, label):
    bot, cog, audio = music_bot
    guild, room = SimpleNamespace(id=1), SimpleNamespace(id=2)
    panel = SimpleNamespace(edit=AsyncMock())
    channel = SimpleNamespace(send=AsyncMock(return_value=panel))
    request = interaction(guild, room, text_channel=channel)
    url = "https://example.invalid/audio?signature=fixture-token"
    cog._media = SimpleNamespace(prepare=AsyncMock(), close=AsyncMock())
    audio.resolve_media = AsyncMock(return_value=Track(url, label, label, request.user.id, None, False, url))
    audio.refresh.side_effect = SourceUnavailable(label)
    media = {"query": url} if label == "HTTPS-аудио" else {"attachment": SimpleNamespace(url=url, filename=label)}

    await invoke(bot, "play", request, **media)
    response = request.followup.send.await_args.args[0]
    session = cog.service.sessions[guild.id]
    status = cog._statuses[session]
    await status.task
    playback = channel.send.await_args.kwargs["files"][0].description
    await invoke(bot, "queue", request)
    queue = str(request.followup.send.await_args.kwargs["view"].to_components())
    await cog.on_wavelink_track_stuck(track_event(guild.voice_client, session.current.id))
    await status.task
    failure = panel.edit.await_args.kwargs["content"]

    assert session.current is None
    for content in (response, playback, queue, failure):
        expected = "Аудиофайл" if label == "HTTPS-аудио" else label
        assert expected in content
        assert "HTTPS" not in content
        assert "fixture-token" not in content


def track_event(player, attempt_id):
    return SimpleNamespace(player=player, track=SimpleNamespace(extras=SimpleNamespace(attempt_id=str(attempt_id))))


@pytest.mark.parametrize("retried", [False, True])
async def test_youtube_finished_before_exception_does_not_consume_failure(music_bot, retried):
    bot, cog, audio = music_bot
    guild, room = SimpleNamespace(id=1), SimpleNamespace(id=2)
    first, second = tracks(2)
    first = replace(first, source_url="https://youtu.be/5PyLgaqvYhA", duration_ms=7200000)
    audio.resolve.side_effect = [TrackResults((first,)), TrackResults((second,))]
    audio.refresh.return_value = first
    await invoke(bot, "play", interaction(guild, room), query=first.source_url)
    await invoke(bot, "play", interaction(guild, room), query="second")
    session = cog.service.sessions[guild.id]
    if retried:
        await cog.service.track_failed(guild, session.current.id)
    event = track_event(guild.voice_client, session.current.id)
    event.reason = "finished"
    event.exception = {"cause": "AllClientsFailedException", "severity": "suspicious"}
    await cog.on_wavelink_track_start(event)
    end = asyncio.create_task(cog.on_wavelink_track_end(event))
    await asyncio.sleep(0)
    await cog.on_wavelink_track_exception(event)
    await end
    audio.refresh.assert_awaited_once_with(first)
    if retried:
        assert session.failed_track is first
        assert session.current.track is second
    else:
        assert session.current.track is first and session.current.retried
        assert session.pending == (second,)


async def test_youtube_short_track_can_finish_before_first_update(music_bot):
    bot, cog, audio = music_bot
    guild, room = SimpleNamespace(id=1), SimpleNamespace(id=2)
    audio.resolve.side_effect = [TrackResults(tracks(1))]
    await invoke(bot, "play", interaction(guild, room), query="short")
    session = cog.service.sessions[guild.id]
    event = track_event(guild.voice_client, session.current.id)
    event.reason = "finished"
    await cog.on_wavelink_track_end(event)
    assert session.current is None and session.failed_track is None
    audio.refresh.assert_not_awaited()


async def test_search_option_has_artist_version_duration_or_stream_and_provider(music_bot):
    bot, _, audio = music_bot
    request = interaction(SimpleNamespace(id=1), SimpleNamespace(id=2))
    recorded, live, long = tracks(3)
    audio.resolve.side_effect = None
    audio.resolve.return_value = TrackResults((
        replace(recorded, artist="Artist", version="Acoustic", duration_ms=125000),
        replace(live, artist="Channel", duration_ms=None, is_stream=True),
        replace(long, title="t" * 200, artist="Artist " * 40, version="Remix " * 40, duration_ms=3723000),
    ))
    await invoke(bot, "search", request, query="song")
    view = request.followup.send.await_args.kwargs["view"]
    first, second, third = view.select.options
    assert first.description == "Artist · Acoustic · 2:05 · YouTube"
    assert second.description == "Channel · Прямой эфир · YouTube"
    assert third.description.endswith(" · 1:02:03 · YouTube")
    assert "Artist" in third.description and "Remix" in third.description
    assert len(third.label) == 100
    assert len(third.description) <= 100



@pytest.mark.parametrize("fails_during_refresh", [False, True])
async def test_retry_transport_failure_keeps_current_and_starts_recovery(music_bot, fails_during_refresh):
    bot, cog, audio = music_bot
    guild = SimpleNamespace(id=1)
    room = SimpleNamespace(id=2)
    first, second = tracks(2)
    first = replace(first, source_url="https://youtu.be/dQw4w9WgXcQ")
    fresh = replace(first, reference="fresh")
    audio.resolve.side_effect = [TrackResults((first,)), TrackResults((second,))]
    await invoke(bot, "play", interaction(guild, room), query=first.source_url)
    await invoke(bot, "play", interaction(guild, room), query="second")
    session = cog.service.sessions[guild.id]
    session.position_ms = 500
    original = session.current

    if fails_during_refresh:
        audio.refresh.side_effect = AudioUnavailable()
    else:
        audio.refresh.return_value = fresh
        audio.play.side_effect = AudioUnavailable()

    await cog.service.track_failed(guild, original.id)
    assert session.current.id != original.id
    assert session.current.track is (first if fails_during_refresh else fresh)
    await cog.track_ended(guild, original.id)
    assert session.current.track is (first if fails_during_refresh else fresh)
    assert session.position_ms == 500
    assert session.pending == (second,)
    assert session.failed_track is None
    assert session.recovery_deadline is not None
    await invoke(bot, "stop", interaction(guild, room))



@pytest.mark.parametrize("stop_fails", [False, True])
async def test_terminal_stuck_track_stops_transport_when_queue_is_empty(music_bot, stop_fails):
    bot, cog, audio = music_bot
    guild = SimpleNamespace(id=1)
    room = SimpleNamespace(id=2)
    track = tracks(1)[0]
    audio.resolve.side_effect = None
    audio.resolve.return_value = TrackResults((track,))
    await invoke(bot, "play", interaction(guild, room), query="song")
    session = cog.service.sessions[guild.id]
    if stop_fails:
        audio.stop.side_effect = AudioUnavailable()
    payload = SimpleNamespace(
        player=guild.voice_client,
        track=SimpleNamespace(extras=SimpleNamespace(attempt_id=str(session.current.id))),
    )
    await cog.on_wavelink_track_stuck(payload)
    await cog.on_wavelink_track_stuck(payload)
    audio.stop.assert_awaited_once_with(guild)
    assert session.current is None
    assert session.failed_track is track
    assert session.failure_reason == "Воспроизведение зависло"
    assert (session.recovery_deadline is not None) is stop_fails
    await invoke(bot, "stop", interaction(guild, room))

@pytest.mark.parametrize("failed", [True, False, "end_first"])
async def test_owner_debug_private_and_bound_to_attempt(music_bot, failed):
    bot, cog, audio = music_bot
    guild, room = SimpleNamespace(id=1), SimpleNamespace(id=2)
    bot.is_owner = AsyncMock(return_value=True)
    cog.service.now = lambda: 10
    request = interaction(guild, room)
    panel = SimpleNamespace(edit=AsyncMock())
    request.followup.send.return_value = panel
    sent = asyncio.Event()
    async def send(*args, **kwargs):
        sent.set()
        return panel

    request.followup.send.side_effect = send
    task = asyncio.create_task(invoke(bot, "play", request, query="First", debug=True))
    try:
        await asyncio.wait_for(sent.wait(), timeout=1)
        assert request.followup.send.await_args.kwargs["ephemeral"]
        session = cog.service.sessions[1]
        event = track_event(session.connection, session.current.id)
        await cog.on_wavelink_track_start(event)
        if failed:
            if failed == "end_first":
                event.reason = "loadFailed"
                await cog.on_wavelink_track_end(event)
                await asyncio.sleep(0)
            event.exception = {"cause": "AllClientsFailed https://private.invalid/?key=TOKEN", "severity": "common"}
            await cog.on_wavelink_track_exception(event)
        else:
            await cog._player_connection(session.connection, connected=True, position=320)
    finally:
        await asyncio.wait_for(task, timeout=1)
    report = panel.edit.await_args.kwargs["content"]
    assert "TrackStart" in report and ("AllClientsFailed" if failed else "320 мс") in report
    assert "TOKEN" not in report and "private.invalid" not in report
    for user, now, debug in [(43, 20, False), (42, 30, True), (42, 911, False)]:
        cog.service.now = lambda: now
        other = interaction(guild, room, user_id=user)
        audio.resolve.side_effect = SourceUnavailable("YouTube")
        await invoke(bot, "play", other, query="test")
        assert ("Диагностика" in other.followup.send.await_args.args[0]) is debug


async def test_debug_denied_before_lookup(music_bot):
    bot, _, audio = music_bot
    bot.is_owner = AsyncMock(return_value=False)
    request = interaction(SimpleNamespace(id=1), SimpleNamespace(id=2))
    await invoke(bot, "play", request, query="test", debug=True)
    audio.resolve.assert_not_awaited()
    assert request.followup.send.await_args.kwargs["ephemeral"]
    assert "владельцу" in request.followup.send.await_args.args[0]


async def test_debug_toggle_without_track_does_not_join(music_bot):
    bot, cog, audio = music_bot
    bot.is_owner = AsyncMock(return_value=True)
    guild, room = SimpleNamespace(id=1), SimpleNamespace(id=2)
    for enabled in (True, False):
        request = interaction(guild, room)
        await invoke(bot, "play", request, debug=enabled)
        assert request.followup.send.await_args.kwargs["ephemeral"]
        assert bool(cog._debug_until) is enabled
    audio.connect.assert_not_awaited()
    audio.resolve.assert_not_awaited()


@pytest.mark.parametrize("source", ["Интернет-радио", "YouTube"])
async def test_failed_source_controls(music_bot, source):
    bot, cog, audio = music_bot
    guild, room = SimpleNamespace(id=1), SimpleNamespace(id=2)
    panel = SimpleNamespace(edit=AsyncMock())
    request = interaction(guild, room, text_channel=SimpleNamespace(send=AsyncMock(return_value=panel)))
    audio.resolve.side_effect = lambda *a, **k: TrackResults((Track("id", "Night", source, 42, None, False),))
    await invoke(bot, "play", request, query="Night")
    session = cog.service.sessions[1]
    status = cog._statuses[session]
    await status.task
    await cog.service.track_failed(guild, session.current.id, retry=False)
    await status.task
    content = panel.edit.await_args.kwargs["content"]
    if source == "Интернет-радио":
        assert status.view.retry not in status.view.children
        assert "/play" in content
    else:
        assert "другую запись" in content
        retry = status.view.retry
        audio.play.side_effect = AudioUnavailable
        await retry.callback(request)
        await retry.callback(request)
        assert audio.play.await_count == 2
        assert len(session.pending) + int(session.current is not None) == 1
        assert session.recovery_deadline is not None


async def test_repeat_transport_failure_starts_recovery(music_bot):
    bot, cog, audio = music_bot
    guild, room = SimpleNamespace(id=1), SimpleNamespace(id=2)
    await invoke(bot, "play", interaction(guild, room), query="Night")
    session = cog.service.sessions[1]
    session.repeat_one = True
    audio.play.side_effect = AudioUnavailable
    await cog.track_ended(guild, session.current.id)
    assert not session.repeat_one
    assert session.recovery_deadline is not None
    assert len(session.pending) + int(session.current is not None) == 1


async def test_queued_track_receipt_is_private_and_bound_to_one_copy(music_bot):
    bot, cog, audio = music_bot
    guild, room = SimpleNamespace(id=1), SimpleNamespace(id=2)
    request = interaction(guild, room)
    first, duplicate = tracks(2)
    first = replace(first, duration_ms=180000)
    duplicate = replace(duplicate, duration_ms=30000)
    audio.resolve.side_effect = [TrackResults((t,)) for t in (first, duplicate, duplicate)]
    await invoke(bot, "play", request, query="one")
    session = cog.service.sessions[1]
    session.position_ms = 30000
    await invoke(bot, "play", request, query="two")
    await invoke(bot, "play", request, query="two")
    reply = request.followup.send.await_args
    assert reply.kwargs["ephemeral"]
    # 2:30 left on the current track, then 0:30 before the second copy.
    assert "№2" in reply.args[0] and "3:00" in reply.args[0] and "0:30" in reply.args[0]
    assert session.pending[0] is not session.pending[1]
    original = session.pending[0]
    remove = next(b for b in reply.kwargs["view"].children if b.label == "Убрать трек")
    request.edit_original_response = AsyncMock()
    await remove.callback(request)
    assert len(session.pending) == 1 and session.pending[0] is original
    assert session.current.track is first


async def test_player_moves_only_own_panel_and_keeps_music(music_bot):
    bot, cog, audio = music_bot
    guild, room = SimpleNamespace(id=1), SimpleNamespace(id=2)
    old = SimpleNamespace(id=7, edit=AsyncMock(), delete=AsyncMock())
    new = SimpleNamespace(id=9, edit=AsyncMock(), delete=AsyncMock())
    channel = SimpleNamespace(id=6, last_message_id=8, send=AsyncMock(side_effect=[old, new]))
    request = interaction(guild, room, text_channel=channel)
    await invoke(bot, "play", request, query="First")
    session = cog.service.sessions[1]
    status = cog._statuses[session]
    await status.task
    initial, old_view = session.current, status.view
    await invoke(bot, "player", request)
    assert status.message is new and old_view.is_finished()
    assert not status.view.is_finished()
    old.delete.assert_awaited_once()
    channel.last_message_id = new.id
    await invoke(bot, "player", request)
    assert channel.send.await_count == 2
    assert request.followup.send.await_args.kwargs["ephemeral"]
    assert session.current is initial
    audio.play.assert_awaited_once()
    audio.stop.assert_not_awaited()


async def test_failed_player_repost_preserves_existing_controls(music_bot):
    bot, cog, _ = music_bot
    guild, room = SimpleNamespace(id=1), SimpleNamespace(id=2)
    old = SimpleNamespace(id=7, edit=AsyncMock(), delete=AsyncMock())
    channel = SimpleNamespace(id=6, last_message_id=8, send=AsyncMock(return_value=old))
    request = interaction(guild, room, text_channel=channel)
    await invoke(bot, "play", request, query="First")
    status = cog._statuses[cog.service.sessions[1]]
    await status.task
    original = status.view
    channel.send.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Forbidden")
    await invoke(bot, "player", request)
    assert status.message is old and status.view is original and not original.is_finished()
    old.delete.assert_not_awaited()
    assert "Не удалось" in request.followup.send.await_args.args[0]
    assert not status.text_only
    cog._status_changed(cog.service.sessions[1])
    await status.task
    assert old.edit.await_args.kwargs["attachments"][0].filename == "player.png"


async def test_two_player_calls_send_once_and_retire_undeletable_panel(music_bot):
    bot, cog, _ = music_bot
    guild, room = SimpleNamespace(id=1), SimpleNamespace(id=2)
    denied = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Forbidden")
    old = SimpleNamespace(id=7, edit=AsyncMock(), delete=AsyncMock(side_effect=denied))
    new = SimpleNamespace(id=9, edit=AsyncMock(), delete=AsyncMock())
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        assert kwargs["silent"]
        started.set()
        await release.wait()
        return new

    channel = SimpleNamespace(id=6, last_message_id=8, send=AsyncMock(return_value=old))
    request = interaction(guild, room, text_channel=channel)
    await invoke(bot, "play", request, query="First")
    status = cog._statuses[cog.service.sessions[1]]
    await status.task
    original = status.view
    channel.send.side_effect = delayed
    first = asyncio.create_task(invoke(bot, "player", request))
    try:
        await asyncio.wait_for(started.wait(), 2)
        second = interaction(guild, room, text_channel=channel)
        await asyncio.wait_for(invoke(bot, "player", second), 2)
        assert "обновляется" in second.followup.send.await_args.args[0]
    finally:
        release.set()
        await first
    assert status.message is new and original.is_finished()
    assert channel.send.await_count == 2
    assert old.edit.await_args.kwargs["view"] is None
