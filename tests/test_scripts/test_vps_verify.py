import pytest


@pytest.fixture
def github(monkeypatch):
    from scripts import vps_verify

    repository = {"full_name": "fantom2513/vibe_ds_bot"}
    actor = {"login": "fantom2513"}
    run = {
        "id": 123,
        "workflow_id": 353457391,
        "path": ".github/workflows/ci.yaml",
        "status": "completed",
        "conclusion": "success",
        "event": "push",
        "head_branch": "main",
        "head_sha": "a" * 40,
        "actor": actor,
        "triggering_actor": actor,
        "repository": repository,
        "head_repository": repository,
        "run_attempt": 2,
    }
    job = {
        "name": f"Production bot sha256:{'b' * 64}",
        "status": "completed",
        "conclusion": "success",
    }
    replies = {
        "/actions/runs/123": run,
        "/actions/runs/123/attempts/2/jobs?per_page=100": {
            "total_count": 1,
            "jobs": [job],
        },
        "/branches/main": {"name": "main", "commit": {"sha": "a" * 40}},
    }
    monkeypatch.setattr(vps_verify, "_github_json", replies.__getitem__)
    return vps_verify, replies


def test_returns_digest_and_rechecks_main_on_repeat(github):
    verifier, replies = github
    assert verifier.verified_digest("123") == "b" * 64

    replies["/branches/main"]["commit"]["sha"] = "c" * 40
    with pytest.raises(ValueError, match="main"):
        verifier.verified_digest("123")


@pytest.mark.parametrize(
    "run_id", ["", "0", "0123", "123/attempts/4", "１２３", "123\n"]
)
def test_rejects_noncanonical_run_id(github, run_id):
    verifier, _ = github
    with pytest.raises(ValueError, match="run ID"):
        verifier.verified_digest(run_id)


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("id", 124),
        ("workflow_id", 353457392),
        ("path", ".github/workflows/other.yaml"),
        ("status", "in_progress"),
        ("conclusion", "failure"),
        ("event", "pull_request"),
        ("head_branch", "dev"),
        ("head_sha", "A" * 40),
        ("actor", {"login": "other"}),
        ("triggering_actor", {"login": "other"}),
        ("repository", {"full_name": "other/vibe_ds_bot"}),
        ("head_repository", {"full_name": "other/vibe_ds_bot"}),
        ("run_attempt", True),
    ],
)
def test_rejects_untrusted_run(github, field, replacement):
    verifier, replies = github
    replies["/actions/runs/123"][field] = replacement
    with pytest.raises(ValueError, match="run"):
        verifier.verified_digest("123")


@pytest.mark.parametrize(
    "problem", ["duplicate", "paginated", "failed", "in_progress", "bad_digest"]
)
def test_rejects_untrusted_job_list(github, problem):
    verifier, replies = github
    payload = replies["/actions/runs/123/attempts/2/jobs?per_page=100"]
    job = payload["jobs"][0]
    if problem == "duplicate":
        payload["jobs"].append({**job, "conclusion": "failure"})
        payload["total_count"] = 2
    elif problem == "paginated":
        payload["total_count"] = 101
    elif problem == "failed":
        job["conclusion"] = "failure"
    elif problem == "in_progress":
        job["status"] = "in_progress"
    else:
        job["name"] = f"Production bot sha256:{'B' * 64}"

    with pytest.raises(ValueError, match="job"):
        verifier.verified_digest("123")
