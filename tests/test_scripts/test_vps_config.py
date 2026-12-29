import json
import os
import stat
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from scripts import music_vps, vps_config


RUN_ID = "1234"
GUILD = "123456789012345678"
TOKEN = "Discord.Token_" + "a" * 25
SERVICES = {"POSTGRES_PASSWORD", "API_SECRET_KEY", "JWT_SECRET", "LAVALINK_PASSWORD"}


@pytest.fixture
def envelope(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    key = Fernet.generate_key()
    Path("deploy.key").write_bytes(key + b"\n")
    cipher = Fernet(key)

    def seal(payload=None, *, age=0):
        if payload is None:
            payload = {"run_id": RUN_ID, "guild": GUILD, "token": TOKEN}
        if not isinstance(payload, bytes):
            payload = json.dumps(payload).encode()
        return cipher.encrypt_at_time(payload, int(time.time()) - age).decode()

    return seal


def test_replay_cannot_restore_previous_credentials(envelope):
    stale = envelope({"run_id": RUN_ID, "guild": GUILD, "token": "b" * 30}, age=30)
    latest = envelope()
    vps_config.sync_discord(RUN_ID, latest)
    before = Path(".env").read_bytes()
    for blob in (stale, latest):
        with pytest.raises(RuntimeError):
            vps_config.sync_discord(RUN_ID, blob)
        assert Path(".env").read_bytes() == before


def test_sync_initializes_private_env(envelope):
    vps_config.sync_discord(RUN_ID, envelope())
    path = Path(".env")
    header, *lines = path.read_text().splitlines()
    assert header.startswith("# vibe-config-issued ")
    values = dict(line.split("=", 1) for line in lines)
    assert values.pop("DISCORD_GUILD_ID") == GUILD
    assert values.pop("DISCORD_TOKEN") == TOKEN
    assert set(values) == SERVICES
    assert len(set(values.values())) == 4
    assert all(len(value) == 64 for value in values.values())
    assert_private(path)


def assert_private(path):
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_sync_preserves_existing_service_configuration(envelope):
    path = Path(".env")
    old_guild = "234567890123456789"
    old_token = "b" * 30
    music_vps.init_env(path, old_guild, old_token)
    original = path.read_bytes() + b'# Local settings\r\n\r\nMUSIC_SAMPLE_PATH="/srv/test sounds"'
    path.write_bytes(original)
    vps_config.sync_discord(RUN_ID, envelope())
    header, updated = path.read_bytes().split(b"\n", 1)
    assert header.startswith(b"# vibe-config-issued ")
    assert updated == original.replace(old_guild.encode(), GUILD.encode()).replace(
        old_token.encode(), TOKEN.encode()
    )
    assert_private(path)


@pytest.mark.parametrize(
    "payload",
    [
        {"run_id": "different", "guild": GUILD, "token": TOKEN},
        {"run_id": RUN_ID, "guild": GUILD, "token": TOKEN, "extra": 1},
        {"run_id": RUN_ID, "guild": int(GUILD), "token": TOKEN},
        {"run_id": RUN_ID, "guild": GUILD, "token": TOKEN + "\nBAD=1"},
        {"run_id": RUN_ID, "guild": GUILD},
        b"malformed JSON",
        b'{"run_id":"1234","run_id":"1234","guild":"123456789012345678","token":"Discord.Token_aaaaaaaaaaaaaaaaaaaaaaaaa"}',
    ],
)
def test_sync_rejects_bad_payload(envelope, payload):
    with pytest.raises(RuntimeError, match="Discord") as exc:
        vps_config.sync_discord(RUN_ID, envelope(payload))
    assert TOKEN not in str(exc.value)
    assert not Path(".env").exists()


@pytest.mark.parametrize("kind", ["expired", "invalid", "invalid key", "missing key"])
def test_sync_rejects_invalid_envelope(envelope, kind):
    sealed = envelope(age=901 if kind == "expired" else 0)
    if kind == "invalid":
        sealed = "invalid"
    elif kind == "invalid key":
        Path("deploy.key").write_bytes(b"invalid")
    elif kind == "missing key":
        Path("deploy.key").unlink()
    with pytest.raises(RuntimeError, match="Discord"):
        vps_config.sync_discord(RUN_ID, sealed)
    assert not Path(".env").exists()


@pytest.mark.parametrize("kind", ["missing", "duplicate", "malformed", "bad encoding", "empty"])
def test_sync_leaves_damaged_env_untouched(envelope, kind):
    path = Path(".env")
    music_vps.init_env(path, GUILD, TOKEN)
    data = path.read_bytes()
    if kind in {"empty", "missing"}:
        data = b"\n".join(line for line in data.splitlines() if not line.startswith(b"POSTGRES_PASSWORD="))
        if kind == "empty":
            data += b"\nPOSTGRES_PASSWORD=''\n"
    else:
        data += {
            "duplicate": b"DISCORD_TOKEN=duplicate\n",
            "malformed": b"broken line\n",
            "bad encoding": b"\xff\n",
        }[kind]
    path.write_bytes(data)
    with pytest.raises(RuntimeError, match=r"\.env"):
        vps_config.sync_discord(RUN_ID, envelope())
    assert path.read_bytes() == data


def test_failed_replace_preserves_env_and_removes_temporary_file(envelope, monkeypatch):
    path = Path(".env")
    music_vps.init_env(path, GUILD, "b" * 30)
    before = path.read_bytes()

    def fail(source, destination):
        assert destination == path
        assert_private(source)
        raise OSError("replacement failed")

    monkeypatch.setattr(vps_config.os, "replace", fail)
    with pytest.raises(RuntimeError, match=r"\.env"):
        vps_config.sync_discord(RUN_ID, envelope())
    assert path.read_bytes() == before
    assert sorted(p.name for p in Path.cwd().iterdir()) == [".env", "deploy.key"]
