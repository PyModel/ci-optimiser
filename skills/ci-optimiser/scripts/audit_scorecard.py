"""Score comparable run attempts and budget jobs across all matrix axes."""
from collections import defaultdict
import statistics

from analyze_gh import pct
from plan_shards import number


def capacity(spec):
    fields = ("provider_concurrency_limit", "reserved_non_ci_capacity", "expected_parallel_workflows",
              "expected_simultaneous_prs", "test_parallelism_target", "versions")
    for field in fields:
        value = spec.get(field)
        if type(value) is not int or value < (0 if field in fields[1:3] else 1):
            raise ValueError(f"invalid capacity input: {field}")
    limit, reserved, other_slots, prs, target, versions = (spec[key] for key in fields)
    budget = max(0, limit - reserved - other_slots) // prs
    return {"test_parallelism_target": target, "organization_slot_budget": budget,
            "recommended_matrix_width": min(target, budget),
            "concurrent_shards_per_version": min(target, budget) // versions,
            "class": "inferred"}


def metric(values, function):
    return function(values) if values and all(number(v) for v in values) else None


def divide(n, d):
    return n / d if number(n) and number(d) and d else None


def occupancy(jobs):
    if not jobs:
        return None, None
    events = defaultdict(int)
    total = 0
    for job in jobs:
        start, end = job.get("start_s"), job.get("end_s")
        if not number(start) or not number(end) or end < start:
            return None, None
        events[start] += 1
        events[end] -= 1
        total += end - start
    active = peak = 0
    for t in sorted(events):
        active += events[t]
        peak = max(peak, active)
    return peak, total


def flakes(runs):
    by_test = defaultdict(list)
    for run in runs:
        for test in run.get("tests", []):
            if test["result"] in {"pass", "fail"}:
                by_test[test["id"], run["revision"]].append((run, test))
    records = []
    eligible = flipped = 0
    for (test_id, sha), values in sorted(by_test.items()):
        outcomes = [test["result"] for _, test in values]
        if len({(r["run_id"], r["attempt"]) for r, _ in values}) < 2:
            continue
        eligible += 1
        if len(set(outcomes)) == 1:
            continue
        flipped += 1
        dates = sorted(r["observed_at"] for r, test in values if test["result"] == "fail" and r.get("observed_at"))
        records.append({"id": test_id, "revision": sha, "failures": outcomes.count("fail"),
                        "observations": len(values), "incidence_rate": outcomes.count("fail") / len(values),
                        "owner": sorted({t["owner"] for _, t in values if t.get("owner")}) or None,
                        "first_occurrence": dates[0] if dates else None, "last_occurrence": dates[-1] if dates else None,
                        "environmental_correlations": sorted({t["environment"] for _, t in values
                                                             if t.get("environment")}) or None})
    return records, divide(flipped, eligible)


def score_group(runs):
    wall = [r.get("critical_path_s") for r in runs]
    jobs = [j for r in runs for j in r.get("jobs", [])]
    occupancy_by_run = [occupancy(r.get("jobs")) for r in runs]
    runner = metric([total for _, total in occupancy_by_run], sum)
    peaks, _ = occupancy(jobs)
    p50 = metric(wall, lambda v: pct(v, 50))
    p95 = metric(wall, lambda v: pct(v, 95))
    cache = [j.get("cache") for j in jobs if j.get("cache") != "not_applicable"]
    imbalance = []
    for r in runs:
        durations = [j.get("execution_s") for j in r.get("jobs", []) if j.get("shard") is not None]
        imbalance.append(divide(metric(durations, max), metric(durations, statistics.mean)))
    complete_jobs = all(r.get("jobs_complete") is True and r.get("jobs") for r in runs)
    return {"n": len(runs), "critical_path_p50": p50, "critical_path_p95": p95,
            "queue_p95": metric([j.get("queue_s") for j in jobs], lambda v: pct(v, 95)) if complete_jobs else None,
            "setup_p50": metric([j.get("setup_s") for j in jobs], lambda v: pct(v, 50)) if complete_jobs else None,
            "total_runner_seconds": runner if complete_jobs else None,
            "slot_peak": peaks if complete_jobs else None, "slot_time_integral": runner if complete_jobs else None,
            "max_shard_over_mean_shard": metric(imbalance, max) if complete_jobs else None,
            "p95_over_p50": divide(p95, p50),
            "superseded_compute_seconds": metric([r.get("superseded_compute_s") for r in runs], sum),
            "cache_hit_rate": (cache.count("hit") / len(cache) if complete_jobs and cache
                               and set(cache) <= {"hit", "miss"} else None),
            "failure_count": sum(r["result"] == "failure" for r in runs) if all(r["result"] for r in runs) else None,
            "cancellations": sum(r["result"] == "cancelled" for r in runs) if all(r["result"] for r in runs) else None}


def scorecard(runs):
    groups = defaultdict(list)
    reliability = defaultdict(list)
    seen = set()
    for r in runs:
        identity = (r.get("provider", "github_actions"), r["run_id"], r["attempt"], r["platform"], r["version"])
        if identity in seen:
            raise ValueError("duplicate run attempt and platform/version")
        seen.add(identity)
        if len({t["id"] for t in r.get("tests", [])}) != len(r.get("tests", [])):
            raise ValueError("duplicate test observation in attempt")
        key = tuple(r[k] for k in ("event", "workflow", "platform", "version", "configuration"))
        key += (r.get("provider", "github_actions"), r["revision"])
        reliability[key].append(r)
        groups[key + ("first" if r["attempt"] == 1 else "rerun",)].append(r)
    result = []
    for key, group in sorted(groups.items()):
        reversals, rate = flakes(reliability[key[:-1]])
        checks = [r.get("checks") for r in group]
        # Report peak clutter per attempt, avoiding double-counting checks across runs.
        duplicate = advisory = None
        if all(isinstance(rows, list) and all(c.get("same_result_id") for c in rows) for rows in checks):
            duplicate = max(sum(max(0, count - 1) for count in counts.values())
                            for counts in (check_counts(rows) for rows in checks))
        if all(isinstance(rows, list) and all(
                c.get("advisory") is False or c.get("required") is False or
                (c.get("advisory") is True and c.get("required") is True) for c in rows) for rows in checks):
            advisory = max(sum(c.get("advisory") is True and c.get("required") is True for c in rows)
                           for rows in checks)
        result.append({"cohort": list(key), **score_group(group), "duplicate_check_count": duplicate,
                       "advisory_required_count": advisory, "same_sha_flip_rate": rate, "flakes": reversals})
    return result


def check_counts(rows):
    counts = defaultdict(int)
    for row in rows:
        if row.get("same_result_id"):
            counts[row["same_result_id"]] += 1
    return counts
