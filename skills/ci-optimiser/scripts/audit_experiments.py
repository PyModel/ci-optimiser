"""Compare measured topologies within one explicitly selected workflow cohort."""
from collections import defaultdict

from analyze_gh import pct
from audit_scorecard import metric
from plan_shards import number


def compare(policy, observations):
    baseline = policy["baseline"]
    widths = policy["matrix_widths"]
    variants = set(policy["variants"])
    if (baseline not in widths or not variants or
            any(type(v) is not int or v < 1 for v in widths.values())):
        raise ValueError("invalid baseline, variants or matrix widths")
    minimum = policy.get("min_runs", 20)
    ratio = policy.get("setup_multiple", 3)
    objective = policy.get("objective", "critical_path_s")
    if (type(minimum) is not int or minimum < 2 or not number(ratio) or
            objective not in {"critical_path_s", "total_runner_s"}):
        raise ValueError("invalid experiment objective or minimum")
    tolerance, flakes, org = (policy[k] for k in ("p95_tolerance_s", "flake_tolerance", "org_queue_tolerance_s"))
    if not all(number(v) for v in (tolerance, flakes, org)):
        raise ValueError("invalid experiment tolerance")
    trials = defaultdict(dict)
    for run in observations:
        if any(run[k] != policy[k] for k in ("event", "revision", "workflow")) or run["attempt"] != 1:
            continue
        config, variant = run["configuration"], run["platform"] + "/" + run["version"]
        if config in widths and variant in variants:
            trials[config, variant][run["run_id"]] = run
    required_tests = {
        variant: {t["id"] for r in trials[baseline, variant].values()
                  for t in r.get("tests", []) if t["result"] in {"pass", "fail"}}
        for variant in variants
    }
    metrics, gaps = {}, []
    for config in widths:
        legs = [trials[config, v] for v in sorted(variants)]
        if len(legs[0]) < minimum or any(set(leg) != set(legs[0]) for leg in legs):
            gaps.append(config + ": insufficient complete independent runs")
            continue
        runs = [runs_by_id[rid] for rid in legs[0] for runs_by_id in legs]
        if any(r.get("coverage_equivalent") is not True or r.get("failures_visible") is not True
               or r.get("jobs_complete") is not True for r in runs):
            gaps.append(config + ": unverified coverage, visibility or jobs")
            continue
        lost_tests = any(
            not required_tests[variant].issubset(
                t["id"] for t in run.get("tests", []) if t["result"] in {"pass", "fail"})
            for variant in variants for run in trials[config, variant].values()
        )
        wrong_width = any(
            sum(len(leg[rid].get("jobs", [])) for leg in legs) != widths[config] for rid in legs[0]
        )
        if lost_tests or wrong_width:
            gaps.append(config + ": required test missing, skipped or matrix width mismatch")
            continue
        data = defaultdict(list)
        for rid in legs[0]:
            rows = [leg[rid] for leg in legs]
            jobs = [j for r in rows for j in r.get("jobs", [])]
            # Critical path is the authoritative end-to-end observation. Never
            # substitute the duration of the last test or add parallel legs.
            data["critical_path_s"].append(metric([r.get("critical_path_s") for r in rows], max))
            data["org_queue_s"].append(metric([r.get("org_queue_s") for r in rows], max))
            data["slowest_shard_s"].append(metric([j.get("execution_s") for j in jobs], max))
            penalties = [j["queue_s"] + j["setup_s"] if number(j.get("queue_s")) and number(j.get("setup_s"))
                         else None for j in jobs]
            data["queue_setup_s"].append(metric(penalties, max))
            data["setup_s"].append(metric([j.get("setup_s") for j in jobs], max))
            times = [j["end_s"] - j["start_s"] if number(j.get("end_s")) and number(j.get("start_s"))
                     and j["end_s"] >= j["start_s"] else None for j in jobs]
            data["total_runner_s"].append(metric(times, sum))
        from_runs = [r.get("flake_rate") for r in runs]
        summary = {k: metric(v, lambda values: pct(values, 95)) for k, v in data.items()}
        summary["flake_rate"] = metric(from_runs, max) if all(number(v) and v <= 1 for v in from_runs) else None
        if any(v is None for v in summary.values()):
            gaps.append(config + ": missing timing or reliability evidence")
        else:
            metrics[config] = {**summary, "n": len(legs[0]),
                               "above_setup_heuristic": summary["slowest_shard_s"] > ratio * summary["setup_s"]}
    if gaps:
        return {"status": "hold", "gaps": gaps, "measurements": metrics}
    current = metrics[baseline]
    eligible = [baseline]
    for config, record in metrics.items():
        if (record["critical_path_s"] > current["critical_path_s"] + tolerance or
                record["org_queue_s"] > current["org_queue_s"] + org or
                record["flake_rate"] > current["flake_rate"] + flakes):
            continue
        if widths[config] > widths[baseline] and (
            current["slowest_shard_s"] - record["slowest_shard_s"] <=
                max(0, record["queue_setup_s"] - current["queue_setup_s"])):
            continue
        if record[objective] < current[objective]:
            eligible.append(config)
    winner = min(eligible, key=lambda c: metrics[c][objective])
    return {"status": "retain" if winner == baseline else "propose", "configuration": winner,
            "test_parallelism_target": widths[winner], "measurements": metrics}
