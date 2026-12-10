"""File and case LPT assignment shared by pytest and timing-weight evaluation."""
from collections import defaultdict
import math


def _median(weights: dict[str, float]) -> float:
    known = sorted(weights.values())
    return known[len(known) // 2] if known else 1.0


def assign_shards(units, weights: dict[str, float], n: int) -> dict[str, int]:
    """Map each unit (a file, or a chunk of one) to a part 1..n. Deterministic for
    a given set of units and weights, independent of the order they arrive in."""
    default = _median(weights)
    load = [0.0] * n
    assignment = {}
    for unit in sorted(set(units), key=lambda u: (-weights.get(u, default), u)):
        part = min(range(n), key=lambda i: (load[i], i))
        load[part] += weights.get(unit, default)
        assignment[unit] = part + 1
    return assignment


def shard_units(nodeids, weights: dict[str, float], n: int) -> tuple[dict[str, str], dict[str, float]]:
    """Return each test's scheduling unit and each unit's estimated duration."""
    by_file: defaultdict[str, list[str]] = defaultdict(list)
    for nodeid in nodeids:
        by_file[nodeid.split("::", 1)[0]].append(nodeid)
    default = _median({key: weight for key, weight in weights.items() if "::" not in key})
    file_weights = {file: weights.get(file, default) for file in by_file}
    half_share = math.fsum(file_weights.values()) / n / 2 if n > 1 else math.inf
    unit_of, unit_weight = {}, {}
    for file, tests in by_file.items():
        total = file_weights[file]
        if total <= half_share:
            unit_of.update(dict.fromkeys(tests, file))
            unit_weight[file] = total
            continue
        measured = {nodeid: weights[nodeid] for nodeid in tests if nodeid in weights}
        unknown = len(tests) - len(measured)
        # Rounded or stale case timings may already exceed the old file total.
        rest = max(0.001, total - math.fsum(measured.values())) / max(1, unknown)
        for nodeid in tests:
            unit_of[nodeid] = nodeid
            unit_weight[nodeid] = measured.get(nodeid, rest)
    return unit_of, unit_weight
