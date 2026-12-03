"""ci-score narrows the shared setup-action cache verdict (`gha_setup_cache.state`),
which ci-speedup prices with, and only ever withholds credit it gave.

Documented carve-outs (owner rules 2026-10-27, OD-CS23) live in
`_step_caches_by_default` and `_dependency_cache_walk`:

1. A SHA ref carrying a version comment (`# vN`, `# tag=vN`,
   `# ratchet:owner/action@vN`, `# pin@vN`) is re-checked at that major; a
   comment naming a release from before the default turned on, or naming no
   release at all, earns nothing.
2. setup-uv with no `enable-cache` input is credited only on a published
   GitHub-hosted `runs-on` label (`enable-cache: auto` caches only there).

`with:` keys are read case-insensitively. One documented exception may add
credit (owner decision 3): a SHA-pinned setup-node the v5 and v6 rules
disagree on (`maybe`) is credited when it carries version comment(s) and every
commented major caches.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

import gha_setup_cache

_PRACTICE_FACTS = Path(__file__).resolve().parents[1] / "scripts" / "practice_facts.py"


@pytest.fixture(scope="module")
def score():
    spec = importlib.util.spec_from_file_location("_setup_cache_narrowing_practice_facts", _PRACTICE_FACTS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_PJ_NPM = {"packageManager": "npm@10.9.0"}
_PJ_PNPM = {"packageManager": "pnpm@9.1.0"}
_PJ_DEV = {"devEngines": {"packageManager": [{"name": "npm"}]}}
_SHA = "8f4b7f84864484a7bf31766abe9204da3cbe65b3"
_REFS = ["v3", "v4", "v4.2.1", "v5", "v6", "5", _SHA, "49933ea5288caeca8642d1e84afbd3f7d6820020", "main", ""]
_ACTIONS = ["actions/setup-go", "astral-sh/setup-uv", "ruby/setup-ruby",
            "actions/setup-node", "actions/setup-python", "actions/setup-java",
            "Actions/Setup-Go", "ASTRAL-SH/setup-uv", "gradle/actions/setup-gradle",
            "Gradle/Gradle-Build-Action"]
_WITHS = [{}, {"cache": False}, {"cache": "false"}, {"cache": "no"}, {"cache": ""},
          {"cache": "npm"}, {"cache": True}, {"cache": "${{ inputs.c }}"},
          {"enable-cache": False}, {"enable-cache": "auto"}, {"enable-cache": True},
          {"bundler-cache": True}, {"bundler-cache": False},
          {"package-manager-cache": False}, {"package-manager-cache": "true"},
          {"package-manager-cache": "${{ x }}"},
          {"cache-disabled": True}, {"cache-disabled": "false"}]
_PJS = [None, {}, _PJ_NPM, _PJ_PNPM, _PJ_DEV, {"packageManager": "npm"}]



def _decision_3(score, action, ref, with_in, pj, comments) -> bool:
    """The one credit the wrapper may add over the shared verdict (owner
    decision 3): a SHA-pinned setup-node left undecided, whose every
    commented major caches for this package.json."""
    majors = comments.get((action.lower(), ref.lower()), set()) if comments else set()
    return (action.lower() == "actions/setup-node" and bool(score._SHA_REF_RE.match(ref))
            and bool(majors) and None not in majors
            and all(gha_setup_cache.state(f"{action}@v{m}", with_in, pj) == "on"
                    for m in majors))


def _shared_or_gradle(score, action, uses, with_in, pj) -> bool:
    if score._DEFAULT_ON_CACHE_ACTIONS_RE.match(action):
        return str(with_in.get("cache-disabled", "")).strip().lower() != "true"
    return gha_setup_cache.state(uses, with_in, pj) in ("on", "expr")


def _upper_keys(with_in: dict) -> dict:
    return {k.title(): v for k, v in with_in.items()}


@pytest.mark.parametrize("action", _ACTIONS)
@pytest.mark.parametrize("ref", _REFS)
def test_the_wrapper_only_withholds(score, action, ref, tmp_path):
    sha = ref.lower() if score._SHA_REF_RE.match(ref) else None
    go_sum_root = tmp_path / "with-go-sum"
    go_sum_root.mkdir()
    (go_sum_root / "go.sum").write_text("")
    bare_root = tmp_path / "bare"
    bare_root.mkdir()
    key = (action.lower(), sha)
    comment_sets = ({}, {key: {3}}, {key: {4, 5}}, {key: {3, 5}}, {key: {5}}, {key: {6}},
                    {key: {None}}) if sha else ({},)
    for with_in in _WITHS:
        for pj in _PJS:
            uses = f"{action}@{ref}" if ref else action
            shared = _shared_or_gradle(score, action, uses, with_in, pj)
            step = {"uses": uses, "with": with_in}
            # No comment, GitHub-hosted, checked out, no tree to check: the
            # carve-outs are inert, and only the package-manager-cache
            # expression reading (withhold-only) can differ.
            pmc_expr = (action.lower() == "actions/setup-node"
                        and "${{" in str(with_in.get("package-manager-cache") or ""))
            got = score._step_caches_by_default(step, pj, False)
            assert got == shared or (pmc_expr and not got), (uses, with_in, pj)
            for comments in comment_sets:
                for hosted in (True, False):
                    for ws_unknown in (False, True):
                        for root in (None, go_sum_root, bare_root):
                            for w in (with_in, _upper_keys(with_in)):
                                st = {"uses": uses, "with": w}
                                got = score._step_caches_by_default(
                                    st, pj, ws_unknown, comments, hosted, root=root)
                                allowed = shared or (
                                    not ws_unknown and _decision_3(
                                        score, action, ref, with_in, pj, comments))
                                assert not got or allowed, (uses, w, pj, comments, hosted,
                                                            ws_unknown, root)


def test_decision_3_is_reachable_and_exact(score):
    """The exception above is not vacuous: the yarn case it exists for adds
    credit, and the neighbouring cases do not."""
    step = {"uses": f"actions/setup-node@{_SHA}", "with": {}}
    yarn = {"packageManager": "yarn@4.1.0"}
    key = ("actions/setup-node", _SHA)
    assert gha_setup_cache.state(f"actions/setup-node@{_SHA}", {}, yarn) == "maybe"
    assert score._step_caches_by_default(step, yarn, False, {key: {5}}) is True
    assert score._step_caches_by_default(step, yarn, False, {key: {6}}) is False
    assert score._step_caches_by_default(step, yarn, False, {key: {5, 6}}) is False
    assert score._step_caches_by_default(step, yarn, False, {key: {None}}) is False
    assert score._step_caches_by_default(step, yarn, False, {}) is False
    assert score._step_caches_by_default(step, yarn, True, {key: {5}}) is False
