"""Bootstrap Vibe on a Linux VPS. Run from the repository root."""

import argparse
import getpass
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path


def validate_discord(guild: str, token: str) -> bool:
    return bool(re.fullmatch(r"[1-9][0-9]{15,19}", guild) and re.fullmatch(r"[A-Za-z0-9._-]{20,}", token))


def init_env(path: Path, guild: str, token: str) -> None:
    if not validate_discord(guild, token):
        raise SystemExit("Invalid guild ID or Discord bot token")
    values = {"DISCORD_GUILD_ID": guild, "DISCORD_TOKEN": token}
    for key in ("POSTGRES_PASSWORD", "API_SECRET_KEY", "JWT_SECRET", "LAVALINK_PASSWORD"):
        values[key] = secrets.token_hex(32)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise SystemExit("Keeping existing .env. Use up to start or update.") from None
    with os.fdopen(fd, "w") as file:
        for key, value in values.items():
            file.write(f"{key}={value}\n")


COMPOSE = ["docker", "compose", "--env-file", ".env", "-f", "compose.vps.yaml"]


def compose(*args: str, check: bool = True) -> int:
    return subprocess.run([*COMPOSE, *args], check=check).returncode


def deploy() -> None:
    if not re.fullmatch(r"[0-9a-f]{64}", os.environ.get("BOT_DIGEST", "")):
        raise SystemExit("Set BOT_DIGEST to the 64 lowercase hex digits from the verified CI bot image")
    compose("config", "--quiet")
    compose("pull")
    start_dependencies()
    compose("up", "-d", "--wait", "--wait-timeout", "180", "bot-api")
    compose("exec", "-T", "bot-api", "python", "-m", "src.bot.music.check")


def start_dependencies() -> None:
    compose("up", "-d", "postgres", "lavalink")
    for attempt in range(12):
        if not compose("run", "--rm", "--no-deps", "-T", "bot-api", "python", "-m", "src.bot.music.check", check=False):
            break
        if attempt < 11:
            time.sleep(5)
    else:
        raise SystemExit("Lavalink unavailable. Inspect docker compose -f compose.vps.yaml logs lavalink")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["init", "up"])
    args = parser.parse_args()
    if not Path("compose.vps.yaml").is_file():
        sys.exit("Run from the repository root")
    if args.action == "init":
        if not sys.stdin.isatty():
            sys.exit("Run init in an interactive terminal")
        init_env(Path(".env"), input("Discord guild ID: ").strip(), getpass.getpass("Discord bot token: ").strip())
    else:
        deploy()
