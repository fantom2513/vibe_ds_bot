from dataclasses import dataclass
from unittest.mock import AsyncMock, call

import pytest

from src.bot.music.sources import Playlist, SourceUnavailable, UnsupportedSource, find_sources, playlist_options, source_lookups

_YOUTUBE = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
_SOUNDCLOUD = "https://soundcloud.com/artist/recording"
_BANDCAMP = "https://artist.bandcamp.com/track/recording"


@dataclass
class Playable:
    source: str
    uri: str | None


@pytest.mark.parametrize("link", [
    "https://www.youtube.com/watch?v=ih0bcf1O3io&list=RDih0bcf1O3io&start_radio=1&t=2620s",
    "<https://music.youtube.com/watch?list=RDih0bcf1O3io&v=ih0bcf1O3io>",
    "youtu.be/ih0bcf1O3io?si=abc&list=RDih0bcf1O3io",
    "https://m.youtube.com/shorts/ih0bcf1O3io?list=RDih0bcf1O3io",
])
def test_mixed_playlist_choices_preserve_exact_video(link):
    assert playlist_options(link) == (
        "https://www.youtube.com/playlist?list=RDih0bcf1O3io",
        "https://www.youtube.com/watch?v=ih0bcf1O3io",
    )


@pytest.mark.parametrize("link", [
    _YOUTUBE, _SOUNDCLOUD, _BANDCAMP, "sample", "a song",
    f"{_YOUTUBE}&list=bad", f"{_YOUTUBE}&list=RDih0bcf1O3io&list=RDih0bcf1O3io",
    "https://youtube.com.example.org/watch?v=ih0bcf1O3io&list=RDih0bcf1O3io",
])
def test_no_playlist_prompt_for_single_tracks_or_ambiguous_lists(link):
    assert playlist_options(link) is None


@pytest.mark.parametrize("link", [
    "https://www.youtube.com/playlist?list=PL49CF3715CB9EF31D",
    "https://soundcloud.com/artist/sets/album",
    "https://artist.bandcamp.com/album/record",
])
def test_collection_without_selected_video(link):
    assert playlist_options(link) == (link, None)


@pytest.mark.parametrize(("input_url", "normalized", "playlist"), [
    ("<http://youtu.be/dQw4w9WgXcQ?si=abc>", _YOUTUBE, False),
    ("https://m.youtube.com/shorts/dQw4w9WgXcQ?t=30", _YOUTUBE, False),
    (f"{_YOUTUBE}&list=PLabcdefghijklmnopqrst", _YOUTUBE, False),
    (
        "youtube.com/playlist?list=PLabcdefghijklmnopqrst",
        "https://www.youtube.com/playlist?list=PLabcdefghijklmnopqrst",
        True,
    ),
    ("https://m.soundcloud.com/artist/recording/?utm_source=app", _SOUNDCLOUD, False),
    ("https://soundcloud.com/artist/sets/album", "https://soundcloud.com/artist/sets/album", True),
    (f"{_BANDCAMP}?from=discover", _BANDCAMP, False),
    ("https://artist.bandcamp.com/album/record", "https://artist.bandcamp.com/album/record", True),
])
def test_normalize_public_provider_links(input_url, normalized, playlist):
    (lookup,) = source_lookups(input_url, "")
    assert lookup.exact
    assert lookup.value == normalized
    assert lookup.playlist is playlist


@pytest.mark.parametrize("query", [
    "https://youtube.com.example.org/watch?v=dQw4w9WgXcQ",
    "https://example.org@www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://www.youtube.com:443/watch?v=dQw4w9WgXcQ",
    f"{_YOUTUBE}&v=abcdefghijk",
    "https://soundcloud.com/artist/tracks",
    "https://artist.bandcamp.com/track/%2e%2e",
    "https://cdn.example.org/music.mp3",
    "file:///opt/Lavalink/samples/secret",
    "scsearch:arbitrary",
])
def test_invalid_links_never_become_search(query):
    with pytest.raises(UnsupportedSource):
        source_lookups(query, "")


def test_unsupported_service_is_identified():
    with pytest.raises(UnsupportedSource) as error:
        source_lookups("https://open.spotify.com/track/recording", "")
    assert error.value.provider == "Spotify"


@pytest.mark.asyncio
async def test_text_search_prefers_highest_ranked_candidate():
    video = Playable("youtube", _YOUTUBE)
    load = AsyncMock(return_value=[video, Playable("youtube", "https://youtu.be/abcdefghijk")])
    result = await find_sources(source_lookups("artist song", ""), load, limit=1)
    assert [candidate.playable for candidate in result.candidates] == [video]
    load.assert_awaited_once_with("ytsearch:artist song")


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [[], SourceUnavailable()])
async def test_text_search_tries_soundcloud_when_youtube_has_no_results(first):
    track = Playable("soundcloud", _SOUNDCLOUD)
    load = AsyncMock(side_effect=[first, [track]])
    result = await find_sources(source_lookups("artist song", ""), load, limit=5)
    assert [candidate.playable for candidate in result.candidates] == [track]
    assert load.await_args_list == [call("ytsearch:artist song"), call("scsearch:artist song")]


@pytest.mark.asyncio
async def test_empty_search():
    load = AsyncMock(return_value=[])
    result = await find_sources(source_lookups("unknown title", ""), load, limit=5)
    assert result.candidates == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("returned", [
    [],
    [Playable("soundcloud", _SOUNDCLOUD)],
    [Playable("youtube", "https://youtu.be/abcdefghijk")],
    Playlist([Playable("youtube", _YOUTUBE)]),
])
async def test_exact_video_never_accepts_another_recording_or_playlist(returned):
    load = AsyncMock(return_value=returned)
    with pytest.raises(SourceUnavailable) as error:
        await find_sources(source_lookups(_YOUTUBE, ""), load, limit=5)
    assert error.value.provider == "YouTube"
    load.assert_awaited_once_with(_YOUTUBE)


@pytest.mark.asyncio
async def test_playlist_preserves_provider_order_and_counts_invalid_entries():
    first = Playable("soundcloud", _SOUNDCLOUD)
    last = Playable("soundcloud", "https://soundcloud.com/artist/last")
    load = AsyncMock(return_value=Playlist([first, Playable("soundcloud", None), last, first]))
    result = await find_sources(source_lookups("https://soundcloud.com/artist/sets/album", ""), load, limit=1)
    assert result.playlist
    assert result.unavailable == 1
    assert [candidate.playable for candidate in result.candidates] == [first, last, first]
    assert [candidate.lookup.value for candidate in result.candidates] == [_SOUNDCLOUD, last.uri, _SOUNDCLOUD]



def test_only_operator_configured_sample_alias_resolves_to_local_path():
    sample = "/opt/Lavalink/samples/clip.mp3"
    (lookup,) = source_lookups("sample", sample)
    assert (lookup.value, lookup.source, lookup.exact) == (sample, "local", True)
    with pytest.raises(UnsupportedSource):
        source_lookups("sample", "/etc/clip.mp3")
    assert all(not probe.exact for probe in source_lookups(sample, sample))


@pytest.mark.asyncio
async def test_lavalink_uses_one_exact_lookup_for_a_fresh_reference(monkeypatch):
    import sys
    from types import SimpleNamespace

    from src.bot.music.lavalink import LavalinkAudio

    class LavalinkPlaylist:
        pass

    fresh = SimpleNamespace(
        source="youtube", uri=_YOUTUBE, title="Recording", author="Artist", length=1000,
        is_stream=False, is_seekable=True, raw_data={"encoded": "updated", "pluginInfo": {"version": "Acoustic"}},
    )
    fetch_tracks = AsyncMock(return_value=[fresh])
    monkeypatch.setitem(sys.modules, "wavelink", SimpleNamespace(
        Pool=SimpleNamespace(fetch_tracks=fetch_tracks),
        Playlist=LavalinkPlaylist,
        LavalinkLoadException=RuntimeError,
    ))
    node = object()
    audio = LavalinkAudio("", "")
    monkeypatch.setattr(audio, "_connected_node", lambda: node)
    result = await audio.resolve("https://youtu.be/dQw4w9WgXcQ", 42, limit=1)
    (track,) = result.tracks
    assert track.source_url == _YOUTUBE
    assert track.requester_id == 42
    assert (track.artist, track.version, track.duration_ms, track.is_stream) == ("Artist", "Acoustic", 1000, False)
    assert "updated" in track.reference
    await audio.refresh(track)
    assert fetch_tracks.await_args_list == [call(_YOUTUBE, node=node)] * 2
