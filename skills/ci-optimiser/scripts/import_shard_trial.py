#!/usr/bin/env python3
"""Join trusted trial artifacts to an authenticated Actions run and its complete jobs listing."""
import argparse
from collections import defaultdict
import json
from pathlib import Path

from analyze_gh import secs, ts
from plan_shards import load_json

WIDTH = {"16x4": 16, "8x4": 8, "4x4": 4, "4xauto": 4, "2x4": 2}
PYTHONS = ("3.10", "3.x")


def convert(run, jobs, artifacts, repository):
    reference = run["head_branch"]
    if (reference != repository["default_branch"] or not reference or
            run["repository"]["full_name"] != repository["full_name"] or
            (run.get("head_repository") or {}).get("full_name") != repository["full_name"]):
        raise ValueError("trial is not from the trusted repository default branch")
    if (run["event"] != "workflow_dispatch" or run["path"] != ".github/workflows/shard-experiment.yml"
            or run["run_attempt"] != 1 or run["status"] != "completed"):
        raise ValueError("not a completed first-attempt topology trial")
    names = {job["name"]: job for job in jobs}
    if len(names) != len(jobs):
        raise ValueError("duplicate provider job")
    by_version, remaining = defaultdict(dict), set(names)
    configs = set()
    for leg in artifacts:
        config = leg["configuration"]
        configs.add(config)
        platform, version = leg["variant"].split("/")
        i, count = leg["shard"], leg["shard_count"]
        if (platform != "ubuntu-latest" or version not in PYTHONS or WIDTH.get(config) != count or
                type(i) is not int or not 1 <= i <= count or
                leg["revision"] != run["head_sha"] or str(leg["run_id"]) != str(run["id"]) or
                leg["repository"] != run["repository"]["full_name"] or leg["attempt"] != run["run_attempt"]):
            raise ValueError("artifact identity mismatch")
        name = f"trial ({version}, {config}, {i})"
        if name not in remaining:
            raise ValueError("unexpected, missing or duplicate job")
        remaining.remove(name)
        job = names[name]
        if (job["run_id"] != run["id"] or job["run_attempt"] != run["run_attempt"] or
                job["head_sha"] != run["head_sha"]):
            raise ValueError("provider job identity mismatch")
        steps = {step["name"]: step for step in job["steps"]}
        work = steps.get("Run complete shard", {})
        def elapsed(row):
            return secs(row.get("started_at"), row.get("completed_at"))
        start, end = (ts(job.get(key)) for key in ("started_at", "completed_at"))
        metrics = {"name": name, "shard": i, "cache": leg.get("cache"),
                   "start_s": start.timestamp() if start else None, "end_s": end.timestamp() if end else None,
                   "queue_s": secs(job.get("created_at"), job.get("started_at")),
                   "checkout_s": elapsed(steps.get("Checkout repository", {})),
                   "install_s": elapsed(steps.get("Install test requirements", {})),
                   "setup_s": secs(job.get("started_at"), work.get("started_at")),
                   "execution_s": elapsed(work), "teardown_s": secs(work.get("completed_at"), job.get("completed_at")),
                   "collection_worker_max_s": leg.get("collection_worker_max_s"),
                   "execution_worker_s": leg.get("execution_worker_s"), "python_version": leg.get("python_version")}
        by_version[version][i] = (leg, metrics)
    if len(configs) != 1 or remaining or set(by_version) != set(PYTHONS):
        raise ValueError("incomplete or mixed trial")
    config = configs.pop()
    observations = []
    for version, legs in sorted(by_version.items()):
        if set(legs) != set(range(1, WIDTH[config] + 1)):
            raise ValueError("missing shard")
        tests, metrics = {}, []
        for leg, job in legs.values():
            metrics.append(job)
            for test, record in leg["tests"].items():
                if test in tests:
                    raise ValueError("duplicated test across shards")
                tests[test] = {"passed": "pass", "failed": "fail", "skipped": "skip"}[record["outcome"]]
        observations.append({"event": run["event"], "workflow": run["path"], "revision": run["head_sha"],
            "ref": reference, "attempt": 1, "run_id": run["id"], "observed_at": run["updated_at"],
            "configuration": config, "platform": "ubuntu-latest", "version": version,
            "result": run["conclusion"], "jobs_complete": True, "jobs": metrics,
            "tests": [{"id": t, "result": outcome} for t, outcome in sorted(tests.items())],
            "critical_path_s": None})
    return {"schema": "ci-audit-input/1", "runs": observations}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("run", "jobs", "artifacts", "repository"):
        p.add_argument("--" + key, type=Path, required=True)
    args = p.parse_args()
    try:
        pages = load_json(args.jobs)
        pages = pages if isinstance(pages, list) else [pages]
        jobs = [j for page in pages for j in page["jobs"]]
        if not pages or any(page["total_count"] != len(jobs) for page in pages):
            raise ValueError("incomplete provider jobs pages")
        print(json.dumps(convert(load_json(args.run), jobs,
              (load_json(f) for f in args.artifacts.rglob("trial.json")), load_json(args.repository)), allow_nan=False))
    except (ValueError, KeyError, TypeError, OSError) as exc:
        p.exit(2, f"trial import: {exc}\n")


if __name__ == "__main__":
    main()
