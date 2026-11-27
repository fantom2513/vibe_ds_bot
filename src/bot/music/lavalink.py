import asyncio
import json
import logging
import re
from collections.abc import Awaitable
from functools import lru_cache
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Protocol, TypeVar
from urllib.parse import urlsplit
from uuid import UUID

import aiohttp
import discord

from src.bot.music.session import MusicSession, PlaybackAttempt, Track

if TYPE_CHECKING:
    import wavelink


_Result = TypeVar("_Result")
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
    async def pause(self, guild: discord.Guild, paused: bool) -> None: ...
    async def volume(self, guild: discord.Guild, value: int) -> None: ...
    async def seek(self, guild: discord.Guild, position_ms: int) -> None: ...
    def node_session_id(self, connection: discord.VoiceProtocol | None) -> str | None: ...
    def owns_node(self, node: "wavelink.Node") -> bool: ...
    async def recover(
        self, guild: discord.Guild, room: discord.VoiceChannel, session: MusicSession
    ) -> str | None: ...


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
                uri=self._url,
                password=self._password,
                session=self._session,
                resume_timeout=120,
                inactive_player_timeout=None,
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

        player_type = _player_type()
        player = guild.voice_client
        if player is not None:
            if isinstance(player, player_type) and player.connected and player.channel.id == channel.id:
                return None
            raise AudioUnavailable
        created = None

        def create_player(client, voice):
            nonlocal created
            created = player_type(client, voice, nodes=[node])
            return created

        try:
            return await channel.connect(cls=create_player, self_deaf=True, timeout=15)
        except (
            discord.ClientException, discord.HTTPException, wavelink.WavelinkException, aiohttp.ClientError, TimeoutError
        ) as exc:
            if created is not None:
                try:
                    await self.disconnect(guild, created)
                except AudioUnavailable:
                    logger.warning("Could not clean up the failed music connection for guild %s", guild.id)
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
        await self._play(self._player(guild), attempt)

    async def _play(
        self, player: "wavelink.Player", attempt: PlaybackAttempt, *, position: int = 0, paused: bool | None = None
    ) -> None:
        import wavelink

        playable = wavelink.Playable(json.loads(attempt.track.reference))
        playable.extras = {"attempt_id": str(attempt.id)}
        await self._player_operation(player.play(playable, start=position, paused=paused, add_history=False))

    async def stop(self, guild: discord.Guild) -> None:
        await self._player_operation(self._player(guild).stop())

    async def pause(self, guild: discord.Guild, paused: bool) -> None:
        await self._player_operation(self._player(guild).pause(paused))

    async def volume(self, guild: discord.Guild, value: int) -> None:
        await self._player_operation(self._player(guild).set_volume(value))

    async def seek(self, guild: discord.Guild, position_ms: int) -> None:
        await self._player_operation(self._player(guild).seek(position_ms))

    @staticmethod
    async def _player_operation(operation: Awaitable[_Result]) -> _Result:
        import wavelink

        try:
            return await operation
        except (wavelink.WavelinkException, discord.HTTPException, aiohttp.ClientError, TimeoutError) as exc:
            raise AudioUnavailable from exc

    def owns_node(self, node: "wavelink.Node") -> bool:
        return node is self._node

    def node_session_id(self, connection: discord.VoiceProtocol | None) -> str | None:
        try:
            node = self._connected_node()
        except AudioUnavailable:
            return None
        return node.session_id if connection is not None and connection.node is node else None

    async def recover(
        self, guild: discord.Guild, room: discord.VoiceChannel, session: MusicSession
    ) -> str | None:
        node = self._connected_node()
        node_session_id = node.session_id
        player = session.connection
        if player is None or guild.voice_client is not player or getattr(player.channel, "id", None) != room.id:
            raise AudioUnavailable

        remote = await self._player_operation(node.fetch_player_info(guild.id))
        current = session.current
        remote_attempt = playable_attempt_id(remote.track) if remote is not None else None
        retained = remote is not None and (remote_attempt == current.id if current is not None else remote.track is None)
        if retained and remote.state.connected:
            if current is not None:
                session.position_ms = remote.state.position
            elif session.pending:
                attempt = session.start_next()
                try:
                    await self._play(player, attempt, paused=session.paused)
                except AudioUnavailable:
                    session.requeue_current(attempt.id)
                    raise
            return node_session_id if self.node_session_id(player) == node_session_id else None

        if remote is None or not remote.state.connected:
            if not await self._player_operation(player.refresh_voice()):
                return None

        # A resumed Lavalink session may still hold the active track. A fresh session needs
        # the saved track, position and settings, and its events need a new attempt ID.
        if player.volume != session.volume or remote is None or remote.volume != session.volume:
            await self._player_operation(player.set_volume(session.volume))
        if not retained:
            attempt = session.restart_current()
            if attempt is None:
                if remote is not None and remote.track is not None:
                    await self._player_operation(player.stop())
                return None
            track = attempt.track
            position = 0
            if track.is_seekable and track.duration_ms:
                position = min(session.position_ms, track.duration_ms - 1)
            await self._play(player, attempt, position=position, paused=session.paused)
        return None


@lru_cache(maxsize=1)
def _player_type():
    import wavelink

    class RecoverablePlayer(wavelink.Player):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self._voice_update_lock = asyncio.Lock()

        # Wavelink 3.5.2 stores the Discord voice credentials in the player. Republishing
        # them to a fresh Lavalink session keeps Discord membership and its player intact.
        async def refresh_voice(self) -> bool:
            async with self._voice_update_lock:
                guild = self.guild
                if guild is None or guild.voice_client is not self:
                    return False
                voice = guild.me.voice if guild.me is not None else None
                channel = voice.channel if voice is not None else None
                data = self._voice_state["voice"]
                channel_id = self._voice_state.get("channel_id")
                if (
                    channel is None
                    or str(channel.id) != channel_id
                    or not all(data.get(key) for key in ("session_id", "token", "endpoint"))
                ):
                    return False
                await self.node._update_player(
                    guild.id,
                    data={"voice": {
                        "sessionId": data["session_id"],
                        "token": data["token"],
                        "endpoint": data["endpoint"],
                        "channelId": channel_id,
                    }},
                )
                if guild.voice_client is not self:
                    return False
                self.node._players[guild.id] = self
                self._connected = True
                self._connection_event.set()
                return True

        async def on_voice_state_update(self, data, /) -> None:
            if self.guild is None or self.guild.voice_client is not self:
                return
            previous_channel_id = self._voice_state.get("channel_id")
            await super().on_voice_state_update(data)
            if data["channel_id"] and data["channel_id"] != previous_channel_id:
                # Discord may deliver the server update before the voice state on joins or moves.
                await self._dispatch_voice_update()

        async def seek(self, position: int = 0, /) -> None:
            # Wavelink clears its local track on any stop event, even if a new attempt is playing.
            await self.node._update_player(self.guild.id, data={"position": position})

        async def _dispatch_voice_update(self) -> None:
            try:
                await self.refresh_voice()
            except (wavelink.WavelinkException, aiohttp.ClientError, TimeoutError):
                # A transient Lavalink failure must not eject the bot from Discord.
                self.client.dispatch("music_voice_transport_lost", self)

        async def _disconnected_wait(self, code: int, by_remote: bool) -> None:
            # The service checks authoritative Discord membership and owns the recovery window.
            pass

    return RecoverablePlayer


def playable_attempt_id(track: "wavelink.Playable | None") -> UUID | None:
    value = getattr(track.extras, "attempt_id", None) if track is not None else None
    try:
        return UUID(value) if isinstance(value, str) else None
    except ValueError:
        return None


def event_attempt_id(payload: "wavelink.TrackEndEventPayload") -> UUID | None:
    # Use the event track's userData. Wavelink's original may already point to a newer play.
    return playable_attempt_id(payload.track)
