"""Verify the production image digest against GitHub's public CI metadata."""

import http.client
import json
import re
from typing import Any


_REPOSITORY = "fantom2513/vibe_ds_bot"
_ACTOR = "fantom2513"
_WORKFLOW_ID = 353457391
_JOB_PREFIX = "Production bot sha256:"


def _github_json(path: str) -> dict[str, Any]:
    connection = http.client.HTTPSConnection("api.github.com", timeout=10)
    try:
        connection.request(
            "GET",
            f"/repos/{_REPOSITORY}{path}",
            headers={
                "Accept": "application/vnd.github+json",
                "Cache-Control": "no-cache",
                "User-Agent": "vibe-ds-bot-vps",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"GitHub API returned HTTP {response.status}")
        payload = json.loads(response.read())
    except (OSError, http.client.HTTPException) as exc:
        raise ValueError("GitHub API request failed") from exc
    finally:
        connection.close()
    if not isinstance(payload, dict):
        raise ValueError("GitHub API returned an invalid object")
    return payload


def verified_digest(run_id: str) -> str:
    """Return the digest published by a successful CI run for current main."""
    if not re.fullmatch(r"[1-9][0-9]{0,18}", run_id):
        raise ValueError("Invalid GitHub Actions run ID")

    run_path = f"/actions/runs/{run_id}"
    run = _github_json(run_path)
    expected = {
        "id": int(run_id),
        "workflow_id": _WORKFLOW_ID,
        "path": ".github/workflows/ci.yaml",
        "status": "completed",
        "conclusion": "success",
        "event": "push",
        "head_branch": "main",
    }
    if any(run.get(key) != value for key, value in expected.items()):
        raise ValueError("Untrusted GitHub Actions run metadata")
    for key, field, value in (
        ("actor", "login", _ACTOR),
        ("triggering_actor", "login", _ACTOR),
        ("repository", "full_name", _REPOSITORY),
        ("head_repository", "full_name", _REPOSITORY),
    ):
        metadata = run.get(key)
        if not isinstance(metadata, dict) or metadata.get(field) != value:
            raise ValueError(f"Untrusted GitHub Actions run {key}")

    attempt = run.get("run_attempt")
    sha = run.get("head_sha")
    if type(attempt) is not int or attempt < 1:
        raise ValueError("Invalid GitHub Actions run attempt")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Invalid GitHub Actions run SHA")

    payload = _github_json(f"{run_path}/attempts/{attempt}/jobs?per_page=100")
    jobs = payload.get("jobs")
    count = payload.get("total_count")
    if not isinstance(jobs, list) or type(count) is not int or count != len(jobs):
        raise ValueError("Incomplete GitHub Actions job list")
    production_jobs = []
    for job in jobs:
        if not isinstance(job, dict) or not isinstance(job.get("name"), str):
            raise ValueError("Invalid GitHub Actions job metadata")
        if job["name"].startswith(_JOB_PREFIX):
            production_jobs.append(job)
    if len(production_jobs) != 1:
        raise ValueError("Expected exactly one production digest job")
    job = production_jobs[0]
    digest = job["name"].removeprefix(_JOB_PREFIX)
    if (
        job.get("status") != "completed"
        or job.get("conclusion") != "success"
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
    ):
        raise ValueError("Invalid production digest job")

    branch = _github_json("/branches/main")
    commit = branch.get("commit")
    if (
        branch.get("name") != "main"
        or not isinstance(commit, dict)
        or commit.get("sha") != sha
    ):
        raise ValueError("GitHub Actions run does not match the current main SHA")
    return digest
