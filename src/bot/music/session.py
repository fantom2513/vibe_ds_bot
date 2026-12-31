from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

if TYPE_CHECKING:
    import asyncio

    import discord


@dataclass(frozen=True, slots=True)
class Track:
    reference: str
    title: str
    source: str
    requester_id: int
    duration_ms: int | None
    is_seekable: bool
    source_url: str | None = None
    artist: str | None = None
    version: str | None = None
    is_stream: bool = False
    artwork: str | None = None


@dataclass(frozen=True, slots=True)
class PlaybackAttempt:
    id: UUID
    track: Track
    retried: bool = False


class MusicSession:
    """In-memory queue. Callers serialize transitions for each guild."""

    def __init__(self, channel_id: int, *, debug: bool = False) -> None:
        self.channel_id = channel_id
        self.debug = debug
        self.debug_disconnect_failed = False
        self.debug_failure: tuple[UUID, str] | None = None
        self.room_revision = 0
        self.connection: discord.VoiceProtocol | None = None
        self.idle_task: asyncio.Task[None] | None = None
        self.recovery_task: asyncio.Task[None] | None = None
        self.recovery_deadline: float | None = None
        self.node_session_id: str | None = None
        self.position_ms = 0
        self.position_attempt: tuple[UUID, str] | None = None
        self.progress_attempt: UUID | None = None
        self.seek_revision = 0
        self.paused = False
        self.repeat_one = False
        self.volume = 100
        self.ended = False
        self.retrying: UUID | None = None
        self.failed_track: Track | None = None
        self.failure_reason = ""
        self._pending: deque[Track] = deque()
        self._current: PlaybackAttempt | None = None

    @property
    def current(self) -> PlaybackAttempt | None:
        return self._current

    @property
    def pending(self) -> tuple[Track, ...]:
        return tuple(self._pending)

    def enqueue(self, track: Track, *, next_up: bool = False) -> None:
        if next_up:
            self._pending.appendleft(track)
        else:
            self._pending.append(track)

    def enqueue_batch(self, tracks: tuple[Track, ...], *, next_up: bool, after: Track | None) -> None:
        if not next_up:
            self._pending.extend(tracks)
            return
        position = next((index + 1 for index, track in enumerate(self._pending) if track is after), 0)
        for offset, track in enumerate(tracks):
            self._pending.insert(position + offset, track)

    def start_next(self) -> PlaybackAttempt | None:
        if self._current is not None or not self._pending:
            return None
        self.position_ms = 0
        self._current = PlaybackAttempt(uuid4(), self._pending.popleft())
        return self._current

    def complete(self, attempt_id: UUID, *, advance: bool = True) -> PlaybackAttempt | None:
        if self._current is None or self._current.id != attempt_id:
            return None
        self._current = None
        self.position_ms = 0
        self.paused = False
        if advance:
            return self.start_next()
        return None

    def skip(self, attempt_id: UUID) -> PlaybackAttempt | None:
        if self._current is not None and self._current.id == attempt_id:
            self.repeat_one = False
        return self.complete(attempt_id)

    def edit_queue(self, index: int, action: str) -> Track | bool:
        if index < 0 or index >= len(self._pending):
            return False
        if action == "remove":
            track = self._pending[index]
            del self._pending[index]
            return track
        target = index + (-1 if action == "up" else 1)
        if action not in ("up", "down") or not 0 <= target < len(self._pending):
            return False
        self._pending[index], self._pending[target] = self._pending[target], self._pending[index]
        return True

    def restart_current(self) -> PlaybackAttempt | None:
        if self._current is not None:
            self._current = PlaybackAttempt(uuid4(), self._current.track, self._current.retried)
            return self._current
        return self.start_next()

    def repeat_current(self) -> PlaybackAttempt | None:
        if self._current is None:
            return None
        self.position_ms = 0
        self.paused = False
        self._current = PlaybackAttempt(uuid4(), self._current.track)
        return self._current

    def retry_current(self, track: Track) -> PlaybackAttempt:
        self.position_ms = 0
        self._current = PlaybackAttempt(uuid4(), track, retried=True)
        return self._current

    def requeue_current(self, attempt_id: UUID) -> None:
        if self._current is not None and self._current.id == attempt_id:
            self._pending.appendleft(self._current.track)
            self._current = None
            self.position_ms = 0

    def clear(self) -> None:
        self._current = None
        self._pending.clear()
        self.position_ms = 0
        self.position_attempt = None
        self.ended = True
