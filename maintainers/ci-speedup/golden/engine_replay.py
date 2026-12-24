"""Replay ci-speedup on a golden recording: its frozen checkout and API fixtures.

compare.py loads this file and keeps the comparison and the independent oracle.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def load(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} is not an object")
    return value


def _fixture_name(endpoint: str) -> str:
    endpoint_safe = endpoint
    for operator, word in ((">=", "gte"), ("<=", "lte"), (">", "gt"), ("<", "lt")):
        endpoint_safe = endpoint_safe.replace(operator, word)
    safe = "".join(
        character if character.isalnum() or character in "._-" else "_"
        for character in endpoint_safe
    )
    if len(safe) > 200:
        safe = safe[:200] + hashlib.sha256(endpoint.encode()).hexdigest()[:8]
    return safe + ".json"


def _fixture_json(payload: dict[str, Any]) -> str:
    # Transient replay pages are machine-only. Indentation forces the slow
    # Python encoder on older interpreters and adds padding to every endpoint alias.
    return json.dumps(payload, separators=(",", ":")) + "\n"


def _write_fixture(destination: Path, endpoints: list[str], payload: dict[str, Any]) -> None:
    """Serve one payload at every spelling of its endpoint, encoded once."""
    text = _fixture_json(payload)
    for endpoint in endpoints:
        (destination / _fixture_name(endpoint)).write_text(text, encoding="utf-8")


def _synthesize_month_replay(recording: Path, destination: Path) -> set[str]:
    """Expose normalized month-wide facts through ordinary replay endpoints."""
    month_path = recording / "month-wide.json.gz"
    if not month_path.is_file():
        return set()
    with gzip.open(month_path, "rt", encoding="utf-8") as stream:
        month = json.load(stream)
    manifest = load(recording / "manifest.json")
    repository = str(manifest["repository"])
    workflow_endpoint = f"repos/{repository}/actions/workflows?per_page=100"
    workflow_fixture = destination / _fixture_name(workflow_endpoint)
    if not workflow_fixture.is_file():
        return set()
    workflow_payload = load(workflow_fixture)
    workflows = {
        str(row.get("name") or row.get("path") or ""): row
        for row in workflow_payload.get("workflows") or [] if isinstance(row, dict)
    }

    # The sanitized month and copied API pages used to name the same commit in
    # two different ways (``commit-NNNNNN`` versus a hexadecimal SHA).  Normalize
    # copied page rows to the month identity by workflow + run timestamp before
    # deduplication, and alias the corresponding check-run fixture.
    commits_by_workflow_time: dict[tuple[str, str], set[str]] = {}
    month_shas = {
        str(commit.get("sha") or "")
        for commit in month.get("pr_commits") or [] if isinstance(commit, dict)
    }
    for commit in month.get("pr_commits") or []:
        if not isinstance(commit, dict):
            continue
        for run in commit.get("runs") or []:
            if isinstance(run, dict) and run.get("workflow") and run.get("created_at"):
                commits_by_workflow_time.setdefault(
                    (str(run["workflow"]), str(run["created_at"])), set()
                ).add(str(commit.get("sha") or ""))

    existing_heads: dict[int, set[str]] = {}
    existing_run_ids: set[int] = set()
    existing_pages: dict[int, dict[str, Any]] = {}
    existing_runs_by_workflow_time: dict[
        tuple[str, str], list[dict[str, Any]]
    ] = {}
    for workflow in workflows.values():
        workflow_id = int(workflow.get("id") or 0)
        endpoint = f"repos/{repository}/actions/workflows/{workflow_id}/runs?per_page=100"
        fixture = destination / _fixture_name(endpoint)
        if fixture.is_file():
            payload = load(fixture)
            for run in payload.get("workflow_runs") or []:
                if not isinstance(run, dict):
                    continue
                replacements = commits_by_workflow_time.get((
                    str(workflow.get("name") or workflow.get("path") or ""),
                    str(run.get("created_at") or ""),
                ), set())
                replacement = next(iter(replacements)) if len(replacements) == 1 else ""
                old_sha = str(run.get("head_sha") or "")
                if replacement:
                    run["head_sha"] = replacement
                    run["pull_requests"] = []
                    if isinstance(run.get("head_commit"), dict):
                        run["head_commit"]["id"] = replacement
                    old_token = _fixture_name(
                        f"repos/{repository}/commits/{old_sha}/check-runs?per_page=100")
                    new_token = _fixture_name(
                        f"repos/{repository}/commits/{replacement}/check-runs?per_page=100")
                    old_check = destination / old_token
                    new_check = destination / new_token
                    if old_check.is_file() and not new_check.exists():
                        shutil.copy2(old_check, new_check)
                existing_runs_by_workflow_time.setdefault((
                    str(workflow.get("name") or workflow.get("path") or ""),
                    str(run.get("created_at") or ""),
                ), []).append(run)
            kept_runs = []
            for run in payload.get("workflow_runs") or []:
                if not isinstance(run, dict):
                    kept_runs.append(run)
                    continue
                is_pr = str(run.get("event") or "") in {
                    "pull_request", "pull_request_target", "merge_group"}
                if is_pr and str(run.get("head_sha") or "") not in month_shas:
                    continue
                kept_runs.append(run)
            payload["workflow_runs"] = kept_runs
            fixture.write_text(
                _fixture_json(payload),
                encoding="utf-8")
            existing_pages[workflow_id] = payload
            existing_heads[workflow_id] = {
                str(run.get("head_sha") or "")
                for run in payload.get("workflow_runs") or [] if isinstance(run, dict)
            }
            existing_run_ids.update(
                int(run.get("id") or 0)
                for run in payload.get("workflow_runs") or []
                if isinstance(run, dict) and run.get("id")
            )

    runs_by_workflow: dict[int, list[dict[str, Any]]] = {}
    run_serial = 0
    job_serial = 0
    commits = sorted(
        (row for row in month.get("pr_commits") or [] if isinstance(row, dict)),
        key=lambda row: str(row.get("created_at") or ""), reverse=True,
    )
    for commit in commits:
        source_runs = [
            run for run in commit.get("runs") or [] if isinstance(run, dict)]
        source_jobs = [
            job for job in commit.get("jobs") or [] if isinstance(job, dict)]
        if not source_runs:
            # Schema-v1 fixtures originally stored only workflow-tagged jobs.
            # Preserve replay compatibility by creating one run per workflow;
            # new recordings use explicit run_key rows and never take this path.
            for workflow_name in sorted({
                    str(job.get("workflow") or "") for job in source_jobs}):
                matching = [job for job in source_jobs
                            if str(job.get("workflow") or "") == workflow_name]
                source_runs.append({
                    "workflow": workflow_name, "status": "completed",
                    "created_at": commit.get("created_at"),
                    "updated_at": max((str(job.get("completed_at") or "")
                                       for job in matching), default=commit.get("created_at")),
                    "jobs_recorded": True,
                })
        jobs_by_run: dict[int, list[dict[str, Any]]] = {
            index: [] for index in range(len(source_runs))}

        # New recordings carry an explicit run_key.  Older public recordings
        # predate that field, so bind their jobs to the same-workflow run whose
        # recorded time window is closest.  Never pool every job with the same
        # workflow name into every run: matrix/retry runs are distinct API rows.
        run_key_to_index = {
            str(run.get("run_key")): index
            for index, run in enumerate(source_runs) if run.get("run_key")}
        for job in source_jobs:
            tagged = run_key_to_index.get(str(job.get("run_key") or ""))
            candidates = [
                index for index, run in enumerate(source_runs)
                if str(run.get("workflow") or "")
                == str(job.get("workflow") or "")]
            if tagged is not None:
                chosen = tagged
            elif candidates:
                job_end = str(job.get("completed_at") or job.get("started_at") or "")
                chosen = min(
                    candidates,
                    key=lambda index: (
                        abs((datetime.fromisoformat(
                            str(source_runs[index].get("updated_at")
                                or source_runs[index].get("created_at"))
                            .replace("Z", "+00:00"))
                             - datetime.fromisoformat(job_end.replace("Z", "+00:00")))
                            .total_seconds())
                        if job_end and (source_runs[index].get("updated_at")
                                        or source_runs[index].get("created_at"))
                        else float("inf"),
                        index,
                    ),
                )
            else:
                continue
            jobs_by_run[chosen].append(job)

        for run_index, source_run in enumerate(source_runs):
            workflow_name = str(source_run.get("workflow") or "")
            jobs = jobs_by_run.get(run_index) or []
            jobs_recorded = (bool(source_run.get("jobs_recorded"))
                             if "jobs_recorded" in source_run else bool(jobs))
            workflow = workflows.get(workflow_name)
            if not workflow:
                continue
            workflow_id = int(workflow.get("id") or 0)
            head_sha = str(commit.get("sha") or "")
            created_at = str(source_run.get("created_at")
                             or commit.get("created_at") or "")
            if not workflow_id or not head_sha:
                continue
            starts = sorted(str(job.get("started_at") or "") for job in jobs
                            if job.get("started_at"))
            ends = sorted(str(job.get("completed_at") or "") for job in jobs
                          if job.get("completed_at"))
            completed = (bool(commit.get("completed"))
                         and str(source_run.get("status") or "completed") == "completed")
            failed = any(job.get("conclusion") not in (None, "success", "skipped") for job in jobs)
            copied_matches = [
                row for row in existing_runs_by_workflow_time.get(
                    (workflow_name, created_at), [])
                if str(row.get("head_sha") or "") == head_sha and row.get("id")
            ]
            copied_run = len(copied_matches) == 1
            if copied_run:
                run_id = int(copied_matches[0]["id"])
                if run_id not in existing_run_ids:
                    runs_by_workflow.setdefault(workflow_id, []).append(
                        copied_matches[0])
                    existing_run_ids.add(run_id)
            else:
                run_serial += 1
                run_id = 71_000_000 + run_serial
                runs_by_workflow.setdefault(workflow_id, []).append({
                    "id": run_id,
                    "name": workflow_name,
                    "head_branch": "golden-recording",
                    "head_sha": head_sha,
                    "path": workflow.get("path"),
                    "display_title": "Recorded pull request commit",
                    "run_number": run_serial,
                    "event": "pull_request",
                    "status": "completed" if completed else "in_progress",
                    "conclusion": ("failure" if failed else "success") if completed else None,
                    "workflow_id": workflow_id,
                    "created_at": created_at,
                    "updated_at": source_run.get("updated_at") or (
                        ends[-1] if ends else created_at),
                    "run_started_at": starts[0] if starts else created_at,
                    "run_attempt": 1,
                    "head_commit": {"id": head_sha, "timestamp": commit.get("created_at")},
                    "pull_requests": [],
                })
            copied_jobs_by_name: dict[str, list[dict[str, Any]]] = {}
            if copied_run:
                copied_fixture = destination / _fixture_name(
                    f"repos/{repository}/actions/runs/{run_id}/jobs?per_page=100")
                if copied_fixture.is_file():
                    for copied_job in load(copied_fixture).get("jobs") or []:
                        if isinstance(copied_job, dict):
                            copied_jobs_by_name.setdefault(
                                str(copied_job.get("name") or ""), []
                            ).append(copied_job)
            recorded_jobs: list[dict[str, Any]] = []
            for source_job in jobs:
                job_serial += 1
                copied_job_rows = copied_jobs_by_name.get(
                    str(source_job.get("name") or ""), [])
                copied_job = copied_job_rows.pop(0) if copied_job_rows else {}
                recorded_jobs.append({
                    "id": 72_000_000 + job_serial,
                    "run_id": run_id,
                    "name": source_job.get("name"),
                    "status": source_job.get("status"),
                    "conclusion": source_job.get("conclusion"),
                    "started_at": source_job.get("started_at"),
                    "completed_at": source_job.get("completed_at"),
                    "runner_name": copied_job.get("runner_name") or "golden-recording",
                    "steps": copied_job.get("steps") or [],
                })
            if not jobs_recorded:
                # Keep the run visible but omit its jobs endpoint. The replay
                # then treats the missing list as a failed/partial read instead
                # of silently improving the sample by dropping the run.
                if copied_run:
                    for filter_suffix in ("", "&filter=all"):
                        endpoint = (
                            f"repos/{repository}/actions/runs/{run_id}/jobs?per_page=100"
                            f"{filter_suffix}"
                        )
                        (destination / _fixture_name(endpoint)).unlink(missing_ok=True)
                continue
            for offset in range(0, max(1, len(recorded_jobs)), 100):
                page = 1 + offset // 100
                page_suffix = "" if page == 1 else f"&page={page}"
                payload = {
                    "total_count": len(recorded_jobs),
                    "jobs": recorded_jobs[offset:offset + 100],
                }
                _write_fixture(destination, [
                    f"repos/{repository}/actions/runs/{run_id}/jobs?per_page=100"
                    f"{filter_suffix}{page_suffix}"
                    for filter_suffix in ("", "&filter=all")
                ], payload)

    workflow_ids = {
        int(workflow.get("id") or 0) for workflow in workflows.values()
        if int(workflow.get("id") or 0)
    }
    for workflow_id in sorted(workflow_ids):
        runs = runs_by_workflow.get(workflow_id, [])
        runs.sort(key=lambda run: str(run.get("created_at") or ""), reverse=True)
        total = len(runs) + len(existing_heads.get(workflow_id, set()))
        first_payload = dict(existing_pages.get(workflow_id) or {})
        first_rows = list(first_payload.get("workflow_runs") or [])
        first_count = min(len(runs), max(0, 100 - len(first_rows)))
        first_payload["total_count"] = total
        first_payload["workflow_runs"] = first_rows + runs[:first_count]
        _write_fixture(destination, [
            f"repos/{repository}/actions/workflows/{workflow_id}/runs"
            f"?per_page=100{suffix}"
            for suffix in ("", "&event=pull_request")
        ], first_payload)
        remaining = runs[first_count:]
        for offset in range(0, len(remaining), 100):
            page = 2 + offset // 100
            payload = {"total_count": total,
                       "workflow_runs": remaining[offset:offset + 100]}
            _write_fixture(destination, [
                f"repos/{repository}/actions/workflows/{workflow_id}/runs"
                f"?per_page=100{suffix}&page={page}"
                for suffix in ("", "&event=pull_request")
            ], payload)
    return {"gate_order", "gate_p50", "gate_share", "sample"}


def _dynamic_replay_copy(recording: Path, destination: Path) -> set[str]:
    """Copy fixtures and alias the moving 30-day query to today's spelling."""
    source = recording / "api"
    destination.mkdir(parents=True)
    for path in source.iterdir():
        if path.suffix == ".gz":
            target = destination / path.name[:-3]
            with gzip.open(path, "rb") as compressed, target.open("wb") as plain:
                shutil.copyfileobj(compressed, plain)
        elif path.is_file():
            shutil.copy2(path, destination / path.name)
    stamp = re.compile(r"created_gte\d{4}-\d{2}-\d{2}T\d{2}_\d{2}_\d{2}Z")
    targets = [
        (datetime.now(timezone.utc) - timedelta(days=30) + timedelta(seconds=offset))
        .strftime("created_gte%Y-%m-%dT%H_%M_%SZ")
        for offset in range(-4, 5)
    ]
    for path in list(destination.iterdir()):
        if not path.is_file() or not stamp.search(path.name):
            continue
        for target in targets:
            alias = destination / stamp.sub(target, path.name)
            if not alias.exists():
                shutil.copy2(path, alias)
    return _synthesize_month_replay(recording, destination)


def restore_snapshot_names(checkout: Path) -> None:
    """Give ``<name>.golden`` snapshot manifests their real names back.

    record.py stores them renamed so Dependabot never proposes bumping a frozen
    third-party snapshot; the engine needs ``package.json`` and friends.
    """
    for stored in sorted(checkout.rglob("*.golden")):
        stored.rename(stored.with_name(stored.name.removesuffix(".golden")))


def replay(recording: Path, work: Path, *, repo_root: Path) -> tuple[dict[str, Any], str]:
    """Run scan, collect, render and the full verifier on one recording."""
    manifest = load(recording / "manifest.json")
    checkout = work / "checkout"
    shutil.copytree(recording / "checkout", checkout)
    restore_snapshot_names(checkout)
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": "golden-test",
        "GIT_AUTHOR_EMAIL": "golden-test@example.invalid",
        "GIT_COMMITTER_NAME": "golden-test",
        "GIT_COMMITTER_EMAIL": "golden-test@example.invalid",
    })
    commands = [
        ["git", "init", "-q"],
        ["git", "symbolic-ref", "HEAD", "refs/heads/main"],
        ["git", "remote", "add", "origin", str(manifest["origin"])],
        ["git", "add", ".github"],
        ["git", "commit", "-q", "-m", "golden snapshot"],
    ]
    for command in commands:
        result = subprocess.run(command, cwd=checkout, env=env, text=True, capture_output=True)
        if result.returncode:
            raise RuntimeError(f"{' '.join(command[:2])} failed: {result.stderr}")
    fixtures = work / "api"
    shared_dimensions = _dynamic_replay_copy(recording, fixtures)
    env["CI_SPEEDUP_GH_FIXTURES"] = str(fixtures)
    env.pop("CI_SPEEDUP_GH_RECORD", None)
    skill = repo_root / "skills" / "ci-optimiser" / "ci-speedup"
    scripts = skill / "scripts"
    skill_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_root, text=True,
        capture_output=True, check=True,
    ).stdout.strip()
    findings_path = work / "findings.json"
    report_path = work / "report.md"
    run = subprocess.run([
        sys.executable, str(scripts / "run.py"), "--root", str(checkout),
        "--out", str(findings_path), "--repo", str(manifest["repository"]),
        "--commit-sha", str(manifest["commit"]), "--skill-commit-sha", skill_commit,
    ], env=env, text=True, capture_output=True, timeout=300)
    if run.returncode:
        raise RuntimeError(f"run.py failed:\n{run.stdout}\n{run.stderr}")
    findings = load(findings_path)
    findings["_golden_comparison_independence"] = {
        name: False for name in sorted(shared_dimensions)
    }
    render = subprocess.run([
        sys.executable, str(scripts / "blocking_path.py"),
        "--in", str(findings_path), "--out", str(report_path),
    ], env=env, text=True, capture_output=True, timeout=120)
    if render.returncode:
        raise RuntimeError(f"render failed:\n{render.stdout}\n{render.stderr}")
    verify = subprocess.run([
        sys.executable, str(skill / "tests" / "verify_report.py"),
        "--report", str(report_path), "--findings", str(findings_path),
    ], env=env, text=True, capture_output=True, timeout=120)
    if verify.returncode:
        failed = [
            line.removeprefix("FAIL  ").strip()
            for line in verify.stdout.splitlines()
            if line.startswith("FAIL  ")
        ]
        findings["_golden_verifier_failures"] = failed or ["unknown verifier failure"]
    return findings, report_path.read_text(encoding="utf-8")
