"""Read-only smoke test for the Lavalink node configured for bot-api."""

import argparse
import asyncio
import re
from dataclasses import dataclass

import aiohttp
from pydantic import ValidationError
from pydantic_settings import SettingsError

from src.bot.music.sources import Lookup, UnsupportedSource, source_lookups
from src.config.settings import Settings

_VERSION = re.compile(r"([0-9]{1,6})\.([0-9]{1,6})\.[0-9]{1,6}")
_YOUTUBE_VERSION = re.compile(r"(?:[0-9]{1,6}\.){2}[0-9]{1,6}|2\.0\.0-rc\.1")
_SOURCES = {"youtube", "soundcloud", "bandcamp", "local", "http"}
_TIMEOUT = aiohttp.ClientTimeout(total=15, connect=5)


@dataclass(frozen=True)
class Probe:
    option: str
    source: str
    load_type: str
    input_help: str


_PROBES = (
    Probe("youtube-search", "youtube", "search", "plain search text"),
    Probe("youtube-video", "youtube", "track", "public video URL"),
    Probe("youtube-playlist", "youtube", "playlist", "public playlist URL"),
    Probe("soundcloud-track", "soundcloud", "track", "public track URL"),
    Probe("bandcamp-track", "bandcamp", "track", "public track URL"),
    Probe("sample", "local", "track", "use the configured MUSIC_SAMPLE_PATH"),
)


class CheckFailed(Exception):
    """A failure with a message safe to print."""


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        super().error("invalid arguments (see --help)")


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = Parser(description=__doc__, allow_abbrev=False)
    for probe in _PROBES:
        if probe.source == "local":
            parser.add_argument(f"--{probe.option}", action="store_true", help=probe.input_help)
        else:
            parser.add_argument(f"--{probe.option}", help=probe.input_help)
    return parser.parse_args(argv)


async def _get_json(session: aiohttp.ClientSession, url: str, *, params: dict | None = None) -> dict:
    try:
        async with session.get(url, params=params, allow_redirects=False) as response:
            if response.status != 200:
                raise CheckFailed(f"HTTP {response.status}")
            data = await response.json()
    except TimeoutError:
        raise CheckFailed("request timed out") from None
    except aiohttp.ContentTypeError:
        raise CheckFailed("response was not JSON") from None
    except aiohttp.ClientError:
        raise CheckFailed("Lavalink connection or response failed") from None
    except (ValueError, LookupError):
        raise CheckFailed("invalid URL or JSON response") from None
    if not isinstance(data, dict):
        raise CheckFailed("unexpected JSON response")
    return data


def _release_version(value: object) -> re.Match[str] | None:
    return _VERSION.fullmatch(value) if isinstance(value, str) else None


def _validate_info(info: dict) -> str:
    issues = []
    version = info.get("version")
    node_version = _release_version(version.get("semver")) if isinstance(version, dict) else None
    if not node_version or int(node_version[1]) != 4 or int(node_version[2]) < 2:
        issues.append("expected Lavalink 4.2 or newer in major version 4")
    plugins = info.get("plugins")
    plugin_version = None
    if isinstance(plugins, list):
        plugin_version = next((
            _YOUTUBE_VERSION.fullmatch(plugin["version"]) for plugin in plugins
            if isinstance(plugin, dict) and plugin.get("name") == "youtube-plugin" and isinstance(plugin.get("version"), str)
        ), None)
    if not plugin_version:
        issues.append("youtube-plugin release version missing")
    sources = info.get("sourceManagers")
    if not isinstance(sources, list) or not all(isinstance(source, str) for source in sources):
        issues.append("invalid sourceManagers")
    elif missing := _SOURCES.difference(sources):
        issues.append(f"missing source managers ({', '.join(sorted(missing))})")
    if issues:
        raise CheckFailed(", ".join(issues))
    return f"Lavalink {node_version[0]}, youtube-plugin {plugin_version[0]}, expected source managers"


def _probe_lookup(probe: Probe, argument: str | bool, sample_path: str) -> Lookup:
    if probe.source == "local" and not sample_path:
        raise CheckFailed("MUSIC_SAMPLE_PATH is unset")
    query = "sample" if probe.source == "local" else str(argument)
    try:
        for lookup in source_lookups(query, sample_path):
            if (
                lookup.source == probe.source
                and lookup.exact == (probe.load_type != "search")
                and lookup.playlist == (probe.load_type == "playlist")
            ):
                return lookup
    except UnsupportedSource:
        pass
    raise CheckFailed(f"expected {probe.input_help}")


def _matching_track(track: object, lookup: Lookup) -> bool:
    if not isinstance(track, dict) or not isinstance(track.get("encoded"), str) or not track["encoded"]:
        return False
    info = track.get("info")
    if not isinstance(info, dict) or info.get("sourceName") != lookup.source:
        return False
    if lookup.source == "local":
        return True
    uri = info.get("uri")
    if not isinstance(uri, str):
        return False
    try:
        (identity,) = source_lookups(uri, "")
    except (UnsupportedSource, ValueError):
        return False
    if identity.source != lookup.source or not identity.exact or identity.playlist:
        return False
    return lookup.playlist or not lookup.exact or identity == lookup


def _validate_load(payload: dict, probe: Probe, lookup: Lookup) -> int:
    load_type, data = payload.get("loadType"), payload.get("data")
    if load_type == "error":
        raise CheckFailed("Lavalink reported a load error")
    if load_type == "empty":
        raise CheckFailed("provider returned no results")
    if load_type != probe.load_type:
        raise CheckFailed(f"expected a {probe.load_type} response")
    if load_type == "track":
        tracks = [data]
    elif load_type == "playlist":
        tracks = data.get("tracks") if isinstance(data, dict) else None
    else:
        tracks = data
    if not isinstance(tracks, list):
        raise CheckFailed("invalid track data")
    matched = sum(_matching_track(track, lookup) for track in tracks)
    if not matched:
        raise CheckFailed(f"no playable {probe.source} tracks matched")
    return matched


async def run(settings: Settings, arguments: argparse.Namespace) -> int:
    if not settings.LAVALINK_PASSWORD:
        print("FAILED lavalink-info — LAVALINK_PASSWORD is unset")
        return 1
    base_url = settings.LAVALINK_URL.rstrip("/")
    failure = False
    async with aiohttp.ClientSession(
        headers={"Authorization": settings.LAVALINK_PASSWORD}, timeout=_TIMEOUT, trust_env=False
    ) as session:
        try:
            info_summary = _validate_info(await _get_json(session, f"{base_url}/v4/info"))
        except CheckFailed as exc:
            failure = True
            print(f"FAILED lavalink-info — {exc}")
        else:
            print(f"PASSED lavalink-info — {info_summary}")
        for probe in _PROBES:
            value = getattr(arguments, probe.option.replace("-", "_"))
            if value is None or value is False:
                print(f"SKIPPED {probe.option} — --{probe.option} was omitted")
                continue
            try:
                lookup = _probe_lookup(probe, value, settings.MUSIC_SAMPLE_PATH)
                payload = await _get_json(session, f"{base_url}/v4/loadtracks", params={"identifier": lookup.value})
                matched = _validate_load(payload, probe, lookup)
            except CheckFailed as exc:
                failure = True
                print(f"FAILED {probe.option} — {exc}")
            else:
                print(f"PASSED {probe.option} — {matched} track(s) matched (metadata only, playback not verified)")
    return int(failure)


def main(argv: list[str] | None = None) -> int:
    arguments = _parse_args(argv)
    try:
        settings = Settings()
    except (ValidationError, SettingsError):
        print("FAILED configuration — could not load bot settings")
        return 1
    return asyncio.run(run(settings, arguments))


if __name__ == "__main__":
    raise SystemExit(main())
