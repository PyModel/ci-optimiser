"""Repository-only pytest plumbing: a repo-state tripwire, CI sharding and the
maintainer tools' import paths. Test isolation lives in the bundle conftest.

Tripwire: record this repository's HEAD, branch and bareness before the first
test and compare after the last. Any test that mutates the real repository
fails the session loudly instead of leaving silent corruption. It is a narrow
backstop for the git-environment leak the bundle conftest prevents, not a
working-tree audit (the suite writes `__pycache__`). If git state cannot be
read, it says so on stderr instead of passing silently.
"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import importlib.util
import json
import subprocess
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parent

# Git isolation and the engines' import paths belong to the bundle's conftest. Run
# it here too, so repository-only suites that import the engines also work alone.
_bundle_spec = importlib.util.spec_from_file_location(
    "_ci_optimiser_bundle_conftest", _REPO_ROOT / "skills" / "ci-optimiser" / "conftest.py")
_bundle_spec.loader.exec_module(importlib.util.module_from_spec(_bundle_spec))

for _scripts in ("maintainers/ci-speedup/scripts", "maintainers/skills-registry-security/scripts"):
    _path = str(_REPO_ROOT / _scripts)
    if _path not in sys.path:
        sys.path.append(_path)

sys.path.append(str(_REPO_ROOT / "skills" / "ci-optimiser" / "scripts"))
from shard_assignment import ShardPlan, plan_shards, worker_order


def _guard_warn(msg: str) -> None:
    """Loud, non-fatal notice to stderr — used when the tripwire cannot do its
    job so 'guard inactive/inconclusive' is never mistaken for 'guard passed'."""
    print(f"REPO-STATE TRIPWIRE: {msg}", file=sys.stderr, flush=True)


def _repo_state() -> dict[str, str] | None:
    """(HEAD sha, symbolic branch, core.bare) of THIS repo — None outside git."""
    def probe(*args: str) -> str | None:
        try:
            r = subprocess.run(["git", "-C", str(_REPO_ROOT), *args],
                               capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout.strip() if r.returncode == 0 else None

    head = probe("rev-parse", "HEAD")
    if head is None:
        return None
    return {"head": head,
            "branch": probe("symbolic-ref", "-q", "HEAD") or "(detached)",
            "bare": probe("config", "core.bare") or "false"}


def pytest_sessionstart(session):
    state = _repo_state()
    session.config._repo_guard_state = state
    if state is None:
        # No baseline (git missing/timeout, or not a git repo) => nothing to
        # compare against at session end. Fail-open is unavoidable here, but it
        # must not be SILENT: announce that the tripwire is inactive for this run.
        _guard_warn(
            "INACTIVE — could not read this repo's git state at session start; "
            "repo corruption during this run will NOT be detected."
        )


def pytest_sessionfinish(session, exitstatus):
    before = getattr(session.config, "_repo_guard_state", None)
    if before is None:
        return  # already announced at session start; nothing to compare against
    after = _repo_state()
    if after is None:
        # Re-read failed at session end. That is INCONCLUSIVE (a transient git
        # hiccup), not proof of mutation — do not cry corruption. Say so loudly
        # instead of raising a misleading "a test mutated this repo" tripwire.
        _guard_warn(
            "INCONCLUSIVE — could not re-read this repo's git state at session "
            f"end (baseline was {before}); drift could not be verified."
        )
        return
    if after != before:
        raise pytest.UsageError(
            "REPO-STATE TRIPWIRE: a test mutated this repository's git state "
            f"during the run — before={before} after={after}. No test may touch "
            "the real repo (2026-07-30 incident: a fixture repo's git commands "
            "escaped via inherited GIT_DIR and rewrote the developer checkout). "
            "Find the test whose git subprocess is not confined to its tmp_path."
        )


# --- CI sharding -------------------------------------------------------------
# CI splits the suite into N parts that run on separate runners at the same time
# (`--shard K/N` in .github/workflows/ci.yml), balanced by each file's measured
# time in .github/shard_weights.json (longest-first, onto the lighter part).
#
# The plan comes from the weights alone, before collection, so a part imports only
# the files it runs. Importing every test file in each xdist worker and deselecting
# 7/8 of them took about half of each part's 60-second budget on hosted runners.
# Whole files stay together unless heavier than half a part's share. A heavy file
# splits into its measured slow cases plus equal chunks of its remaining time, each
# no heavier than half a share; an unmeasured case joins a chunk by a stable hash of
# its test id. (Hashing every case, slow ones included, once grouped the longest
# replays on one runner.) A heavy file is imported by each part holding one of its
# units. A file with no weight is imported by every part and placed after
# collection at the median file weight, so a new file runs before the next refresh.
# Weights never drop a test: every collected test lands in exactly one part
# (.github/tests/test_test_sharding.py pins this). Within a part, measured slow
# cases head the xdist workers' blocks so the longest replays start first.
# Refresh the weights with
# `python3 -m pytest -n 4 --store-shard-weights .github/shard_weights.json`.

_SHARD_WEIGHTS = _REPO_ROOT / ".github" / "shard_weights.json"


def pytest_addoption(parser):
    group = parser.getgroup("sharding")
    group.addoption("--shard", default=None, metavar="K/N",
                    help="run only part K of N (balanced by .github/shard_weights.json)")
    group.addoption("--store-shard-weights", default=None, metavar="PATH",
                    help="write measured file totals and slow test durations (seconds) to PATH as JSON")


def parse_shard(value: str) -> tuple[int, int]:
    try:
        k, n = (int(part) for part in value.split("/"))
    except ValueError:
        raise pytest.UsageError(f"--shard expects K/N, e.g. 1/2; got {value!r}") from None
    if n < 1 or not 1 <= k <= n:
        raise pytest.UsageError(f"--shard {value!r}: need 1 <= K <= N")
    return k, n


def _shard_plan(config) -> tuple[int, ShardPlan, dict[str, float]] | None:
    value = config.getoption("--shard")
    if not value:
        return None
    planned = getattr(config, "_shard_plan", None)
    if planned is None:
        k, n = parse_shard(value)
        try:
            weights = json.loads(_SHARD_WEIGHTS.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            weights = {}
        # A file deleted since the last refresh would only add phantom load.
        files = [key for key in weights if "::" not in key and (config.rootpath / key).is_file()]
        planned = config._shard_plan = (k, plan_shards(files, weights, n), weights)
    return planned


def pytest_ignore_collect(collection_path, config):
    """Leave a weighted test file unimported when this part runs none of its tests."""
    planned = _shard_plan(config)
    if planned is None:
        return None
    k, plan, _weights = planned
    try:
        file = collection_path.relative_to(config.rootpath).as_posix()
    except ValueError:
        return None
    parts = plan.parts_of_file(file)
    # None, not False: False would stop pytest's own ignore rules for this path.
    return True if parts is not None and k not in parts else None


def pytest_collection_modifyitems(config, items):
    planned = _shard_plan(config)
    if planned is None:
        return
    k, plan, weights = planned
    parts = plan.parts(item.nodeid for item in items)
    keep = [i for i in items if parts[i.nodeid] == k]
    drop = [i for i in items if parts[i.nodeid] != k]
    if drop:
        config.hook.pytest_deselected(items=drop)
    # Every xdist worker computes the same order, as worksteal requires.
    workers = getattr(config, "workerinput", {}).get("workercount", 1)
    order = worker_order([item.nodeid for item in keep], weights, workers)
    items[:] = [keep[position] for position in order]


_measured_test_seconds: defaultdict[str, float] = defaultdict(float)


def pytest_runtest_logreport(report):
    _measured_test_seconds[report.nodeid] += report.duration


def pytest_unconfigure(config):
    path = config.getoption("--store-shard-weights", default=None)
    # Workers (xdist) also see their own reports; only the controller writes.
    if not path or hasattr(config, "workerinput") or not _measured_test_seconds:
        return
    file_seconds: defaultdict[str, float] = defaultdict(float)
    for nodeid, seconds in _measured_test_seconds.items():
        file_seconds[nodeid.split("::", 1)[0]] += seconds
    data = {file: round(max(seconds, 0.1), 1) for file, seconds in file_seconds.items()}
    data.update({nodeid: round(seconds, 1) for nodeid, seconds in _measured_test_seconds.items()
                 if seconds >= 1})
    Path(path).write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
