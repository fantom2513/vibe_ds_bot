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


@dataclass(frozen=True, slots=True)
class PlaybackAttempt:
    id: UUID
    track: Track


class MusicSession:
    """In-memory queue. Callers serialize transitions for each guild."""

    def __init__(self, channel_id: int) -> None:
        self.channel_id = channel_id
        self.room_revision = 0
        self.connection: discord.VoiceProtocol | None = None
        self.idle_task: asyncio.Task[None] | None = None
        self.recovery_task: asyncio.Task[None] | None = None
        self.recovery_deadline: float | None = None
        self.node_session_id: str | None = None
        self.position_ms = 0
        self.seek_revision = 0
        self.paused = False
        self.volume = 100
        self.ended = False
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
        if advance:
            return self.start_next()
        return None

    def skip(self, attempt_id: UUID) -> PlaybackAttempt | None:
        return self.complete(attempt_id)

    def restart_current(self) -> PlaybackAttempt | None:
        if self._current is not None:
            self._current = PlaybackAttempt(uuid4(), self._current.track)
            return self._current
        return self.start_next()

    def requeue_current(self, attempt_id: UUID) -> None:
        if self._current is not None and self._current.id == attempt_id:
            self._pending.appendleft(self._current.track)
            self._current = None
            self.position_ms = 0

    def clear(self) -> None:
        self._current = None
        self._pending.clear()
        self.position_ms = 0
        self.ended = True
