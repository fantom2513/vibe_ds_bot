import re
from pathlib import Path

import pytest
import yaml

WORKFLOW = (
    Path(__file__).resolve().parents[2] / ".github" / "workflows" / "deploy.yaml"
)
CI_WORKFLOW = (
    Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yaml"
)
BOOTSTRAP_AND_PARTIAL_FLOW = re.compile(
    r'''(?ms)
^          if \[\[ -z "\$bot_previous" && -z "\$frontend_previous" \]\]; then$
^            bootstrap=true$
^            echo "::notice::no previous containers found; performing bootstrap deploy"$
^          elif \[\[ -z "\$bot_previous" \|\| -z "\$frontend_previous" \]\]; then$
^            echo '::error::partial previous-container state; rollback unavailable — refusing to deploy' >&2$
^            exit 1$
^          fi$
^          if \[\[ "\$bootstrap" == false \]\]; then$
^            printf 'BOT_IMAGE=%q\\nFRONTEND_IMAGE=%q\\n' "\$bot_previous" "\$frontend_previous" > previous-images\.env$
^          fi$
^          compose=\(docker compose --env-file \.env -f docker-compose\.yml -f docker-compose\.deploy\.yaml\)$
.*?^          "\$\{compose\[@\]\}" pull bot-api frontend$
.*?^          "\$\{compose\[@\]\}" up -d --no-build \|\| up_status=\$\?$
.*?^          if ! wait_for_healthy; then$
^            if \[\[ "\$bootstrap" == true \]\]; then$
^              echo '::error::bootstrap containers did not become healthy; no rollback target exists' >&2$
^              exit 1$
^            fi$
^            set -a$
'''
)
NORMAL_ROLLBACK_FLOW = re.compile(
    r'''(?ms)
^            set -a$
^            \. \.\/previous-images\.env$
^            set \+a$
^            cat > docker-compose\.rollback\.yaml <<EOF$
.*?^            "\$\{rollback_compose\[@\]\}" up -d --no-build \|\| echo 'rollback compose up reported failure; falling through to health check'$
'''
)


def _assert_deploy_control_flow(source: str) -> None:
    """Validate branch order for bootstrap, partial-state, and rollback paths."""
    assert BOOTSTRAP_AND_PARTIAL_FLOW.search(source), "bootstrap/partial flow changed"
    assert NORMAL_ROLLBACK_FLOW.search(source), "normal rollback flow changed"
    assert len(re.findall(r"(?m)^            cat > docker-compose\.rollback\.yaml <<EOF$", source)) == 1
    assert len(re.findall(r'(?m)^            "\$\{rollback_compose\[@\]\}" up -d --no-build', source)) == 1


def test_workflow_enforces_ordered_bootstrap_partial_and_rollback_control_flow():
    """Protect the approved bootstrap and normal rollback control-flow contract."""
    _assert_deploy_control_flow(WORKFLOW.read_text(encoding="utf-8"))


def test_control_flow_contract_rejects_bootstrap_fallthrough():
    """A missing bootstrap exit must not fall through into normal rollback."""
    workflow = WORKFLOW.read_text(encoding="utf-8")
    malformed = workflow.replace(
        """              echo '::error::bootstrap containers did not become healthy; no rollback target exists' >&2
              exit 1
            fi
            set -a""",
        """              echo '::error::bootstrap containers did not become healthy; no rollback target exists' >&2
            fi
            set -a""",
        1,
    )

    with pytest.raises(AssertionError, match="bootstrap/partial flow changed"):
        _assert_deploy_control_flow(malformed)


def test_control_flow_contract_rejects_partial_state_continuing_to_deploy():
    """A partial rollback target must exit before normal capture and deploy."""
    workflow = WORKFLOW.read_text(encoding="utf-8")
    malformed = workflow.replace(
        """            echo '::error::partial previous-container state; rollback unavailable — refusing to deploy' >&2
            exit 1
          fi
          if [[ "$bootstrap" == false ]]; then""",
        """            echo '::error::partial previous-container state; rollback unavailable — refusing to deploy' >&2
          fi
          if [[ "$bootstrap" == false ]]; then""",
        1,
    )

    with pytest.raises(AssertionError, match="bootstrap/partial flow changed"):
        _assert_deploy_control_flow(malformed)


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

    checkout = workflow["jobs"]["deploy"]["steps"][0]
    assert checkout["with"]["ref"] == "${{ github.event.workflow_run.head_sha }}"
