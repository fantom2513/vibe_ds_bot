import json
import logging
import re
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlsplit
from uuid import UUID

import aiohttp
import discord

from src.bot.music.session import PlaybackAttempt, Track

if TYPE_CHECKING:
    import wavelink


logger = logging.getLogger(__name__)
_SAMPLE_ROOT = PurePosixPath("/opt/Lavalink/samples")
_SOUNDCLOUD_TRACK = re.compile(r"/[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+/?")


class AudioUnavailable(Exception):
    pass


class UnsupportedSource(Exception):
    pass


class SourceUnavailable(Exception):
    pass


class AudioAdapter(Protocol):
    async def start(self, bot: discord.Client) -> None: ...
    async def close(self) -> None: ...
    async def resolve(self, query: str, requester_id: int) -> Track | None: ...
    async def connect(self, guild: discord.Guild, channel: discord.VoiceChannel) -> discord.VoiceProtocol | None: ...
    async def disconnect(self, guild: discord.Guild, connection: discord.VoiceProtocol) -> None: ...
    async def play(self, guild: discord.Guild, attempt: PlaybackAttempt) -> None: ...
    async def stop(self, guild: discord.Guild) -> None: ...


def source_query(query: str, sample_path: str) -> tuple[str, str, bool]:
    query = query.strip()
    if query.casefold() == "sample":
        path = PurePosixPath(sample_path)
        if _SAMPLE_ROOT not in path.parents or ".." in path.parts:
            raise UnsupportedSource
        return str(path), "local", True

    try:
        url = urlsplit(query)
    except ValueError as exc:
        raise UnsupportedSource from exc

    if url.netloc or "://" in query or url.scheme in {"http", "https", "file"}:
        if (
            url.scheme == "https"
            and url.netloc.lower() in {"soundcloud.com", "www.soundcloud.com"}
            and _SOUNDCLOUD_TRACK.fullmatch(url.path)
            and not url.path.startswith(("/sets/", "/redirect/"))
        ):
            return f"https://soundcloud.com{url.path.rstrip('/')}", "soundcloud", True
        raise UnsupportedSource
    return f"scsearch:{query}", "soundcloud", False


class LavalinkAudio:
    def __init__(self, url: str, password: str, sample_path: str = "") -> None:
        self._url = url
        self._password = password
        self._sample_path = sample_path
        self._session: aiohttp.ClientSession | None = None
        self._node: wavelink.Node | None = None

    async def start(self, bot: discord.Client) -> None:
        if not self._password:
            logger.warning("Music is enabled without a Lavalink password")
            return

        import wavelink

        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        try:
            self._node = wavelink.Node(
                uri=self._url, password=self._password, session=self._session, resume_timeout=120
            )
            connected = await wavelink.Pool.connect(nodes=[self._node], client=bot)
            if self._node.identifier not in connected:
                await self.close()
        except (wavelink.WavelinkException, aiohttp.ClientError, TimeoutError):
            logger.warning("Could not connect to Lavalink")
            await self.close()

    async def close(self) -> None:
        try:
            if self._node is not None:
                await self._node.close(eject=True)
        finally:
            self._node = None
            if self._session is not None:
                await self._session.close()
                self._session = None

    def _connected_node(self) -> "wavelink.Node":
        if self._node is None:
            raise AudioUnavailable

        import wavelink

        if self._node.status != wavelink.NodeStatus.CONNECTED or self._node.session_id is None:
            raise AudioUnavailable
        return self._node

    async def resolve(self, query: str, requester_id: int) -> Track | None:
        node = self._connected_node()
        lookup, source, exact = source_query(query, self._sample_path)

        import wavelink

        try:
            results = await wavelink.Pool.fetch_tracks(lookup, node=node)
        except wavelink.LavalinkLoadException as exc:
            raise SourceUnavailable from exc
        except (wavelink.WavelinkException, aiohttp.ClientError, TimeoutError) as exc:
            raise AudioUnavailable from exc

        if isinstance(results, wavelink.Playlist) or not results:
            return None
        if exact and len(results) != 1:
            return None
        result = results[0]
        if result.source != source:
            return None
        return Track(
            reference=json.dumps(result.raw_data),
            title=result.title,
            source="SoundCloud" if source == "soundcloud" else "Локальный файл",
            requester_id=requester_id,
            duration_ms=None if result.is_stream else result.length,
            is_seekable=result.is_seekable,
        )

    async def connect(self, guild: discord.Guild, channel: discord.VoiceChannel) -> discord.VoiceProtocol | None:
        node = self._connected_node()

        import wavelink

        player = guild.voice_client
        if player is not None:
            if isinstance(player, wavelink.Player) and player.connected and player.channel.id == channel.id:
                return None
            raise AudioUnavailable
        try:
            return await channel.connect(
                cls=lambda client, voice: wavelink.Player(client, voice, nodes=[node]), self_deaf=True
            )
        except (
            discord.ClientException, discord.HTTPException, wavelink.WavelinkException, aiohttp.ClientError, TimeoutError
        ) as exc:
            raise AudioUnavailable from exc

    async def disconnect(self, guild: discord.Guild, connection: discord.VoiceProtocol) -> None:
        if guild.voice_client is not connection:
            return

        import wavelink

        try:
            await connection.disconnect()
        except (discord.HTTPException, wavelink.WavelinkException, aiohttp.ClientError, TimeoutError) as exc:
            raise AudioUnavailable from exc

    def _player(self, guild: discord.Guild) -> "wavelink.Player":
        self._connected_node()

        import wavelink

        player = guild.voice_client
        if not isinstance(player, wavelink.Player) or not player.connected:
            raise AudioUnavailable
        return player

    async def play(self, guild: discord.Guild, attempt: PlaybackAttempt) -> None:
        player = self._player(guild)

        import wavelink

        playable = wavelink.Playable(json.loads(attempt.track.reference))
        playable.extras = {"attempt_id": str(attempt.id)}
        try:
            await player.play(playable, add_history=False)
        except (wavelink.WavelinkException, aiohttp.ClientError, TimeoutError) as exc:
            raise AudioUnavailable from exc

    async def stop(self, guild: discord.Guild) -> None:
        player = self._player(guild)

        import wavelink

        try:
            await player.stop()
        except (wavelink.WavelinkException, aiohttp.ClientError, TimeoutError) as exc:
            raise AudioUnavailable from exc


def event_attempt_id(payload: "wavelink.TrackEndEventPayload") -> UUID | None:
    # Use the event track's userData. Wavelink's original may already point to a newer play.
    value = getattr(payload.track.extras, "attempt_id", None)
    try:
        return UUID(value) if isinstance(value, str) else None
    except ValueError:
        return None
