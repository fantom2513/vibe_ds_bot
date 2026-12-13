import os
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from scripts import music_vps


def test_private_configuration(tmp_path):
    path = tmp_path / ".env"
    music_vps.init_env(path, "123456789012345678", "a" * 50)
    if os.name == "posix":
        assert path.stat().st_mode & 0o077 == 0
    values = dict(line.split("=", 1) for line in path.read_text().splitlines())
    secrets = {values[key] for key in ("POSTGRES_PASSWORD", "API_SECRET_KEY", "JWT_SECRET", "LAVALINK_PASSWORD")}
    assert len(secrets) == 4 and all(len(secret) == 64 for secret in secrets)
    with pytest.raises(SystemExit):
        music_vps.init_env(path, "123456789012345678", "b" * 50)
    assert "a" * 50 in path.read_text()


def test_reject_bad_config(tmp_path):
    path = tmp_path / ".env"
    with pytest.raises(SystemExit):
        music_vps.init_env(path, "123456789012345678", "a" * 50 + "\nBAD=1")
    assert not path.exists()


def test_vps_stack():
    path = Path(__file__).resolve().parents[2] / "compose.vps.yaml"
    services = yaml.safe_load(path.read_text(encoding="utf8"))["services"]
    assert set(services) == {"postgres", "lavalink", "bot-api"}
    assert all("ports" not in s and "env_file" not in s for s in services.values())
    assert set(services["lavalink"]["environment"]) == {"LAVALINK_SERVER_PASSWORD", "JAVA_TOOL_OPTIONS"}
    assert "-Xmx192m" in services["lavalink"]["environment"]["JAVA_TOOL_OPTIONS"]
    assert "shared_buffers=32MB" in services["postgres"]["command"]
    for service in services.values():
        assert service["logging"] == {"driver": "local", "options": {"max-size": "5m", "max-file": "3"}}
    assert set(services["postgres"]["environment"]) == {"POSTGRES_USER", "POSTGRES_DB", "POSTGRES_PASSWORD"}
    assert services["bot-api"]["environment"]["MUSIC_ENABLED"] == "true"
    for flag in ("discord_connected", "db_connected", "play_synced"):
        assert flag in services["bot-api"]["healthcheck"]["test"][-1]


def test_vps_requires_pinned_bot_image():
    path = Path(__file__).resolve().parents[2] / "compose.vps.yaml"
    bot = yaml.safe_load(path.read_text(encoding="utf8"))["services"]["bot-api"]
    assert "build" not in bot
    assert bot["image"].startswith("ghcr.io/fantom2513/vibe_ds_bot-bot-api@sha256:${BOT_DIGEST:?")


@pytest.mark.parametrize("digest", ["", "main", "a" * 63, "a" * 65, "z" * 64, "a" * 64 + "\n"])
def test_invalid_digest_before_compose(monkeypatch, digest):
    monkeypatch.setenv("BOT_DIGEST", digest)
    command = Mock(side_effect=AssertionError("unexpected Compose invocation"))
    monkeypatch.setattr(music_vps, "compose", command)
    with pytest.raises(SystemExit, match="BOT_DIGEST"):
        music_vps.deploy()
    command.assert_not_called()


@pytest.mark.parametrize("ready", [True, False])
def test_audio_preflight(monkeypatch, ready):
    monkeypatch.setenv("BOT_DIGEST", "a" * 64)
    def command(*args, **kwargs):
        return int(args[0] == "run" and not ready)

    compose = Mock(side_effect=command)
    monkeypatch.setattr(music_vps, "compose", compose)
    monkeypatch.setattr(music_vps.time, "sleep", Mock())
    if ready:
        music_vps.deploy()
        assert compose.call_args_list[1].args == ("pull",)
        assert all("build" not in call.args for call in compose.call_args_list)
        assert compose.call_args_list[-2].args[:3] == ("up", "-d", "--wait")
        assert compose.call_args.args[0] == "exec"
    else:
        with pytest.raises(SystemExit):
            music_vps.deploy()
        assert all("--wait" not in call.args for call in compose.call_args_list)
