#!/usr/bin/env python3
"""Run a read-only CI audit. Stdout is private evidence JSON, never a merge verdict."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

import analyze_gh
from audit_experiments import compare
from audit_findings import engine_rows, merge
from audit_research import MANIFEST, research
from audit_scorecard import capacity, scorecard
from audit_signals import measured_signals, non_github, required_paths
from capacity_model import unique_object
from discover_repo import discover, provider_for, read_text, root_ci_config
from plan_shards import load_json

BUNDLE = Path(__file__).resolve().parents[1]


def execute(tasks, workers):
    def timed(call):
        started = time.monotonic()
        try:
            payload = call()
            return {"status": "ok", "seconds": time.monotonic() - started, "value": payload}
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
            return {"status": "failed", "seconds": time.monotonic() - started, "reason": str(exc)}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {name: pool.submit(timed, task) for name, task in tasks.items()}
        return {name: future.result() for name, future in futures.items()}


def invoke(script, args, scratch, timeout, accepted=(0,)):
    # Keep sibling engine modules isolated. They have colliding module names.
    command = [sys.executable, str(script), *map(str, args)]
    if os.name == "nt":
        with subprocess.Popen(command, cwd=scratch, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], check=True,
                               capture_output=True)
                raise
            result = subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
    else:
        supervisor = BUNDLE / "scripts" / "run_budget.py"
        result = subprocess.run([sys.executable, str(supervisor), "--seconds", str(timeout),
                                 "--label", script.name, "--", *command], cwd=scratch, capture_output=True)
    if result.returncode not in accepted:
        raise ValueError(f"{script.name} exit {result.returncode}: {result.stderr[-500:].decode(errors='replace')}")
    return result.stdout


def engine(name, root, repo, scratch, timeout):
    output = scratch / (name + ".json")
    directory = BUNDLE / name / "scripts"
    if name == "ci-score":
        invoke(directory / "collect_config.py", ["--repo", root, "--out", output], scratch, timeout)
    elif repo:
        args = ["--root", root, "--repo", repo, "--out", output]
        invoke(directory / "run.py", args, scratch, timeout)
    elif name == "ci-speedup":
        invoke(directory / "scan.py", ["--root", root, "--out", output], scratch, timeout)
    else:
        data = invoke(directory / "scan.py", ["--root", root, "--gh-impostor", "off"], scratch, timeout)
        output.write_bytes(data)
    doc = json.loads(output.read_bytes())
    gaps = []
    if doc.get("scan_incomplete"):
        gaps.append("workflow scan incomplete")
    if doc.get("ci_score", {}).get("refusal"):
        gaps.append("score refused")
    sources = doc.get("data_sources", {})
    if name == "ci-speedup" and (not repo or sources.get("gh_available") is not True):
        gaps.append("speed history unavailable")
    if name == "ci-secure" and not repo:
        gaps.append("provider-backed security checks unverified")
    details = {}
    if name == "ci-secure":
        for field in ("coverage_notes", "dropped_matches"):
            details[field] = doc.get(field, [])
            if details[field]:
                gaps.append(f"{field}: {len(details[field])} security coverage gaps")
    if name == "ci-speedup":
        details["advisories"] = [f for f in doc["findings"] if f.get("advisory")]
    return {**details, "rows": list(engine_rows(name, doc)) if not doc.get("ci_score", {}).get("refusal") else [],
            "gaps": gaps, "data_sources": sources, "commit_sha": doc.get("commit_sha"),
            "score": {k: v for k, v in doc.get("ci_score", {}).items() if k != "checks"},
            "provider_checks": doc.get("gh_checks")}


def configuration(inventory, sources, root, required, timeout=600):
    rows, gaps, triggers, locations = [], [], {}, {}
    documents = []
    for path in inventory["found"]["ci"]:
        provider = provider_for(path)
        if not root_ci_config(path, provider):
            continue
        source = sources[path] if path in sources else read_text(root / path, root)
        if source is None:
            gaps.append(f"{path}: unreadable")
            continue
        if provider == "jenkins":
            rows.extend(non_github(provider, path, None, source))
        elif provider in {"github_actions", "gitlab_ci", "circleci", "buildkite", "azure_pipelines"}:
            documents.append((path, provider, source))
        else:
            gaps.append(f"{path}: inventory only")
    if documents:
        helper = BUNDLE / "shared" / "inspect_audit_yaml.py"
        try:
            response = subprocess.run([sys.executable, str(helper)], cwd=helper.parent,
                input=json.dumps({"documents": documents, "required": required}).encode(),
                capture_output=True, check=True, timeout=timeout)
            reports = response.stdout.splitlines()
            if len(reports) != len(documents):
                raise ValueError("incomplete YAML inspection")
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            reason = type(exc).__name__
            if isinstance(exc, subprocess.CalledProcessError) and b"PyYAML is required" in (exc.stderr or b""):
                reason = "engine requires PyYAML"
            gaps.extend(f"{path}: YAML inspection unavailable ({reason})"
                        for path, _, _ in documents)
        else:
            for (path, _, _), line in zip(documents, reports):
                try:
                    report = json.loads(line, object_pairs_hook=unique_object)
                except ValueError:
                    gaps.append(f"{path}: invalid or duplicate JSON evidence keys")
                    continue
                if "error" in report:
                    gaps.append(f"{path}: {report['error']}")
                    continue
                rows.extend((tuple(key), data) for key, data in report["rows"])
                if report["trigger"] is not None:
                    triggers[path] = report["trigger"]
                    locations[path] = report["locations"]
    return {"rows": rows, "gaps": gaps, "triggers": triggers, "locations": locations}


def history(repo, limit, scratch, timeout):
    snapshot = scratch / "history"
    scripts = BUNDLE / "scripts"
    invoke(scripts / "collect_gh.py", ["--repo", repo, "--limit", limit, "--include-incomplete",
                                       "--out", snapshot], scratch, timeout, accepted=(0, 3))
    runs, jobs, meta, required = analyze_gh.load(snapshot)
    report = analyze_gh.analyze(runs, jobs, meta, required)
    observations = []
    for run in analyze_gh.dedupe_runs(runs):
        rid, attempt = run["id"], analyze_gh.attempt_number(run)
        if not attempt or not run.get("head_sha") or run.get("_identity_conflict"):
            continue
        legs = []
        for job in jobs.get(rid, []):
            if analyze_gh.attempt_number(job) != attempt:
                continue
            phase = analyze_gh.phase_observation(run, job)
            start, end = (analyze_gh.ts(job.get(key)) for key in ("started_at", "completed_at"))
            legs.append({"name": job.get("name"), "start_s": start.timestamp() if start else None,
                         "end_s": end.timestamp() if end else None, "queue_s": phase.get("waiting_s"),
                         "setup_s": phase.get("setup_s"), "execution_s": phase.get("running_s"),
                         "classification": phase["classification"]})
        observations.append({"run_id": rid, "attempt": attempt, "revision": run["head_sha"],
            "event": run.get("event") or "unknown", "workflow": run.get("path") or analyze_gh.workflow_identity(run),
            "platform": "unknown", "version": "unknown", "configuration": "unknown",
            "result": run.get("conclusion"), "observed_at": run.get("updated_at"),
            "jobs_complete": rid in jobs and all(analyze_gh.attempt_number(j) for j in jobs[rid]),
            "jobs": legs})
    return {**report, "observations": observations}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--repo", help="Authorized owner/repo for provider reads. Omit for local engines.")
    p.add_argument("--limit", type=int, default=150)
    p.add_argument("--workers", type=int, choices=range(1, 9), default=6)
    p.add_argument("--timeout", type=int, default=600)
    p.add_argument("--evidence", type=Path, help="Reviewed ci-audit-input/1 JSON")
    p.add_argument("--observations", type=Path, action="append", default=[],
                   help="Additional ci-audit-input/1 trial file (repeatable)")
    p.add_argument("--cache", type=Path, help="Private research cache outside the target")
    p.add_argument("--research-helper", type=Path, help="Trusted host executable outside target: category -> JSON")
    p.add_argument("--category", action="append", choices=list(json.loads(MANIFEST.read_text())))
    p.add_argument("--refresh", action="store_true")
    args = p.parse_args(argv)
    root = args.root.resolve()
    if not root.is_dir() or args.timeout < 1 or not 1 <= args.limit <= 1000:
        p.error("invalid root, timeout or limit")
    if args.repo and not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repo):
        p.error("expected owner/repo")
    for path in (args.cache, args.research_helper, Path(tempfile.gettempdir())):
        if path and path.resolve().is_relative_to(root):
            p.error("cache, helper and scratch space must be outside the target")
    try:
        evidence = load_json(args.evidence) if args.evidence else {"schema": "ci-audit-input/1"}
        if evidence.get("schema") != "ci-audit-input/1":
            p.error("expected ci-audit-input/1")
        runs = list(evidence.get("runs", []))
        for path in args.observations:
            trial = load_json(path)
            if trial.get("schema") != "ci-audit-input/1" or not isinstance(trial.get("runs"), list):
                p.error("expected ci-audit-input/1 trial observations")
            runs.extend(trial["runs"])
        cards = scorecard(runs)
        experiment = compare(evidence["experiment"], runs) if "experiment" in evidence else None
        limits_spec = dict(evidence.get("capacity", {}))
        if experiment and limits_spec and "test_parallelism_target" in experiment:
            limits_spec["test_parallelism_target"] = experiment["test_parallelism_target"]
        limits = capacity(limits_spec) if limits_spec else None
        rows = list(measured_signals(runs))
    except (KeyError, ValueError, OSError, TypeError, AttributeError) as exc:
        p.error(f"invalid evidence: {exc}")
    sources = {}
    inventory = discover(root, workflow_sources=sources)
    categories = args.category
    if categories is None:
        categories = ["github.actions.concurrency_semantics", "github.actions.runner_limits",
                      "github.actions.pricing", "github.actions.releases"] if sources else []
        if any("xdist" in (source or "") or "--dist worksteal" in (source or "") for source in sources.values()):
            categories.append("pytest_xdist.stable_version")
    with tempfile.TemporaryDirectory(prefix="ci-audit-") as directory:
        scratch = Path(directory)
        def fetch(key):
            result = subprocess.run([str(args.research_helper.resolve()), key], cwd=scratch,
                                    capture_output=True, check=True, timeout=args.timeout)
            return json.loads(result.stdout)
        tasks = {"research": lambda: research(categories, args.cache, fetch if args.research_helper else None,
                                              force=args.refresh)}
        if sources:
            for name in ("ci-speedup", "ci-secure", "ci-score"):
                tasks[name] = lambda name=name: engine(name, root, args.repo, scratch, args.timeout)
            if args.repo:
                tasks["history"] = lambda: history(args.repo, args.limit, scratch, args.timeout)
        tasks["configuration"] = lambda: configuration(inventory, sources, root, evidence.get("required_checks", []), args.timeout)
        results = execute(tasks, args.workers)
    reviewed_providers = {run.get("provider", "github_actions") for run in runs}
    gaps = [entry["provider"] + ": run telemetry unavailable"
            for entry in inventory["validation_topology"]["providers"]
            if entry["root_configs"] and entry["provider"] != "github_actions"
            and entry["provider"] not in reviewed_providers]
    live = results.get("history", {}).get("value", {})
    triggers = results.get("configuration", {}).get("value", {}).pop("triggers", {})
    locations = results.get("configuration", {}).get("value", {}).pop("locations", {})
    required = live.get("required_checks")
    if isinstance(required, list):
        for path, trigger in triggers.items():
            rows.extend(required_paths(path, trigger, required))
    elif sources and "required_checks" not in evidence:
        gaps.append("required-check settings unverified")
    live_runs = live.pop("observations", [])
    if not runs:
        runs = live_runs
        cards = scorecard(runs)
    for name, result in results.items():
        if result["status"] == "failed":
            gaps.append(name + ": " + result["reason"])
            continue
        value = result["value"]
        if name == "research":
            gaps.extend(key + ": " + record["status"] for key, record in value.items()
                        if record["status"] not in ("cached", "refreshed"))
        elif name == "history":
            if (value.get("data_gaps") or value.get("sample", {}).get("collect_errors") or
                    not all(value.get("collection_completeness", {}).values())):
                gaps.append("history: partial collection")
        else:
            rows.extend(value.pop("rows"))
            gaps.extend(name + ": " + detail for detail in value["gaps"])
    if inventory["truncated"] or inventory["validation_topology"]["inventory"]["coverage"] == "partial":
        gaps.append("repository inventory incomplete")
    report = {"schema": "ci-parallel-audit/1", "inventory": inventory, "tasks": results,
              "gaps": gaps, "findings": merge(rows, locations), "capacity": limits, "scorecard": cards,
              "experiment": experiment, "run_observations": runs, "status": "partial" if gaps else "complete"}
    print(json.dumps(report, indent=2, allow_nan=False))
    return int(any(result["status"] == "failed" for result in results.values()))


if __name__ == "__main__":
    raise SystemExit(main())
