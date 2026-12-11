#!/usr/bin/env python3
"""Evaluate trusted timing artifacts against an independently collected test inventory."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import statistics

from plan_shards import load_json, number
from shard_assignment import plan_shards


def predicted_times(timings, weights, n):
    """Per-part test time under the split CI would plan from these weights."""
    files = {test.split("::", 1)[0] for test in timings}
    plan = plan_shards([key for key in weights if key in files], weights, n)
    parts = plan.parts(timings)
    times = [0.] * n
    for test, duration in timings.items():
        times[parts[test] - 1] += duration
    return times


def propose(policy, artifacts, committed):
    if policy.get("schema") != "ci-shard-refresh/1":
        raise ValueError("expected ci-shard-refresh/1")
    variants = policy["inventory"]
    if not variants or any(not ids or len(set(ids)) != len(ids) for ids in variants.values()):
        raise ValueError("empty or duplicate expected inventory")
    changed = set(policy["changed_tests"])
    if changed - {t for ids in variants.values() for t in ids}:
        raise ValueError("changed test absent from all inventories")
    n = policy["shards"]
    if type(n) is not int or not 1 <= n <= 256:
        raise ValueError("invalid shard count")
    if not isinstance(committed, dict) or not committed or not all(number(v) for v in committed.values()):
        raise ValueError("invalid committed weights")
    trusted = {str(run) for run in policy["trusted_successful_run_ids"]}
    groups = defaultdict(dict)
    for data in artifacts:
        key = str(data["run_id"])
        if (key not in trusted or data["revision"] != policy["revision"] or data["attempt"] != 1
                or data["repository"] != policy["repository"] or data["configuration"] != policy["configuration"]):
            raise ValueError("artifact does not match reviewed trusted cohort")
        if type(data.get("exit_code")) is not int or data["exit_code"] != 0:
            raise ValueError("unsuccessful or unknown shard exit status")
        variant = data["variant"]
        index, count = data["shard"], data["shard_count"]
        if (variant not in variants or type(index) is not int or type(count) is not int or count != n
                or not 1 <= index <= count or index in groups[key, variant]):
            raise ValueError("unexpected or duplicate shard")
        groups[key, variant][index] = data
    if len(trusted) < 20:
        return {"status": "hold", "reason": "fewer than 20 trusted independent runs"}
    samples, observed = defaultdict(lambda: defaultdict(list)), defaultdict(list)
    skipped = defaultdict(lambda: defaultdict(int))
    for run in sorted(trusted):
        for variant, ids in variants.items():
            legs = groups[run, variant]
            if len(legs) != n:
                raise ValueError("missing shard or platform/version")
            seen = set()
            for leg in legs.values():
                for test, record in leg["tests"].items():
                    if test in seen or not number(record["duration_s"]):
                        raise ValueError("duplicate test or invalid duration")
                    seen.add(test)
                    if record["outcome"] == "passed":
                        samples[variant][test].append(record["duration_s"])
                    elif record["outcome"] == "skipped":
                        skipped[variant][test] += 1
                    else:
                        raise ValueError("unexpected outcome in successful sample")
            if seen != set(ids):
                raise ValueError("test inventory changed")
            times = [leg.get("test_wall_s") for leg in legs.values()]
            if all(number(t) for t in times):
                observed[variant].append(max(times))
    combined = defaultdict(list)
    timings = {}
    for variant in variants:
        cases = samples[variant]
        relevant = changed.intersection(variants[variant])
        if relevant and len(relevant.intersection(cases)) / len(relevant) < .9:
            return {"status": "hold", "reason": "changed-test timing coverage below 90%", "variant": variant,
                    "skipped_observations": skipped}
        if set(cases) != set(variants[variant]):
            return {"status": "hold", "reason": "inventory includes tests with no passed timings",
                    "variant": variant, "skipped_observations": skipped}
        timings[variant] = {test: statistics.median(values) for test, values in cases.items()}
        for test, duration in timings[variant].items():
            combined[test].append(duration)
    candidate = {test: round(statistics.mean(values), 4) for test, values in combined.items()}
    totals = defaultdict(float)
    for test, duration in candidate.items():
        totals[test.split("::", 1)[0]] += duration
    candidate = {**{test: t for test, t in candidate.items() if t >= 1},
                 **{file: round(max(.1, t), 4) for file, t in totals.items()}}
    comparison = {}
    for variant, cases in timings.items():
        before = predicted_times(cases, committed, n)
        after = predicted_times(cases, candidate, n)
        gain = 1 - max(after) / max(before) if max(before) else 0
        comparison[variant] = {"current_shards_s": before, "candidate_shards_s": after,
                               "predicted_gain": gain, "observed_slowest_wall_s": observed[variant]}
    accepted = all(row["predicted_gain"] >= .05 for row in comparison.values())
    return {"status": "propose" if accepted else "hold", "comparison": comparison,
            "trusted_runs": len(trusted), "skipped_observations": skipped, "candidate": candidate if accepted else None}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--policy", type=Path, required=True)
    p.add_argument("--committed", type=Path, required=True)
    p.add_argument("--artifacts", type=Path, required=True, help="Directory of verified trial JSON artifacts")
    args = p.parse_args()
    try:
        result = propose(load_json(args.policy), (load_json(f) for f in args.artifacts.rglob("trial*.json")),
                         load_json(args.committed))
        print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        p.exit(2, f"timing refresh: {exc}\n")


if __name__ == "__main__":
    main()
