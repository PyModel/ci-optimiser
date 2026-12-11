"""File and case LPT assignment shared by pytest and timing-weight evaluation."""
from dataclasses import dataclass
import math
import zlib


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


def _chunk(file: str, index: int) -> str:
    # A test name cannot start with "#", so a chunk never equals a real test id.
    return f"{file}::#{index}"


@dataclass(frozen=True)
class ShardPlan:
    """Where the tests of each weighted file run, fixed before collection."""
    part_of_unit: dict[str, int]
    split: dict[str, tuple[frozenset[str], int]]  # heavy file -> (measured cases, chunks)
    load: tuple[float, ...]
    default: float

    def unit_of(self, nodeid: str) -> str | None:
        """The unit that holds this test, or None when its file has no weight."""
        file = nodeid.split("::", 1)[0]
        if file in self.split:
            measured, chunks = self.split[file]
            if nodeid in measured:
                return nodeid
            return _chunk(file, zlib.crc32(nodeid.encode("utf-8")) % chunks)
        return file if file in self.part_of_unit else None

    def parts_of_file(self, file: str) -> frozenset[int] | None:
        """Every part that may run a test of this file, or None when it has no weight."""
        if file in self.split:
            measured, chunks = self.split[file]
            units = [*measured, *(_chunk(file, index) for index in range(chunks))]
            return frozenset(self.part_of_unit[unit] for unit in units)
        part = self.part_of_unit.get(file)
        return None if part is None else frozenset((part,))

    def place(self, files) -> dict[str, int]:
        """Parts for files with no weight, onto the planned load. Every part collects
        the same such files, so every part computes the same placement."""
        load = list(self.load)
        placed = {}
        for file in sorted(set(files)):
            part = min(range(len(load)), key=lambda i: (load[i], i))
            load[part] += self.default
            placed[file] = part + 1
        return placed

    def parts(self, nodeids) -> dict[str, int]:
        """The part of every test in one complete collection."""
        units = {nodeid: self.unit_of(nodeid) for nodeid in nodeids}
        unweighted = self.place(nodeid.split("::", 1)[0]
                                for nodeid, unit in units.items() if unit is None)
        return {nodeid: unweighted[nodeid.split("::", 1)[0]] if unit is None
                else self.part_of_unit[unit] for nodeid, unit in units.items()}


def plan_shards(files, weights: dict[str, float], n: int) -> ShardPlan:
    """Plan N parts for these test files from the weights alone."""
    file_weights = {key: weight for key, weight in weights.items() if "::" not in key}
    default = _median(file_weights)
    totals = {file: file_weights.get(file, default) for file in set(files)}
    half_share = math.fsum(totals.values()) / n / 2 if n > 1 else math.inf
    unit_weight: dict[str, float] = {}
    split: dict[str, tuple[frozenset[str], int]] = {}
    for file, total in totals.items():
        if total <= half_share:
            unit_weight[file] = total
            continue
        measured = {key: weight for key, weight in weights.items()
                    if "::" in key and key.split("::", 1)[0] == file}
        # Rounded or stale case timings may already exceed the old file total.
        rest = max(0.001, total - math.fsum(measured.values()))
        chunks = math.ceil(rest / half_share)
        unit_weight.update(measured)
        unit_weight.update(dict.fromkeys((_chunk(file, index) for index in range(chunks)), rest / chunks))
        split[file] = (frozenset(measured), chunks)
    part_of_unit = assign_shards(unit_weight, unit_weight, n)
    load = [0.0] * n
    for unit, part in part_of_unit.items():
        load[part - 1] += unit_weight[unit]
    return ShardPlan(part_of_unit, split, tuple(load), default)


def worker_order(nodeids, weights: dict[str, float], workers: int) -> list[int]:
    """Positions of one part's tests in run order: each worker starts its share of
    the measured slow cases first, longest-first onto the lightest worker.

    pytest-xdist's worksteal hands worker i the i-th contiguous block of the
    collection and steals only from the tail of a block, so the head of a block
    starts at once on its own worker. Collection order put the slowest replays at
    the end of one block, behind each other. Under any other scheduler the order
    is only a permutation: every test still runs once."""
    nodeids = list(nodeids)
    workers = max(1, min(workers, len(nodeids)))
    sizes, remaining = [], len(nodeids)
    for index in range(workers):
        sizes.append(remaining // (workers - index))
        remaining -= sizes[-1]
    slow = sorted((position for position, nodeid in enumerate(nodeids)
                   if "::" in nodeid and nodeid in weights),
                  key=lambda position: (-weights[nodeids[position]], position))
    heads: list[list[int]] = [[] for _ in range(workers)]
    load = [0.0] * workers
    for position in slow:
        block = min((index for index in range(workers) if len(heads[index]) < sizes[index]),
                    key=lambda index: (load[index], index))
        heads[block].append(position)
        load[block] += weights[nodeids[position]]
    placed = set(slow)
    rest = iter(position for position in range(len(nodeids)) if position not in placed)
    order = []
    for head, size in zip(heads, sizes):
        order.extend(head)
        order.extend(next(rest) for _ in range(size - len(head)))
    return order
