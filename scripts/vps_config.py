"""Synchronize private Discord configuration for a verified deployment."""

import json
import os
import re
import secrets
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from scripts.music_vps import validate_discord


SERVICE_KEYS = ("POSTGRES_PASSWORD", "API_SECRET_KEY", "JWT_SECRET", "LAVALINK_PASSWORD")
STAMP = "# vibe-config-issued "
ASSIGNMENT = re.compile(r"[ \t]*(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*=[ \t]*(.*)")
QUOTED_VALUE = re.compile(r"""(['"])((?:\\.|(?!\1).)*)\1[ \t]*(?:#.*)?""")


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _decrypt(run_id: str, envelope: str) -> tuple[dict[str, str], int]:
    try:
        cipher = Fernet(Path("deploy.key").read_bytes().strip())
        issued = cipher.extract_timestamp(envelope.encode("ascii"))
        payload = json.loads(cipher.decrypt(envelope.encode("ascii"), ttl=900), object_pairs_hook=_unique_pairs)
        if (
            not isinstance(payload, dict)
            or payload.keys() != {"run_id", "guild", "token"}
            or not all(isinstance(value, str) for value in payload.values())
            or payload["run_id"] != run_id
            or not validate_discord(payload["guild"], payload["token"])
        ):
            raise ValueError
    except (OSError, InvalidToken, ValueError, RecursionError):
        raise RuntimeError("Invalid Discord deployment envelope") from None
    return {"DISCORD_GUILD_ID": payload["guild"], "DISCORD_TOKEN": payload["token"]}, issued


def _read_value(raw: str) -> str:
    if raw.startswith(("'", '"')):
        quoted = QUOTED_VALUE.fullmatch(raw)
        if quoted is None:
            raise ValueError
        return quoted[2]
    return re.split(r"[ \t]+#", raw, maxsplit=1)[0].strip() if not raw.startswith("#") else ""


def _update_config(path: Path, discord: dict[str, str], issued: int) -> str:
    header = f"{STAMP}{issued}\n"
    try:
        with path.open(encoding="utf-8", newline="") as file:
            lines = file.readlines()
    except FileNotFoundError:
        service_secrets = {key: secrets.token_hex(32) for key in SERVICE_KEYS}
        return header + "".join(f"{key}={value}\n" for key, value in (discord | service_secrets).items())

    required = {*discord, *SERVICE_KEYS}
    existing = {}
    for index, line in enumerate(lines):
        content = line.rstrip("\r\n")
        if content.startswith(STAMP):
            if issued <= int(content.removeprefix(STAMP)):
                raise ValueError
            lines[index] = ""
            continue
        if "\x00" in content:
            raise ValueError
        if not content.strip() or content.lstrip().startswith("#"):
            continue
        assignment = ASSIGNMENT.fullmatch(content)
        if assignment is None:
            raise ValueError
        key, raw = assignment.groups()
        if key in existing:
            raise ValueError
        existing[key] = _read_value(raw)
        if key in discord:
            ending = line[len(content):]
            lines[index] = f"{key}={discord[key]}{ending}"
    if any(not existing.get(key) for key in required):
        raise ValueError
    if not validate_discord(existing["DISCORD_GUILD_ID"], existing["DISCORD_TOKEN"]):
        raise ValueError
    return header + "".join(lines)


def _write_config(path: Path, content: str) -> None:
    fd, filename = tempfile.mkstemp(prefix=".env.", dir=path.parent)
    pending = Path(filename)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def sync_discord(run_id: str, envelope: str) -> None:
    """Update only Discord credentials in the deployment directory's .env."""
    discord, issued = _decrypt(run_id, envelope)
    path = Path(".env")
    try:
        _write_config(path, _update_config(path, discord, issued))
    except (OSError, ValueError):
        raise RuntimeError("Unable to synchronize deployment .env") from None
