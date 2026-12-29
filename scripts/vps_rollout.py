"""Root-owned production deployment. Run only from /opt/vibe via deploy."""

import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path

from scripts import music_vps
from scripts.vps_config import sync_discord
from scripts.vps_verify import verified_digest

STATE = Path("current.digest")
IMAGE = "ghcr.io/fantom2513/vibe_ds_bot-bot-api@sha256:"


def _container_digest() -> str | None:
    ids = subprocess.check_output(
        [*music_vps.COMPOSE, "ps", "-a", "-q", "bot-api"], text=True
    ).split()
    if not ids:
        return None
    if len(ids) != 1:
        raise RuntimeError("Unexpected number of bot containers")
    image = subprocess.check_output(
        ["docker", "inspect", "--format", "{{.Config.Image}}", ids[0]], text=True
    ).strip()
    if not image.startswith(IMAGE):
        raise RuntimeError("Unexpected deployed image")
    return image.removeprefix(IMAGE)


def _start(digest: str) -> None:
    os.environ["BOT_DIGEST"] = digest
    music_vps.compose(
        "up",
        "-d",
        "--no-build",
        "--no-deps",
        "--pull",
        "never",
        "--wait",
        "--wait-timeout",
        "180",
        "bot-api",
    )
    music_vps.compose("exec", "-T", "bot-api", "python", "-m", "src.bot.music.check")


def rollout(digest: str, recheck: Callable[[], None]) -> None:
    os.environ["BOT_DIGEST"] = digest
    previous = STATE.read_text().strip() if STATE.exists() else None
    if previous is not None and not re.fullmatch(r"[0-9a-f]{64}", previous):
        raise RuntimeError("Invalid previous digest")
    if _container_digest() != previous:
        raise RuntimeError("Container and current.digest disagree, inspect manually")

    if previous is None:
        music_vps.compose("pull")
        recheck()
        music_vps.start_dependencies()
        recheck()
    else:
        music_vps.compose("pull", "bot-api")
        recheck()

    try:
        _start(digest)
        pending = STATE.with_suffix(".tmp")
        pending.write_text(digest + "\n")
        pending.replace(STATE)
    except Exception:
        if previous is None:
            music_vps.compose("rm", "-s", "-f", "bot-api")
        else:
            _start(previous)
        raise


def deploy_run(run_id: str, envelope: str) -> None:
    digest = verified_digest(run_id)
    bootstrap = not STATE.exists()
    if bootstrap:
        # Compose needs the service passwords before it can create the first stack.
        sync_discord(run_id, envelope)

    def recheck() -> None:
        if verified_digest(run_id) != digest:
            raise RuntimeError("Published digest changed during deployment")
        if not bootstrap:
            sync_discord(run_id, envelope)

    rollout(digest, recheck)
