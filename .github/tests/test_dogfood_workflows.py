"""This repository runs the ci-secure gate and the ci-speedup guard it ships on
its own workflows, and each workflow differs from what an adopter gets only
where declared."""
from __future__ import annotations

from pathlib import Path
import re

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[2]
BUNDLE = ROOT / "skills" / "ci-optimiser"
SECURITY = ROOT / ".github" / "workflows" / "ci-security.yml"
GUARD = ROOT / ".github" / "workflows" / "ci-speedup-guard.yml"
TEMPLATE = BUNDLE / "ci-secure" / "scaffold" / "ci-secure.yml"
WORKFLOW_CHECKS = BUNDLE / "templates" / "github-workflow-checks.yml"
PINNED = re.compile(r"^[\w.-]+/[\w.-]+@[0-9a-f]{40}$")


def load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def triggers(workflow: dict) -> dict:
    return workflow[True] if True in workflow else workflow["on"]


def steps(workflow: dict):
    return [step for job in workflow["jobs"].values() for step in job.get("steps", [])]


@pytest.mark.parametrize("path", [SECURITY, GUARD, WORKFLOW_CHECKS], ids=lambda p: p.name)
def test_actions_are_pinned_and_checkouts_drop_credentials(path):
    for step in steps(load(path)):
        if "uses" in step:
            assert PINNED.match(step["uses"]), step["uses"]
        if step.get("uses", "").startswith("actions/checkout@"):
            assert step["with"]["persist-credentials"] is False
    assert load(path)["permissions"] == {"contents": "read"}


def test_security_runs_the_shipped_gate_in_the_merge_queue():
    ours, template = load(SECURITY), load(TEMPLATE)
    assert set(triggers(ours)) == set(triggers(template)) | {"merge_group"}
    assert set(ours["jobs"]) == {"scan"}
    run = ours["jobs"]["scan"]["steps"][-1]
    assert run["run"] == "python3 skills/ci-optimiser/ci-secure/scaffold/gate.py --advisory"
    assert "scan.py" not in run["run"]
    template_env = template["jobs"]["scan"]["steps"][-1]["env"]
    for key in ("CI_SECURE_GH_IMPOSTOR", "GH_TOKEN", "CI_SECURE_GH_STRICT"):
        assert run["env"][key] == template_env[key], key


def test_security_verdict_cannot_be_mistaken_for_the_blocking_check():
    workflow = load(SECURITY)
    assert workflow["jobs"]["scan"]["name"] == "ci-secure (advisory)"
    assert workflow["concurrency"] == {
        "group": "ci-secure-${{ github.workflow }}-${{ github.event_name }}-${{ github.event.pull_request.number || github.run_id }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }


def test_guard_compares_base_and_merge_with_the_base_guard_first():
    workflow = load(GUARD)
    assert set(triggers(workflow)) == {"pull_request"}
    assert triggers(workflow)["pull_request"]["types"] == ["opened", "synchronize", "reopened", "edited"]
    job = workflow["jobs"]["scan"]
    assert job["name"] == "ci-speedup-guard"
    checkout = job["steps"][0]
    assert checkout["with"]["path"] == "merge" and checkout["with"]["fetch-depth"] == 2
    compare = job["steps"][-1]
    assert "if" not in compare, "a condition could skip the guard and report green"
    script = compare["run"]
    assert script.index("guard=base/") < script.index("guard=merge/")
    assert "--base base --merge merge" in script


def test_guard_timeout_holds_both_engine_scans():
    source = (BUNDLE / "ci-speedup" / "scripts" / "guard.py").read_text(encoding="utf-8")
    scan_timeout = int(re.search(r"^SCAN_TIMEOUT_SECONDS = (\d+)", source, re.M)[1])
    assert load(GUARD)["jobs"]["scan"]["timeout-minutes"] * 60 > 2 * scan_timeout


def test_workflow_checks_run_independently_on_every_pr_and_queue_candidate():
    workflow = load(WORKFLOW_CHECKS)
    assert triggers(workflow) == {
        "pull_request": None,
        "merge_group": {"types": ["checks_requested"]},
    }
    assert set(workflow["jobs"]) == {"actionlint", "zizmor"}
    assert workflow["concurrency"] == {
        "group": "${{ github.workflow }}-${{ github.event_name }}-${{ github.event.pull_request.number || github.run_id }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }
    for name, job in workflow["jobs"].items():
        assert job["name"] == name
        assert not {"if", "needs", "continue-on-error", "permissions"} & job.keys()
        for step in job["steps"]:
            assert not {"if", "continue-on-error"} & step.keys()
    scan = next(step for step in steps(workflow)
                if step.get("uses", "").startswith("zizmorcore/zizmor-action@"))
    assert scan["with"]["advanced-security"] is False
    # The pinned action bundles a hashed default wheel lock. A separate
    # scanner version can drift beyond the locks available at that SHA.
    assert "version" not in scan["with"]


def test_ci_verdict_uses_a_separate_runner_pool_and_requires_both_lanes():
    jobs = load(ROOT / ".github" / "workflows" / "ci.yml")["jobs"]
    verdict = jobs["ci"]
    assert verdict["runs-on"] == "ubuntu-slim"
    assert set(verdict["needs"]) == {"test", "workflow-lint"}
    assert all(jobs[name]["runs-on"] == "ubuntu-latest" for name in verdict["needs"])
    assert verdict["if"] == "always()"
    assert verdict["permissions"] == {"actions": "read", "contents": "read"}
