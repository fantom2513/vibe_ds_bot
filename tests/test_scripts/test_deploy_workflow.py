import json
import os
import subprocess
import sys
from pathlib import Path

from cryptography.fernet import Fernet

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "deploy.yaml"
CI_WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yaml"


def test_image_publishing_runs_after_ci_ok_when_other_ci_jobs_are_skipped():
    """The main-image publisher needs both always() and an explicit result check.

    Both halves of this contract were dropped once, separately, and each
    drop reproduced for real:

    - Without `always()`, GitHub skips this job transitively whenever any
      job *anywhere upstream* in the graph was skipped — not just this
      job's direct `needs: ci-ok`, but ci-ok's own needs (lint-frontend,
      build-frontend, docker-build — all path-filtered out on a
      backend-only push). Run 34491429556: ci-ok succeeded, and the
      publisher was still skipped. A plain custom `if:` with no
      always()/success()/failure() does not stop this cascade — only
      always() does.
    - `always()` alone only says "don't skip me for that cascade"; it does
      not check what ci-ok actually returned. Run 34581073049: Lint
      frontend and CI OK both failed, and the publisher still ran and
      pushed both images to GHCR. Hence the explicit
      `needs.ci-ok.result == 'success'` alongside it — not the implicit
      success() default, which is exactly the thing that cascades through
      skips in the first place.
    """
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")

    assert (
        "if: always() && needs.ci-ok.result == 'success' && github.event_name == 'push' && github.ref == 'refs/heads/main'"
        in workflow
    )


def test_deploy_workflow_is_restricted_to_trusted_ci_runs():
    """Only a successful main CI push by the maintainer may trigger deploy."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True, {}))

    assert triggers == {
        "workflow_run": {
            "workflows": ["CI"],
            "types": ["completed"],
            "branches": ["main"],
        }
    }

    condition = workflow["jobs"]["deploy"]["if"]
    assert set(map(str.strip, condition.split("&&"))) == {
        "github.repository == 'fantom2513/vibe_ds_bot'",
        "github.event.workflow_run.head_repository.full_name == github.repository",
        "github.event.workflow_run.actor.login == 'fantom2513'",
        "github.triggering_actor == 'fantom2513'",
        "github.event.workflow_run.head_branch == 'main'",
        "github.event.workflow_run.event == 'push'",
        "github.event.workflow_run.conclusion == 'success'",
    }

    deploy = workflow["jobs"]["deploy"]
    assert deploy["needs"] == "prepare"
    assert workflow["jobs"]["prepare"]["if"] == condition
    assert workflow["permissions"] == {}
    assert deploy["runs-on"] == ["self-hosted", "linux", "x64", "vibe-de"]
    assert deploy["steps"] == [
        {
            "name": "Deploy verified CI run",
            "env": {
                "CI_RUN_ID": "${{ github.event.workflow_run.id }}",
                "ENVELOPE": "${{ needs.prepare.outputs.envelope }}",
            },
            "run": """printf '%s\\n' "$CI_RUN_ID" "$ENVELOPE" | sudo -n /opt/vibe/deploy-run""",
            "shell": "bash",
        }
    ]


def test_hosted_step_emits_only_encrypted_config(tmp_path):
    prepare = yaml.safe_load(WORKFLOW.read_text())["jobs"]["prepare"]
    assert prepare["runs-on"] == "ubuntu-latest"
    (step,) = prepare["steps"]
    key = Fernet.generate_key()
    output = tmp_path / "output"
    env = dict(
        os.environ,
        GITHUB_OUTPUT=str(output),
        CI_RUN_ID="123",
        VIBE_CONFIG_KEY=key.decode(),
        DISCORD_TOKEN="secret" * 5,
        DISCORD_GUILD_ID="123456789012345678",
    )
    result = subprocess.run(
        [sys.executable, "-c", step["run"]], env=env, capture_output=True, check=True
    )
    assert not result.stdout and not result.stderr
    label, blob = output.read_text().strip().split("=", 1)
    assert label == "envelope"
    assert json.loads(Fernet(key).decrypt(blob.encode())) == {
        "run_id": "123",
        "guild": env["DISCORD_GUILD_ID"],
        "token": env["DISCORD_TOKEN"],
    }


def test_ci_exposes_build_digest_only_after_publish():
    jobs = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    assert all(job["runs-on"] == "ubuntu-latest" for job in jobs.values())
    publish = jobs["build-images"]
    assert publish["outputs"]["digest"] == "${{ steps.build-bot.outputs.digest }}"
    marker = jobs["production-digest"]
    assert marker["needs"] == "build-images"
    assert marker["if"] == "always() && needs.build-images.result == 'success'"
    assert marker["name"] == "Production bot ${{ needs.build-images.outputs.digest }}"


def test_sudo_grants_only_argument_free_helper():
    deploy = WORKFLOW.parents[2] / "deploy"
    assert (deploy / "vibe.sudoers").read_text().strip() == (
        'github-runner ALL=(root) NOPASSWD: NOSETENV: /opt/vibe/deploy-run ""'
    )
    unit = (deploy / "vibe-runner.service").read_text()
    assert "User=github-runner\n" in unit
    assert "ExecStart=/home/github-runner/actions-runner/runsvc.sh\n" in unit
    assert "WantedBy=multi-user.target" in unit
    wrapper = (deploy / "vibe-deploy").read_text()
    assert wrapper.startswith("#!/usr/bin/python3 -I\n")
    assert wrapper.index("os.environ.clear()") < wrapper.index(
        "deploy_run(run_id, envelope)"
    )
    assert "fcntl.LOCK_EX | fcntl.LOCK_NB" in wrapper
