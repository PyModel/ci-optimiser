"""CI splits the suite into parts (`--shard K/N`, root conftest.py, planned by
skills/ci-optimiser/scripts/shard_assignment.py). Splitting may only change WHERE
and WHEN a test runs, never WHETHER it runs: every test must land in exactly one
part, whatever the weights say, and every worker must compute the same split and
order. A part imports only the files it runs."""
import importlib.util
import json
from collections import Counter, defaultdict
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("_root_conftest", _ROOT / "conftest.py")
_conftest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_conftest)
import shard_assignment  # noqa: E402  (on sys.path once the root conftest has loaded)
from xdist.scheduler.worksteal import WorkStealingScheduling  # noqa: E402

_FILES = [f"tests/test_{i:03d}.py" for i in range(50)]
_WEIGHTS = {f: float((i * 7) % 13 + 1) for i, f in enumerate(_FILES[:40])}  # 10 unknown


@pytest.mark.parametrize("n", [1, 2, 3, 5])
def test_every_file_lands_in_exactly_one_part(n):
    assignment = shard_assignment.assign_shards(_FILES, _WEIGHTS, n)
    assert set(assignment) == set(_FILES)
    assert set(assignment.values()) <= set(range(1, n + 1))
    parts = [{f for f, k in assignment.items() if k == part} for part in range(1, n + 1)]
    assert sum(len(p) for p in parts) == len(_FILES)
    assert set().union(*parts) == set(_FILES)


def test_split_does_not_depend_on_arrival_order():
    """xdist workers each collect the suite; they must all keep the same part."""
    forward = shard_assignment.assign_shards(_FILES, _WEIGHTS, 2)
    backward = shard_assignment.assign_shards(list(reversed(_FILES)), _WEIGHTS, 2)
    assert forward == backward


def _part(plan, nodeid):
    return plan.part_of_unit[plan.unit_of(nodeid)]


def test_a_heavy_file_is_split_and_every_test_still_runs_once():
    nodeids = [f"heavy.py::t{i}" for i in range(40)] + ["light.py::a", "light.py::b"]
    weights = {"heavy.py": 90.0, "light.py": 10.0}
    plan = shard_assignment.plan_shards(["heavy.py", "light.py"], weights, 3)
    assert plan.unit_of("light.py::a") == plan.unit_of("light.py::b") == "light.py"
    assert len({plan.unit_of(n) for n in nodeids if n.startswith("heavy")}) > 1
    assert len({_part(plan, n) for n in nodeids if n.startswith("heavy")}) > 1
    for nodeid in nodeids:
        assert _part(plan, nodeid) in plan.parts_of_file(nodeid.split("::")[0])


def test_measured_slow_cases_in_one_file_land_on_different_parts():
    weights = {"heavy.py": 120.0, "light.py": 15.0,
               "heavy.py::t0": 50.0, "heavy.py::t2": 40.0}
    plan = shard_assignment.plan_shards(["heavy.py", "light.py"], weights, 3)
    assert plan.unit_of("heavy.py::t0") == "heavy.py::t0"
    assert _part(plan, "heavy.py::t0") != _part(plan, "heavy.py::t2")
    assert sum(plan.load) == pytest.approx(135.0)
    assert plan.unit_of("heavy.py::t1").startswith("heavy.py::#")
    assert shard_assignment.plan_shards(["light.py", "heavy.py"], weights, 3) == plan


def test_an_unmeasured_heavy_file_splits_into_chunks_no_heavier_than_half_a_share():
    weights = {"heavy.py": 70.0, "light.py": 10.0}
    plan = shard_assignment.plan_shards(["heavy.py", "light.py"], weights, 4)
    assert plan.split["heavy.py"] == (frozenset(), 7)  # half share = 80 / 4 / 2
    assert plan.parts_of_file("heavy.py") == {1, 2, 3, 4}
    assert sum(plan.load) == pytest.approx(80.0)


def test_files_missing_from_the_weights_still_run():
    assignment = shard_assignment.assign_shards(["tests/test_new.py"], {}, 2)
    assert assignment == {"tests/test_new.py": 1}
    old = {f"tests/test_old{i}.py": 1.0 for i in range(4)}
    plan = shard_assignment.plan_shards(old, old, 2)
    assert plan.unit_of("tests/test_new.py::t") is None
    assert plan.parts_of_file("tests/test_new.py") is None
    placed = plan.place(["tests/test_new.py", "tests/test_newer.py"])
    assert placed == {"tests/test_new.py": 1, "tests/test_newer.py": 2}
    assert plan.place(["tests/test_newer.py", "tests/test_new.py"]) == placed


def _write_files(root, tests_by_file):
    for file in tests_by_file:
        (root / file).parent.mkdir(parents=True, exist_ok=True)
        (root / file).write_text("", encoding="utf-8")


def test_each_part_imports_only_its_files_and_runs_every_test_once(tmp_path, monkeypatch):
    """The hooks together: ignored files are never imported, and the tests of the
    files a part does import run there or in exactly one other importing part."""
    tests = {f"tests/test_{i:02d}.py": [f"tests/test_{i:02d}.py::t{j}" for j in range(3)]
             for i in range(12)}
    tests["tests/test_heavy.py"] = [f"tests/test_heavy.py::t{j}" for j in range(30)]
    tests["tests/test_new.py"] = ["tests/test_new.py::t0", "tests/test_new.py::t1"]
    weights = {file: float(i + 1) for i, file in enumerate(sorted(tests)[:12])}
    weights.update({"tests/test_heavy.py": 60.0, "tests/test_heavy.py::t3": 20.0,
                    "tests/test_gone.py": 30.0})  # deleted since the last refresh
    _write_files(tmp_path, tests)
    (tmp_path / "weights.json").write_text(json.dumps(weights), encoding="utf-8")
    monkeypatch.setattr(_conftest, "_SHARD_WEIGHTS", tmp_path / "weights.json")
    n, ran, imported = 3, Counter(), defaultdict(set)
    for k in range(1, n + 1):
        config = SimpleNamespace(
            getoption=lambda name, default=None, value=f"{k}/{n}": value if name == "--shard" else default,
            rootpath=tmp_path, hook=SimpleNamespace(pytest_deselected=lambda items: None))
        assert _conftest.pytest_ignore_collect(tmp_path / "tests", config) is None
        verdicts = {file: _conftest.pytest_ignore_collect(tmp_path / file, config) for file in tests}
        assert set(verdicts.values()) <= {True, None}
        collected = [file for file, ignored in verdicts.items() if ignored is None]
        for file in collected:
            imported[file].add(k)
        items = [SimpleNamespace(nodeid=nodeid) for file in collected for nodeid in tests[file]]
        _conftest.pytest_collection_modifyitems(config, items)
        ran.update(item.nodeid for item in items)
        assert config._shard_plan[1].parts_of_file("tests/test_gone.py") is None
    assert ran == Counter(nodeid for nodeids in tests.values() for nodeid in nodeids)
    assert all(len(imported[file]) == 1 for file in sorted(tests)[:12])
    assert len(imported["tests/test_heavy.py"]) > 1
    assert imported["tests/test_new.py"] == {1, 2, 3}


class _Worker:
    def __init__(self, index):
        self.gateway = SimpleNamespace(id=f"gw{index}")
        self.shutting_down = False
        self.first_block = None

    def send_runtest_some(self, indices):
        if self.first_block is None:
            self.first_block = list(indices)


def _worksteal_blocks(order, workers):
    """The block each worker gets first from pytest-xdist's own worksteal scheduler."""
    scheduler = WorkStealingScheduling(SimpleNamespace(getvalue=lambda name: [f"{workers}*popen"]))
    nodes = [_Worker(index) for index in range(workers)]
    for node in nodes:
        scheduler.add_node(node)
    for node in nodes:
        scheduler.add_node_collection(node, order)
    scheduler.schedule()
    return [[order[index] for index in node.first_block] for node in nodes]


def test_measured_slow_cases_head_separate_worksteal_blocks():
    tests = [f"a.py::t{i}" for i in range(20)] + [f"slow.py::s{i}" for i in range(3)]
    weights = {"a.py": 2.0, "slow.py": 65.0,
               "slow.py::s0": 40.0, "slow.py::s1": 20.0, "slow.py::s2": 5.0}
    # Collection order: all three end the last block and run one after another.
    assert _worksteal_blocks(tests, 4)[-1][-3:] == ["slow.py::s0", "slow.py::s1", "slow.py::s2"]
    order = [tests[position] for position in shard_assignment.worker_order(tests, weights, 4)]
    assert sorted(order) == sorted(tests)
    assert [block[0] for block in _worksteal_blocks(order, 4)] == [
        "slow.py::s0", "slow.py::s1", "slow.py::s2", "a.py::t14"]


def test_more_slow_cases_than_workers_go_longest_first_to_the_lightest_worker():
    tests = [f"t.py::c{i}" for i in range(10)]
    weights = {f"t.py::c{i}": float(w) for i, w in enumerate([1, 9, 2, 10, 3, 8])}
    order = [tests[position] for position in shard_assignment.worker_order(tests, weights, 2)]
    assert order == ["t.py::c3", "t.py::c4", "t.py::c2", "t.py::c0", "t.py::c6",
                     "t.py::c1", "t.py::c5", "t.py::c7", "t.py::c8", "t.py::c9"]
    assert shard_assignment.worker_order([], weights, 4) == []
    assert shard_assignment.worker_order(tests[:2], weights, 4) == [1, 0]


def test_without_a_shard_nothing_is_ignored_or_deselected(tmp_path):
    config = SimpleNamespace(getoption=lambda name, default=None: default, rootpath=tmp_path)
    assert _conftest.pytest_ignore_collect(tmp_path / "tests/test_a.py", config) is None
    items = [SimpleNamespace(nodeid="tests/test_a.py::t")]
    _conftest.pytest_collection_modifyitems(config, items)
    assert [item.nodeid for item in items] == ["tests/test_a.py::t"]


def test_parts_are_balanced_by_weight():
    weights = {"a.py": 10.0, "b.py": 6.0, "c.py": 4.0}
    assignment = shard_assignment.assign_shards(weights, weights, 2)
    load = {1: 0.0, 2: 0.0}
    for f, part in assignment.items():
        load[part] += weights[f]
    assert load == {1: 10.0, 2: 10.0}


def test_committed_weights_cover_real_test_files():
    """A weights file keyed by paths that no longer exist balances nothing."""
    weights = json.loads((_ROOT / ".github" / "shard_weights.json").read_text("utf-8"))
    assert weights, ".github/shard_weights.json is empty"
    files = {key.split("::", 1)[0] for key in weights}
    assert files <= weights.keys(), "every timed case must have a file total"
    present = [f for f in files if (_ROOT / f).is_file()]
    assert len(present) >= 0.9 * len(files), (
        "most entries in .github/shard_weights.json name files that no longer exist; "
        "refresh it (see the sharding note in conftest.py)")


def test_stored_weights_include_file_totals_and_slow_cases(tmp_path, monkeypatch):
    monkeypatch.setattr(_conftest, "_measured_test_seconds", defaultdict(float))
    for nodeid, seconds in (("test_a.py::slow", 1.3), ("test_a.py::slow", 0.2),
                            ("test_a.py::fast", 0.3), ("test_b.py::fast", 0.2)):
        _conftest.pytest_runtest_logreport(SimpleNamespace(nodeid=nodeid, duration=seconds))
    path = tmp_path / "weights.json"
    config = SimpleNamespace(getoption=lambda *args, **kwargs: str(path))
    _conftest.pytest_unconfigure(config)
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "test_a.py": 1.8, "test_a.py::slow": 1.5, "test_b.py": 0.2,
    }


@pytest.mark.parametrize("value", ["1/2", "2/2", "1/1", "3/5"])
def test_valid_shard_values_parse(value):
    k, n = _conftest.parse_shard(value)
    assert f"{k}/{n}" == value


@pytest.mark.parametrize("value", ["0/2", "3/2", "1/0", "2", "a/b", "1/2/3", ""])
def test_invalid_shard_values_are_rejected(value):
    with pytest.raises(pytest.UsageError):
        _conftest.parse_shard(value)
