"""Optional pytest plugin for the manual topology experiment (controller writes only)."""
from collections import defaultdict
import json
import os
from pathlib import Path
import time
import platform
from datetime import datetime, timezone

import pytest

_started = None
_collection = []
_tests = defaultdict(lambda: {"duration_s": 0., "outcome": "skipped"})
_setup = _call = _teardown = 0.


def pytest_sessionstart(session):
    global _started
    _started = time.monotonic()


@pytest.hookimpl(hookwrapper=True)
def pytest_collection(session):
    start = time.monotonic()
    yield
    seconds = time.monotonic() - start
    if hasattr(session.config, "workeroutput"):
        session.config.workeroutput["collection_seconds"] = seconds
    else:
        _collection.append(seconds)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    seconds = getattr(node, "workeroutput", {}).get("collection_seconds")
    if seconds is not None:
        _collection.append(seconds)


def pytest_runtest_logreport(report):
    global _setup, _call, _teardown
    case = _tests[report.nodeid]
    case["duration_s"] += report.duration
    if report.failed:
        case["outcome"] = "failed"
    elif report.when == "call" and case["outcome"] != "failed":
        case["outcome"] = report.outcome
    if report.when == "setup":
        _setup += report.duration
    elif report.when == "call":
        _call += report.duration
    else:
        _teardown += report.duration


def pytest_sessionfinish(session, exitstatus):
    if hasattr(session.config, "workerinput"):
        return
    env = os.environ
    data = {"run_id": env["GITHUB_RUN_ID"], "attempt": int(env["GITHUB_RUN_ATTEMPT"]),
            "repository": env["GITHUB_REPOSITORY"], "revision": env["GITHUB_SHA"],
            "variant": env["TRIAL_VARIANT"], "configuration": env["TRIAL_CONFIGURATION"],
            "shard": int(env["TRIAL_SHARD"]), "shard_count": int(env["TRIAL_OUTER"]),
            "python_version": platform.python_version(), "platform": platform.platform(),
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "cache": {"true": "hit", "false": "miss"}.get(env.get("TRIAL_CACHE_HIT")),
            "exit_code": int(exitstatus), "test_wall_s": time.monotonic() - _started,
            "collection_worker_max_s": max(_collection) if _collection else None,
            "test_setup_worker_s": _setup, "execution_worker_s": _call,
            "test_teardown_worker_s": _teardown, "tests": dict(_tests)}
    Path(env["TRIAL_OUTPUT"]).write_text(json.dumps(data, allow_nan=False))
