"""CI splits the suite into parts (`--shard K/N`, root conftest.py). Splitting may
only change WHERE a test runs, never WHETHER it runs: every file must land in
exactly one part, whatever the weights say, and every worker must compute the
same split."""
import importlib.util
import json
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("_root_conftest", _ROOT / "conftest.py")
_conftest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_conftest)

_FILES = [f"tests/test_{i:03d}.py" for i in range(50)]
_WEIGHTS = {f: float((i * 7) % 13 + 1) for i, f in enumerate(_FILES[:40])}  # 10 unknown


@pytest.mark.parametrize("n", [1, 2, 3, 5])
def test_every_file_lands_in_exactly_one_part(n):
    assignment = _conftest.assign_shards(_FILES, _WEIGHTS, n)
    assert set(assignment) == set(_FILES)
    assert set(assignment.values()) <= set(range(1, n + 1))
    parts = [{f for f, k in assignment.items() if k == part} for part in range(1, n + 1)]
    assert sum(len(p) for p in parts) == len(_FILES)
    assert set().union(*parts) == set(_FILES)


def test_split_does_not_depend_on_arrival_order():
    """xdist workers each collect the suite; they must all keep the same part."""
    forward = _conftest.assign_shards(_FILES, _WEIGHTS, 2)
    backward = _conftest.assign_shards(list(reversed(_FILES)), _WEIGHTS, 2)
    assert forward == backward


def test_a_heavy_file_is_split_and_every_test_still_runs_once():
    nodeids = [f"heavy.py::t{i}" for i in range(40)] + ["light.py::a", "light.py::b"]
    weights = {"heavy.py": 90.0, "light.py": 10.0}
    unit_of, unit_weight = _conftest.shard_units(nodeids, weights, 3)
    assert len({unit_of[n] for n in nodeids if n.startswith("heavy")}) > 1
    assert unit_of["light.py::a"] == unit_of["light.py::b"] == "light.py"
    assignment = _conftest.assign_shards(unit_of.values(), unit_weight, 3)
    parts = [[n for n in nodeids if assignment[unit_of[n]] == k] for k in (1, 2, 3)]
    assert sorted(sum(parts, [])) == sorted(nodeids)
    assert len({assignment[unit_of[n]] for n in nodeids if n.startswith("heavy")}) > 1


def test_measured_slow_cases_in_one_file_land_on_different_parts():
    nodeids = [f"heavy.py::t{i}" for i in range(12)] + ["light.py::test_light"]
    weights = {"heavy.py": 120.0, "light.py": 15.0,
               "heavy.py::t0": 50.0, "heavy.py::t2": 40.0}
    unit_of, unit_weight = _conftest.shard_units(nodeids, weights, 3)
    assignment = _conftest.assign_shards(unit_of.values(), unit_weight, 3)
    assert assignment[unit_of["heavy.py::t0"]] != assignment[unit_of["heavy.py::t2"]]
    assert unit_weight[unit_of["heavy.py::t0"]] == 50.0
    assert unit_weight[unit_of["heavy.py::t2"]] == 40.0
    assert sum(unit_weight.values()) == pytest.approx(135.0)
    assert set(unit_of) == set(nodeids)
    assert _conftest.shard_units(list(reversed(nodeids)), weights, 3) == (unit_of, unit_weight)


def test_files_missing_from_the_weights_still_run():
    assignment = _conftest.assign_shards(["tests/test_new.py"], {}, 2)
    assert assignment == {"tests/test_new.py": 1}


def test_parts_are_balanced_by_weight():
    weights = {"a.py": 10.0, "b.py": 6.0, "c.py": 4.0}
    assignment = _conftest.assign_shards(weights, weights, 2)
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
