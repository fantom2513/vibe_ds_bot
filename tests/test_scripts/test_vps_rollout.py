import os
import subprocess
from unittest.mock import Mock

import pytest

from scripts import vps_rollout as v

OLD, NEW = "b" * 64, "a" * 64


@pytest.fixture
def stack(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOT_DIGEST", "")
    calls = []

    def compose(*args, **kwargs):
        calls.append((os.environ["BOT_DIGEST"], *args))
        return 0

    monkeypatch.setattr(v.music_vps, "compose", compose)
    monkeypatch.setattr(
        v, "_container_digest", lambda: OLD if v.STATE.exists() else None
    )
    return calls


def test_first_start_rechecks_after_pull(stack):
    v.rollout(NEW, lambda: stack.append(("recheck",)))
    assert (
        stack.index((NEW, "pull"))
        < stack.index(("recheck",))
        < stack.index((NEW, "up", "-d", "postgres", "lavalink"))
    )
    assert v.STATE.read_text().strip() == NEW
    assert stack[-1][1] == "exec"


@pytest.mark.parametrize(
    "file,actual", [(None, OLD), (OLD, None), (NEW, OLD), ("main", "main")]
)
def test_partial_state_never_replaced(stack, monkeypatch, file, actual):
    if file:
        v.STATE.write_text(file)
    monkeypatch.setattr(v, "_container_digest", lambda: actual)
    with pytest.raises(RuntimeError):
        v.rollout(NEW, Mock())
    assert not stack


def test_stale_after_pull(stack):
    v.STATE.write_text(OLD)
    with pytest.raises(ValueError):
        v.rollout(NEW, Mock(side_effect=ValueError))
    assert stack == [(NEW, "pull", "bot-api")]
    assert v.STATE.read_text() == OLD


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("failure", ["up", "exec"])
def test_failed_release(stack, monkeypatch, first, failure):
    if not first:
        v.STATE.write_text(OLD)
    record = v.music_vps.compose

    def compose(*args, **kwargs):
        record(*args)
        if os.environ["BOT_DIGEST"] == NEW and args[0] == failure and "bot-api" in args:
            raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(v.music_vps, "compose", compose)
    with pytest.raises(subprocess.CalledProcessError):
        v.rollout(NEW, Mock())
    if first:
        assert not v.STATE.exists()
        assert stack[-1] == (NEW, "rm", "-s", "-f", "bot-api")
    else:
        assert v.STATE.read_text() == OLD
        assert stack[-2][:2] == (OLD, "up")
        assert "--no-deps" in stack[-2] and "--no-build" in stack[-2]
        assert stack[-1][:2] == (OLD, "exec")
        assert (OLD, "pull") not in stack


def test_recheck_rejects_changed_digest(monkeypatch):
    verify = Mock(side_effect=[NEW, OLD])
    monkeypatch.setattr(v, "verified_digest", verify)
    monkeypatch.setattr(v, "sync_discord", Mock())
    monkeypatch.setattr(v, "rollout", lambda digest, check: check())
    with pytest.raises(RuntimeError):
        v.deploy_run("123", "encrypted")


def test_update_syncs_credentials_before_recreating_bot(stack, monkeypatch):
    v.STATE.write_text(OLD)
    monkeypatch.setattr(v, "verified_digest", lambda run: NEW)
    monkeypatch.setattr(v, "sync_discord", lambda run, blob: stack.append((run, "sync", blob)))
    v.deploy_run("123", "encrypted")
    assert [entry[1] for entry in stack] == ["pull", "sync", "up", "exec"]


def test_existing_config_untouched_when_main_changes(stack, monkeypatch):
    v.STATE.write_text(OLD)
    sync = Mock()
    monkeypatch.setattr(v, "verified_digest", Mock(side_effect=[NEW, OLD]))
    monkeypatch.setattr(v, "sync_discord", sync)
    with pytest.raises(RuntimeError, match="changed"):
        v.deploy_run("123", "encrypted")
    sync.assert_not_called()


def test_config_applied_only_after_verification(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    events = []
    monkeypatch.setattr(v, "verified_digest", lambda run: events.append(run) or NEW)
    monkeypatch.setattr(v, "sync_discord", lambda run, blob: events.append((run, blob)))
    monkeypatch.setattr(v, "rollout", lambda digest, check: events.append(digest))
    v.deploy_run("123", "encrypted")
    assert events == ["123", ("123", "encrypted"), NEW]


@pytest.mark.parametrize(
    "ids,image,expected",
    [
        ("", "", None),
        ("abc", v.IMAGE + OLD, OLD),
        ("abc def", v.IMAGE + OLD, "error"),
        ("abc", "untrusted:latest", "error"),
    ],
)
def test_container_inspection(monkeypatch, ids, image, expected):
    inspect = Mock(side_effect=[ids, image])
    monkeypatch.setattr(subprocess, "check_output", inspect)
    if expected == "error":
        with pytest.raises(RuntimeError):
            v._container_digest()
    else:
        assert v._container_digest() == expected


def test_update_success(stack):
    v.STATE.write_text(OLD)
    v.rollout(NEW, Mock())
    assert v.STATE.read_text().strip() == NEW
    assert [call[1] for call in stack] == ["pull", "up", "exec"]


def test_failed_rollback_is_reported(stack, monkeypatch):
    v.STATE.write_text(OLD)
    start = Mock(side_effect=[RuntimeError("new"), RuntimeError("previous")])
    monkeypatch.setattr(v, "_start", start)
    with pytest.raises(RuntimeError, match="previous") as error:
        v.rollout(NEW, Mock())
    assert str(error.value.__context__) == "new"
    assert v.STATE.read_text() == OLD


def test_main_changed_during_lavalink_startup(stack):
    recheck = Mock(side_effect=[None, ValueError("main advanced")])
    with pytest.raises(ValueError, match="main advanced"):
        v.rollout(NEW, recheck)
    assert stack[-1][1] == "run"
    assert not v.STATE.exists()
