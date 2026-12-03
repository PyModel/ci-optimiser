"""The ci-score fact engine as adopted into ci-optimiser, for "no score can drop" checks.

Every later verdict change must move toward credit, or be listed as an intended
drop. That is checked, not only stated: the engine as adopted on 2026-12-02 (the
upstream `practice_facts.py`, self-contained) is frozen beside these tests and
run beside the current one on the same input. It lives under `maintainers/`, so
the installed bundle never ships a second copy of the engine.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

_BASELINE = Path(__file__).resolve().parents[1] / "baseline" / "practice_facts_adopted.py"

# The only moves allowed relative to the base engine: toward credit.
TOWARD_CREDIT = {("fail", "pass"), ("fail", "not_applicable"), ("not_applicable", "pass")}

_cached: list[Any] = []


def _adapt(mod: Any) -> Any:
    """Let the frozen engine take a newer collector's calls: extra positional or
    keyword arguments to `_practice_facts` are dropped, and hooks a later engine
    adds read as "nothing recorded"."""
    facts = mod._practice_facts

    def _practice_facts(parsed: Any, root: Any, *_args: Any, **_kwargs: Any) -> Any:
        return facts(parsed, root)

    mod._practice_facts = _practice_facts
    if not hasattr(mod, "_unresolved_setup_defaults"):
        mod._unresolved_setup_defaults = lambda *_a, **_k: []
    if not hasattr(mod, "_runner_advisories"):
        mod._runner_advisories = lambda *_a, **_k: []
    return mod


def baseline_engine() -> Any:
    """The frozen `practice_facts` module."""
    if not _cached:
        spec = importlib.util.spec_from_file_location("ci_score_practice_facts_base", _BASELINE)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["ci_score_practice_facts_base"] = mod
        spec.loader.exec_module(mod)
        _cached.append(_adapt(mod))
    return _cached[0]


def moves_away_from_credit(before: dict, after: dict) -> list[tuple[str, str, str]]:
    """Every fact the base engine graded that moved away from credit, as
    `(check, old_state, new_state)`. A pass that turns into a fail or
    not_applicable, or a not_applicable that turns into a fail, is a drop."""
    out = []
    for check, old in before.items():
        move = (old["state"], after[check]["state"])
        if move[0] != move[1] and move not in TOWARD_CREDIT:
            out.append((check, *move))
    return out


def assert_toward_credit(before: dict, after: dict, where: str = "",
                         allowed: frozenset = frozenset()) -> None:
    """No fact moved away from credit, except the checks in `allowed`."""
    drops = [d for d in moves_away_from_credit(before, after) if d[0] not in allowed]
    assert not drops, "; ".join(
        f"{where}{check} moved {old} -> {new} vs the base engine: "
        f"{before[check]['evidence']!r} -> {after[check]['evidence']!r}"
        for check, old, new in drops)
