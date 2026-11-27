from collections import deque
from dataclasses import dataclass
from uuid import UUID, uuid4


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
        self._current = PlaybackAttempt(uuid4(), self._pending.popleft())
        return self._current

    def complete(self, attempt_id: UUID) -> PlaybackAttempt | None:
        if self._current is None or self._current.id != attempt_id:
            return None
        self._current = None
        return self.start_next()

    def skip(self, attempt_id: UUID) -> PlaybackAttempt | None:
        return self.complete(attempt_id)

    def requeue_current(self, attempt_id: UUID) -> None:
        if self._current is not None and self._current.id == attempt_id:
            self._pending.appendleft(self._current.track)
            self._current = None
