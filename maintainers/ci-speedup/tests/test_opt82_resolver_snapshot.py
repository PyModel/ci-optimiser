"""OPT82 keeps its results through OPT84's shared command resolver (maintainers-only).

`fixtures/opt82_resolver_snapshot.json` holds every distinct call the OPT82 test module makes
to `_opt82_resolve_lint` and `_detect_opt82_type_aware_lint`, recorded with its output against
the upstream engine before the resolver was generalized (upstream commit a7c2db4, not in this
repository's history, so the snapshot is frozen). The replay tests feed those arguments to
today's engine and require byte-identical output. It lives here, not under the installable
skill, because it is maintainer regression data.
"""
from __future__ import annotations

import json
from pathlib import Path

import collect_runs as cr

_SNAPSHOT = Path(__file__).resolve().parent / "fixtures" / "opt82_resolver_snapshot.json"
_RESOLVE_CALLS = 128
_DETECT_CALLS = 92


def _norm(x):
    """JSON-normal form: sets as sorted lists, anything else unserializable as str."""
    return json.loads(json.dumps(
        x, default=lambda o: sorted(o) if isinstance(o, (set, frozenset)) else str(o)))


def _snapshot():
    return json.loads(_SNAPSHOT.read_text(encoding="utf-8"))


def test_opt82_resolver_results_are_byte_identical_to_the_pre_refactor_snapshot():
    snap = _snapshot()
    assert len(snap["resolve"]) == _RESOLVE_CALLS
    for e in snap["resolve"]:
        cmd, wd, sbd, chain, depth, unreadable, runner = e["args"]
        got = cr._opt82_resolve_lint(cmd, wd, sbd, chain, depth, frozenset(unreadable),
                                     runner)
        assert _norm(got) == e["out"], e["args"]


def test_opt82_detector_results_are_byte_identical_to_the_pre_refactor_snapshot():
    snap = _snapshot()
    assert len(snap["detect"]) == _DETECT_CALLS
    for e in snap["detect"]:
        wf, jpr, crit, doc, block, idx = e["args"]
        w = None if e["withheld_in"] is None else dict(e["withheld_in"])
        c = None if e["cands_in"] is None else list(e["cands_in"])
        got = cr._detect_opt82_type_aware_lint(wf, jpr, crit, doc, block, idx, w, c)
        assert _norm(got) == e["out"]
        assert _norm(w) == e["withheld"] and _norm(c) == e["cands"]
