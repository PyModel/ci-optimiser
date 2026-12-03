"""Where `$GITHUB_WORKSPACE` stands for each step of a job, as far as a default
that reads a workspace file (setup-node's `package.json`) is concerned.

ci-speedup withholds a cache price and ci-score withholds dependency-cache
credit on the same reading, so both engines use this one.
"""
from __future__ import annotations

from typing import Any, Iterable


def checkout_state(state: str, step: dict[str, Any]) -> str:
    """The workspace after `step`: `none` (nothing checked out yet), `root` (this
    repository at the workspace root) or `moved` (a sub-path or another
    repository; sticky, because the root files are then not the ones read)."""
    uses = str(step.get("uses") or "").strip().lower()
    if not uses.startswith("actions/checkout@") and uses != "actions/checkout":
        return state
    with_in = step.get("with") if isinstance(step.get("with"), dict) else {}
    path = str(with_in.get("path") or "").strip()
    if with_in.get("repository") or path not in ("", ".", "./"):
        return "moved"
    return "moved" if state == "moved" else "root"


def workspace_states(steps: Iterable[tuple[dict[str, Any], Any, bool]],
                     start: str = "none") -> list[str]:
    """`checkout_state` as each step sees it, for `(step, parallel group or None,
    runs in the background)` in job order.

    Only a checkout known to have finished counts: one earlier in sequence, or
    in an earlier `parallel:` group (a group ends in an implicit wait). A
    checkout that may still be running beside the step (in its own group, or a
    top-level background checkout before it) leaves the workspace `racing`,
    never `root`, so a default that reads the workspace fails closed instead of
    trusting declaration order. A background checkout leaves every later step
    racing, even after `wait-all:`: control steps are not leaves, so the wait
    that would end the race cannot be seen.
    """
    entries = list(steps)
    states: list[str] = []
    done = start
    racing_background = False
    for step, group, background in entries:
        racing = racing_background or (group is not None and any(
            other_group == group and other is not step and checkout_state("none", other) != "none"
            for other, other_group, _ in entries))
        states.append("racing" if racing else done)
        if checkout_state("none", step) == "none":
            continue
        if group is None and background:
            racing_background = True
        else:
            done = checkout_state(done, step)
    return states
