"""The lockfile format parser every engine shares: the exact cases it accepts
and the malformed shapes it refuses (fail closed)."""
from __future__ import annotations

import pytest

import gha_lockfile

_GOOD = """\
version: 'v0.0.3'
workflows:
  .github/workflows/lint.yml:
    - actions/checkout@v7.0.1
    - j178/prek-action@v3.1.0
dependencies:
  actions/checkout@v7.0.1:
    ref: v7.0.1
    commit: 'sha1-3d3c42e5aac5ba805825da76410c181273ba90b1'
    owner_id: 44036562
    repo_id: 197814629
  j178/prek-action@v3.1.0:
    ref: v3.1.0
    commit: 'sha1-44924fe9ef4a6f88253c4b6b1bf11c689d3ce53d'
    owner_id: 2123180
    repo_id: 905126443
"""

_NESTED = """\
version: 'v0.0.2'
workflows:
  .github/workflows/ci.yml:
    - Owner/Composite@v1
dependencies:
  owner/composite@v1:
    ref: v1
    commit: 'sha1-1111111111111111111111111111111111111111'
    owner_id: 1
    repo_id: 2
    uses:
      - other/inner@2222222222222222222222222222222222222222
  other/inner@2222222222222222222222222222222222222222:
    ref: v3
    commit: 'sha1-2222222222222222222222222222222222222222'
    owner_id: 3
    repo_id: 4
"""

_CASES = {
    "good": _GOOD,
    "nested-good": _NESTED,
    "unparseable": "version: [unclosed\n",
    "not-a-mapping": "- a\n- b\n",
    "unknown-top-key": _GOOD + "extra: 1\n",
    "undocumented-version": _GOOD.replace("'v0.0.3'", "'v9.0.0'"),
    "short-commit": _GOOD.replace("3d3c42e5aac5ba805825da76410c181273ba90b1", "3d3c42e5"),
    "missing-owner-id": _GOOD.replace("    owner_id: 2123180\n", ""),
    "bool-repo-id": _GOOD.replace("repo_id: 905126443", "repo_id: true"),
    "ref-mismatch": _GOOD.replace("ref: v3.1.0", "ref: v3.1.1"),
    # The malformed copy FIRST and the valid one last: plain yaml keeps the
    # last, so only a real duplicate-key refusal rejects this.
    "duplicate-key": _GOOD.replace(
        "dependencies:\n", "dependencies:\n  actions/checkout@v7.0.1:\n    ref: v7.0.1\n", 1),
    "commit-without-sha1-prefix": _GOOD.replace(
        "'sha1-3d3c42e5aac5ba805825da76410c181273ba90b1'",
        "'3d3c42e5aac5ba805825da76410c181273ba90b1'"),
    "uppercase-commit": _GOOD.replace(
        "3d3c42e5aac5ba805825da76410c181273ba90b1",
        "3D3C42E5AAC5BA805825DA76410C181273BA90B1"),
    "version-v0.0.1": _GOOD.replace("'v0.0.3'", "'v0.0.1'"),
    "version-v0.0.4": _GOOD.replace("'v0.0.3'", "'v0.0.4'"),
    "sha-key-missing-ref": _NESTED.replace("    ref: v3\n", ""),
    "uses-not-a-list": _NESTED.replace(
        "    uses:\n      - other/inner@2222222222222222222222222222222222222222",
        "    uses: other/inner@2222222222222222222222222222222222222222"),
    "dependencies-not-mapping": "version: 'v0.0.3'\nworkflows: {}\ndependencies: []\n",
    "workflow-key-dotdot": _GOOD.replace(".github/workflows/lint.yml",
                                         ".github/workflows/.."),
    "workflow-key-outside-dir": _GOOD.replace(".github/workflows/lint.yml",
                                              ".github/x/lint.yml"),
    "dangling-listed": _GOOD.replace(
        "    - j178/prek-action@v3.1.0\n",
        "    - j178/prek-action@v3.1.0\n    - other/action@v1\n"),
    "dangling-nested": _NESTED.replace(
        "      - other/inner@2222222222222222222222222222222222222222",
        "      - other/missing@v1"),
    "sha-key-commit-mismatch": _NESTED.replace(
        "    commit: 'sha1-2222222222222222222222222222222222222222'",
        "    commit: 'sha1-3333333333333333333333333333333333333333'"),
    "bad-workflow-key": _GOOD.replace(".github/workflows/lint.yml",
                                      ".github/workflows/../lint.yml"),
    "workflows-not-mapping": _GOOD.replace(
        "workflows:\n  .github/workflows/lint.yml:\n"
        "    - actions/checkout@v7.0.1\n    - j178/prek-action@v3.1.0\n",
        "workflows: []\n"),
}


_WELL_FORMED_UNDOCUMENTED = {"undocumented-version", "version-v0.0.1", "version-v0.0.4"}


@pytest.mark.parametrize("name", sorted(set(_CASES) - {"good", "nested-good"} - _WELL_FORMED_UNDOCUMENTED))
def test_malformed_lockfiles_cover_nothing(name: str) -> None:
    assert gha_lockfile.parse(_CASES[name]) == ("invalid", {})


def test_valid_lockfiles_cover_listed_references() -> None:
    assert gha_lockfile.parse(_GOOD) == ("valid", {".github/workflows/lint.yml": {
        "actions/checkout@v7.0.1", "j178/prek-action@v3.1.0"}})
    assert gha_lockfile.parse(_NESTED) == ("valid", {".github/workflows/ci.yml": {"owner/composite@v1"}})


@pytest.mark.parametrize("name", sorted(_WELL_FORMED_UNDOCUMENTED))
def test_an_undocumented_version_is_named_and_covers_nothing(name: str) -> None:
    state, covered = gha_lockfile.parse(_CASES[name])
    assert state.startswith("version:v") and covered == {}
