# Vibe Music Playback Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans. Work through the checkboxes in order and publish verified checkpoints on `feat/music-playback`.

**Goal:** Add Discord playback, shared queue controls and source search to Vibe.

**Architecture:** The music service owns a single in-memory session per guild. A Discord cog adapts interactions and voice-state events, and Wavelink adapts playback commands and events from Lavalink.

**Tech Stack:** Python, discord.py, Wavelink, Lavalink 4.2+, Docker Compose, pytest.

**Spec:** `docs/superpowers/specs/2026-11-27-music-playback-design.md`

## Global Constraints

- New subscriptions and paid APIs cost 0 ₽. YouTube on the new VPS is required for release. A stable alternate source suffices for the first working slice.
- One active session per guild, disconnected after 900 seconds without listeners, up to 120 seconds for reconnection, queue and position preserved on room moves and cleared on final disconnect.
- Anyone in the current voice room can control the queue or stop the session. No DJ role or persistent queue.
- Keep the current bot and dashboard functional with music disabled or Lavalink offline. Preserve the existing production deployment until a release is requested.

## Review Focus

- Concurrent skip and completion for the same attempt advance exactly once.
- A delayed lookup, timer or voice event from a stopped session cannot mutate the replacement session.
- A transfer preserves the queue, rechecks room membership for commands and replaces the idle deadline.
- Search and queue display never substitute a different recording behind an exact link.
- Direct URL redirects and manifest subrequests must obey the same public-network restrictions as the initial request.

## 1. First end-to-end playback path

**Files:** `src/bot/music/session.py`, `src/bot/cogs/music.py`, `src/bot/music/lavalink.py`, `src/bot/client.py`, `src/config/settings.py`, `requirements.in`, `requirements.lock`, `docker-compose.yml`, `.env.example`, `deploy/lavalink/application.yml`, `tests/test_bot/test_music_session.py`, `tests/test_bot/test_music_cog.py`.

**Interfaces:** `Track(reference: str, title: str, source: str, requester_id: int, duration_ms: int | None, is_seekable: bool)`; `MusicSession(channel_id: int)` with `enqueue(track: Track, *, next_up: bool = False) -> None`, `start_next() -> PlaybackAttempt | None`, `complete(attempt_id: UUID) -> PlaybackAttempt | None`, `skip(attempt_id: UUID) -> PlaybackAttempt | None` and `pending: tuple[Track, ...]`. `PlaybackAttempt(id: UUID, track: Track)`. The service serializes session mutations per guild. The adapter sends the attempt ID in track user data and reads it from playback events.

- [ ] Write and run `test_skip_and_late_end_advance_once`. Enqueue A, B and C, start A, skip A, deliver A's completion event. Assert B starts, the old event yields no new attempt and C is still queued. Expect failure before adding the session.
- [ ] Implement the session and rerun `python -m pytest tests/test_bot/test_music_session.py -q`. Expect green.
- [ ] Write and run cog tests for `/play`, `/queue` and `/skip` through a fake audio adapter. Assert first play connects to caller's room, second play queues, foreign room commands leave playback intact and an unavailable audio node returns an explanation. Expect failure before wiring the cog.
- [ ] Load the music extension behind `MUSIC_ENABLED` defaulting to false. Deploy Lavalink as an opt-in Compose service with no host port and no dependency from bot/API startup. Configure the private endpoint and password through environment variables. Use a supported DAVE version of Wavelink, refresh the existing dependency lock, and connect after gateway startup. Begin with SoundCloud and an operator-approved sample file.
- [ ] Run `python -m pytest tests/test_bot/test_music_session.py tests/test_bot/test_music_cog.py -q` and `docker compose config --quiet`. Expect passing tests and valid Compose. Commit the slice and publish a checkpoint. Run an audible sample and a SoundCloud link in a test guild when the VPS and Discord access are available.

## 2. Session lifecycle and Discord controls

**Files:** `src/bot/music/session.py`, `src/bot/music/service.py`, `src/bot/music/lavalink.py`, `src/bot/cogs/music.py`, `src/bot/cogs/voice_manager.py`, `tests/test_bot/test_music_lifecycle.py`, `tests/test_bot/test_voice_manager.py`.

**Interfaces:** The service identifies each session separately from its guild and binds each asynchronous operation to the session and, where applicable, the playback attempt. Discord voice events tell the service the bot's current room and listener presence. A Discord disconnect confirmed by removal from voice ends the session. A temporary transport loss with voice membership retained starts recovery.

- [ ] Write tests for room transfer from A to B with A1 playing and A2 queued, return before 900 seconds, no return through 900 seconds, transport recovery at 119 seconds, timeout at 120 seconds, explicit disconnect, `/stop` by an ordinary listener and a stale callback after a new session starts. Assert current track, position and queue stay intact on transfer or successful recovery. Assert terminal events clear state. Use a controlled clock.
- [ ] Implement the transitions and same-room revalidation after asynchronous loads, timers and button callbacks. A moved session must count listeners in its new room and ignore stale deadlines. Explicit stop or loss of bot membership cancels recovery.
- [ ] Add tests and commands for `/join`, `/stop`, `/pause`, `/resume`, `/volume`, `/seek` and `/play next:true`. Here `/resume` unpauses an active player. Reflect the state in one message with pause/skip/queue buttons. Assert `/join` in B reports A while a session is active in A. Add a regression test that bot moves do not enter existing user tracking and moderation paths.
- [ ] Run `python -m pytest tests/test_bot -q`. Expect green. Verify native transfers, reconnects and buttons in a test guild, then commit and publish a checkpoint.

## 3. Search, additional sources, and production checks

**Files:** `src/bot/music/sources.py`, `src/bot/music/lavalink.py`, `src/bot/cogs/music.py`, `deploy/lavalink/application.yml`, `tests/test_bot/test_music_sources.py`, `README.md`.

**Interfaces:** Source resolution returns an ordered list of candidates or a playlist. The Discord command adds the first candidate for `/play`. `/search` shows up to five and binds selection to the requester and originating room. An exact URL returns the resolved recording or a typed source failure.

- [ ] Write tests for highest-ranked result, manual choice, preserving exact URLs, absent result, transient audio failure followed by one retry, and a failing item advancing to the next. Add a playlist test for ordered incremental import with accurate added/unavailable counts. Reject a pending import or selection arriving after a session ends.
- [ ] Implement YouTube via the dedicated plugin plus SoundCloud and available Bandcamp entries. Verify YouTube search, direct video and playlist from the VPS. On an unhealthy provider, keep other sources usable and show a clear message for its links. Test VK and Yandex only through available free or existing access. Leave unsupported links actionable with manual title search.
- [ ] Add Discord attachment handling with per-file and session limits and cleanup. Add public HTTPS audio and radio only when outgoing requests, redirects and manifest subrequests all enforce the public-network restriction. Test safe allowed audio, denied nonpublic destinations, cleanup on disconnect and radio without seeking. Keep credentials and signed URLs out of logs.
- [ ] Run `python -m pytest -q`, validate Compose and record actual VPS/Discord playback results per source. Request independent review across the whole branch, fix material findings and publish the verified result on the feature branch.

## Handoff checkpoint

The feature branch starts from remote `main`. The first checkpoint contains the spec and this plan. Begin at Task 1 unless newer branch commits show a completed slice. Playback on the new VPS requires a test guild and access to that host. From the other PC, run `git fetch origin` and `git switch --track origin/feat/music-playback` for a fresh local branch.
