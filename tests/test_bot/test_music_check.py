from types import SimpleNamespace

import aiohttp
import pytest

from src.bot.music import check

_VIDEO = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
_PLAYLIST = "https://www.youtube.com/playlist?list=PLabcdefghij"
_SOUNDCLOUD = "https://soundcloud.com/artist/track"
_BANDCAMP = "https://artist.bandcamp.com/track/track"
_SAMPLE = "/opt/Lavalink/samples/example.ogg"
_INFO = {
    "version": {"semver": "4.3.8"},
    "plugins": [{"version": "1.19.1", "name": "youtube-plugin"}],
    "sourceManagers": ["youtube", "soundcloud", "bandcamp", "http", "local"],
}


def _track(source, uri):
    return {"encoded": "private-encoded-track", "info": {"sourceName": source, "uri": uri, "title": "Private Title"}}


class FakeResponse:
    def __init__(self, value):
        self.status, self.value = value if isinstance(value, tuple) else (200, value)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def json(self):
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


@pytest.fixture
def fake_http(monkeypatch):
    replies = {}
    requests = []

    class Session:
        def __init__(self, *, headers, timeout, trust_env):
            assert headers == {"Authorization": "private-password"}
            assert timeout.total == 15
            assert not trust_env

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        def get(self, url, *, params, allow_redirects):
            assert not allow_redirects
            assert url in {"http://lavalink:2333/v4/info", "http://lavalink:2333/v4/loadtracks"}
            key = params["identifier"] if params else "info"
            requests.append(key)
            return FakeResponse(replies[key])

    monkeypatch.setattr(aiohttp, "ClientSession", Session)
    monkeypatch.setattr(check, "Settings", lambda: SimpleNamespace(
        LAVALINK_URL="http://lavalink:2333/", LAVALINK_PASSWORD="private-password", MUSIC_SAMPLE_PATH=_SAMPLE,
    ))
    replies["info"] = _INFO
    return replies, requests


def test_probe_success_normalizes_identifiers_and_reports_versions(fake_http, capsys):
    replies, requests = fake_http
    youtube = _track("youtube", _VIDEO)
    replies.update({
        "ytsearch:public query": {"loadType": "search", "data": [youtube]},
        _VIDEO: {"loadType": "track", "data": youtube},
        _PLAYLIST: {"loadType": "playlist", "data": {"tracks": [youtube]}},
        _SOUNDCLOUD: {"loadType": "track", "data": _track("soundcloud", _SOUNDCLOUD)},
        _BANDCAMP: {"loadType": "track", "data": _track("bandcamp", _BANDCAMP)},
        _SAMPLE: {"loadType": "track", "data": _track("local", None)},
    })
    assert check.main([
        "--youtube-search", "public query", "--youtube-video", "https://youtu.be/dQw4w9WgXcQ?secret=keep-private",
        "--youtube-playlist", _PLAYLIST, "--soundcloud-track", _SOUNDCLOUD, "--bandcamp-track", _BANDCAMP, "--sample",
    ]) == 0
    assert requests == ["info", "ytsearch:public query", _VIDEO, _PLAYLIST, _SOUNDCLOUD, _BANDCAMP, _SAMPLE]
    output = capsys.readouterr().out
    assert output.count("PASSED") == 7
    assert output.count("metadata only") == 6
    assert "Lavalink 4.3.8, youtube-plugin 1.19.1" in output
    for secret in ("private-password", "Private Title", "private-encoded-track", "keep-private", "public query", _VIDEO, _SAMPLE):
        assert secret not in output


def test_bad_info_skips_unrequested_probes(fake_http, capsys):
    replies, requests = fake_http
    replies["info"] = {"version": {"semver": "5.2.0"}, "plugins": [], "sourceManagers": ["private-source"]}
    assert check.main([]) == 1
    assert requests == ["info"]
    output = capsys.readouterr().out
    assert "expected Lavalink 4.2 or newer in major version 4" in output
    assert "youtube-plugin release version missing" in output
    assert "missing source managers (bandcamp, http, local, soundcloud, youtube)" in output
    assert "private-source" not in output
    assert output.count("SKIPPED") == 6


@pytest.mark.parametrize(("response", "reason"), [
    ((401, "private response body"), "HTTP 401"),
    ((307, "private response body"), "HTTP 307"),
    (TimeoutError("private timeout detail"), "request timed out"),
    (ValueError("private JSON details"), "invalid URL or JSON response"),
    ({"loadType": "error", "data": {"message": "private provider details"}}, "Lavalink reported a load error"),
    ({"loadType": "empty", "data": {}}, "provider returned no results"),
    ({"loadType": "track", "data": _track("http", _VIDEO)}, "no playable youtube tracks matched"),
    ({"loadType": "track", "data": _track("youtube", "https://youtu.be/abcdefghijk")}, "no playable youtube tracks matched"),
])
def test_report_load_failures_without_response_details(fake_http, capsys, response, reason):
    replies, requests = fake_http
    replies[_VIDEO] = response
    assert check.main(["--youtube-video", _VIDEO]) == 1
    assert requests == ["info", _VIDEO]
    output = capsys.readouterr().out
    assert f"FAILED youtube-video — {reason}" in output
    assert "private" not in output


def test_reject_arbitrary_urls_wrong_provider_and_wrong_load_kind(fake_http, capsys):
    _, requests = fake_http
    assert check.main([
        "--youtube-search", _VIDEO, "--youtube-video", "https://example.com/secret",
        "--youtube-playlist", _VIDEO, "--soundcloud-track", _BANDCAMP,
    ]) == 1
    assert requests == ["info"]
    output = capsys.readouterr().out
    assert output.count("FAILED") == 4
    assert "https://" not in output


def test_bad_cli_arguments_are_redacted(capsys):
    with pytest.raises(SystemExit) as exc:
        check.main(["--unknown", "https://example.com/secret"])
    assert exc.value.code == 2
    assert "secret" not in capsys.readouterr().err


@pytest.mark.parametrize("version", ["2.0.0-rc.1", "2.0.0-rc.2", "1.18.2"])
def test_only_approved_youtube_candidate_is_accepted(version):
    info = dict(_INFO, plugins=[{"name": "youtube-plugin", "version": version}])
    if version == "2.0.0-rc.2":
        with pytest.raises(check.CheckFailed):
            check._validate_info(info)
    else:
        assert version in check._validate_info(info)
