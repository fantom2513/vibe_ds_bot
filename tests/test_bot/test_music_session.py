from src.bot.music.session import MusicSession, Track


def track(name: str) -> Track:
    return Track(
        reference=f"https://example.com/{name}.mp3",
        title=name,
        source="http",
        requester_id=7,
        duration_ms=1000,
        is_seekable=True,
    )


def test_skip_and_late_end_advance_once() -> None:
    session = MusicSession(channel_id=42)
    first, second, third = (track(name) for name in ("a", "b", "c"))
    for item in (first, second, third):
        session.enqueue(item)

    playing = session.start_next()
    assert playing is not None
    assert playing.track == first
    next_attempt = session.skip(playing.id)
    assert next_attempt is not None
    assert next_attempt.track == second
    assert session.complete(playing.id) is None
    assert session.pending == (third,)


def test_next_up_precedes_waiting_tracks_without_interrupting_current() -> None:
    session = MusicSession(channel_id=42)
    first, second, urgent = (track(name) for name in ("a", "b", "urgent"))
    session.enqueue(first)
    session.enqueue(second)
    playing = session.start_next()
    assert playing is not None

    session.enqueue(urgent, next_up=True)
    assert session.current == playing
    assert session.pending == (urgent, second)
    assert session.start_next() is None
    next_attempt = session.complete(playing.id)
    assert next_attempt is not None
    assert next_attempt.track == urgent


def test_duplicate_track_gets_a_new_attempt_and_last_completion_clears_current() -> None:
    session = MusicSession(channel_id=42)
    same_track = track("a")
    session.enqueue(same_track)
    session.enqueue(same_track)
    first = session.start_next()
    assert first is not None
    second = session.complete(first.id)
    assert second is not None
    assert second.track == first.track
    assert second.id != first.id
    assert session.skip(first.id) is None
    assert session.current == second
    assert session.complete(second.id) is None
    assert session.current is None
    assert session.pending == ()
