import asyncio
import json
import logging
from collections.abc import Awaitable, Sequence
from functools import lru_cache
from typing import TYPE_CHECKING, Protocol, TypeVar
from uuid import UUID

import aiohttp
import discord

from src.bot.music.media import MediaRelay, PreparedMedia
from src.bot.music.session import MusicSession, PlaybackAttempt, Track
from src.bot.music.sources import (
    SOURCE_LABELS,
    Candidate,
    Lookup,
    Playable,
    Playlist,
    SourceUnavailable,
    TrackResults,
    UnsupportedSource,
    find_sources,
    source_lookups,
)

if TYPE_CHECKING:
    import wavelink


_Result = TypeVar("_Result")
logger = logging.getLogger(__name__)


class AudioUnavailable(Exception):
    pass


class AudioAdapter(Protocol):
    def is_connected(self) -> bool: ...
    async def search_provider(self, source: str, query: str, *, limit: int) -> TrackResults: ...
    async def start(self, bot: discord.Client) -> None: ...
    async def close(self) -> None: ...
    async def resolve(self, query: str, requester_id: int, *, limit: int) -> TrackResults: ...
    async def resolve_media(self, media: PreparedMedia, requester_id: int) -> Track: ...
    async def refresh(self, track: Track) -> Track: ...
    async def connect(self, guild: discord.Guild, channel: discord.VoiceChannel) -> discord.VoiceProtocol | None: ...
    async def disconnect(self, guild: discord.Guild, connection: discord.VoiceProtocol) -> None: ...
    async def play(self, guild: discord.Guild, attempt: PlaybackAttempt, *, paused: bool = False) -> None: ...
    async def stop(self, guild: discord.Guild) -> None: ...
    async def pause(self, guild: discord.Guild, paused: bool) -> None: ...
    async def volume(self, guild: discord.Guild, value: int) -> None: ...
    async def seek(self, guild: discord.Guild, position_ms: int) -> None: ...
    def node_session_id(self, connection: discord.VoiceProtocol | None) -> str | None: ...
    def owns_node(self, node: "wavelink.Node") -> bool: ...
    async def recover(
        self, guild: discord.Guild, room: discord.VoiceChannel, session: MusicSession
    ) -> str | None: ...


class LavalinkAudio:
    def __init__(self, url: str, password: str, sample_path: str = "", *, media: MediaRelay | None = None) -> None:
        self._url = url
        self._password = password
        self._sample_path = sample_path
        self._media = media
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

    def is_connected(self) -> bool:
        try:
            self._connected_node()
        except AudioUnavailable:
            return False
        return True

    async def search_provider(self, source: str, query: str, *, limit: int) -> TrackResults:
        prefix = {"youtube": "ytsearch", "soundcloud": "scsearch"}[source]
        return await self._resolve_lookups((Lookup(f"{prefix}:{query}", source),), 0, limit=limit)

    async def resolve(self, query: str, requester_id: int, *, limit: int) -> TrackResults:
        return await self._resolve_lookups(source_lookups(query, self._sample_path), requester_id, limit=limit)

    async def _resolve_lookups(self, lookups: Sequence[Lookup], requester_id: int, *, limit: int) -> TrackResults:
        results = await find_sources(lookups, self._load, limit=limit)
        tracks = tuple(self._to_track(candidate, requester_id) for candidate in results.candidates)
        return TrackResults(tracks, results.playlist, results.unavailable)

    @staticmethod
    def _to_track(candidate: Candidate, requester_id: int) -> Track:
        playable, lookup = candidate.playable, candidate.lookup
        raw = playable.raw_data
        plugin_info = raw.get("pluginInfo")
        artwork = raw.get("info", {}).get("artworkUrl")
        version = plugin_info.get("version") if isinstance(plugin_info, dict) else None
        return Track(
            reference=json.dumps(raw),
            title=playable.title,
            source=SOURCE_LABELS[lookup.source],
            requester_id=requester_id,
            duration_ms=None if playable.is_stream else playable.length,
            is_seekable=playable.is_seekable,
            source_url=lookup.value if lookup.source != "local" else None,
            artist=playable.author or None,
            artwork=artwork if isinstance(artwork, str) and artwork.startswith("https://") and "?" not in artwork else None,
            version=version if isinstance(version, str) else None,
            is_stream=playable.is_stream,
        )

    async def resolve_media(self, media: PreparedMedia, requester_id: int) -> Track:
        if self._media is None or self._media.get(media.url) is not media:
            raise SourceUnavailable(media.source)
        result = await self._load(media.url)
        if (
            self._media.get(media.url) is not media or isinstance(result, Playlist) or len(result) != 1
            or result[0].source != "http" or result[0].uri != media.url
        ):
            raise SourceUnavailable(media.source)
        playable = result[0]
        stream = media.is_stream or playable.is_stream
        return Track(
            reference=json.dumps(playable.raw_data),
            title=media.title,
            source=media.source,
            requester_id=requester_id,
            duration_ms=None if stream else playable.length,
            is_seekable=not stream and playable.is_seekable,
            source_url=media.url,
            is_stream=stream,
        )

    async def refresh(self, track: Track) -> Track:
        if track.source_url is None:
            raise SourceUnavailable(track.source)
        if self._media is not None and (media := self._media.get(track.source_url)) is not None:
            return await self.resolve_media(media, track.requester_id)
        try:
            lookups = source_lookups(track.source_url, "")
        except UnsupportedSource as exc:
            raise SourceUnavailable(track.source) from exc
        if len(lookups) != 1 or not lookups[0].exact or lookups[0].playlist:
            raise SourceUnavailable(track.source)
        result = await self._resolve_lookups(lookups, track.requester_id, limit=1)
        return result.tracks[0]

    async def _load(self, identifier: str) -> Sequence[Playable] | Playlist:
        node = self._connected_node()

        import wavelink

        try:
            result = await wavelink.Pool.fetch_tracks(identifier, node=node)
        except wavelink.LavalinkLoadException as exc:
            raise SourceUnavailable() from exc
        except (wavelink.WavelinkException, aiohttp.ClientError, TimeoutError) as exc:
            raise AudioUnavailable from exc
        if isinstance(result, wavelink.Playlist):
            return Playlist(result.tracks)
        return result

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
            discord.ClientException, discord.HTTPException, wavelink.WavelinkException, aiohttp.ClientError, TimeoutError,
            asyncio.CancelledError,
        ) as exc:
            if created is not None:
                try:
                    await self.disconnect(guild, created)
                except AudioUnavailable:
                    logger.warning("Could not clean up the failed music connection for guild %s", guild.id)
            if isinstance(exc, asyncio.CancelledError):
                raise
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

    async def play(self, guild: discord.Guild, attempt: PlaybackAttempt, *, paused: bool = False) -> None:
        await self._play(self._player(guild), attempt, paused=paused)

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
