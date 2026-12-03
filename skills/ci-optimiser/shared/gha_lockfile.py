"""The GitHub Actions workflow lockfile format, read the same way by every engine.

`gh actions-lock` (public preview 2026-10-14) writes `.github/workflows/actions.lock`:
per workflow file, the exact commit every action reference runs at, while the
YAML keeps its tags. Shape (format v0.0.x):

    version: 'v0.0.3'
    workflows: {'.github/workflows/ci.yml': ['actions/checkout@v7.0.1', ...]}
    dependencies: {'actions/checkout@v7.0.1': {ref, commit: 'sha1-<40 hex>',
                                               owner_id, repo_id, uses?}}

Where the file lives, and which spellings or symbolic links count, is each
engine's own policy; this module only judges the text.
"""
from __future__ import annotations

import os
import re
from typing import Any

import gha_yaml

PATH = ".github/workflows/actions.lock"
# GitHub documents v0.0.2 (docs example) and v0.0.3 (what gh actions-lock
# writes). The tool is pre-1.0 and says its format may change, so any other
# version may mean something else.
VERSIONS = ("v0.0.2", "v0.0.3")
SHA40 = re.compile(r"\A[0-9a-f]{40}\Z")
_VERSION = re.compile(r"\Av\d+\.\d+\.\d+\Z")
_COMMIT = re.compile(r"\Asha1-[0-9a-f]{40}\Z")
_WORKFLOW_KEY = re.compile(r"\A\.github/workflows/[^/]+\Z")

INVALID: tuple[str, dict[str, set[str]]] = ("invalid", {})


def key(action: str, ref: str) -> str:
    """Owner and repository match case-insensitively, as GitHub resolves them
    (an assumption: the docs are silent); refs match exactly."""
    return f"{action.strip().lower()}@{ref.strip()}"


def ref_key(text: Any) -> str | None:
    """`owner/repo[/path]@ref` as a lookup key, or None for anything else."""
    if not isinstance(text, str) or "@" not in text:
        return None
    action, _, ref = text.partition("@")
    return key(action, ref)


def parse(text: str) -> tuple[str, dict[str, set[str]]]:
    """(state, per_workflow) for the lockfile text.

    `state` is "valid", "invalid", or "version:<v>" for a well-formed version
    GitHub does not document. `per_workflow` maps a workflow file to the
    references the lockfile covers for it: listed under that workflow and
    carrying a valid dependency entry.

    Fails closed: text that does not parse, repeats a key, carries an unknown
    top-level key, or holds any malformed list or entry is "invalid" and
    covers nothing, as GitHub warns against checking in a corrupt lockfile.
    Malformed includes a commit that is not `sha1-` plus 40 hex; a missing
    ref, owner_id or repo_id; an entry whose `ref` differs from its key's ref
    (a key that is itself a full commit, as GitHub writes for nested
    dependencies, must record that same commit instead); a reference listed
    under a workflow or in `uses:` with no entry of its own; and a workflow
    key that is not exactly `.github/workflows/<file>`, which could stand in
    for or collide with the real one.
    """
    try:
        doc = gha_yaml.load_strict(text)
    except (ValueError, gha_yaml.yaml.YAMLError):
        return INVALID
    if not isinstance(doc, dict) or set(doc) - {"version", "workflows", "dependencies"}:
        return INVALID
    workflows, dependencies = doc.get("workflows"), doc.get("dependencies")
    if not (isinstance(doc.get("version"), str) and _VERSION.match(doc["version"])
            and isinstance(workflows, dict) and isinstance(dependencies, dict)):
        return INVALID
    if doc["version"] not in VERSIONS:
        return f"version:{doc['version']}", {}
    valid: set[str] = set()
    nested: set[str] = set()
    for name, entry in dependencies.items():
        lookup = ref_key(name)
        if (lookup is None or not isinstance(entry, dict)
                or not isinstance(entry.get("ref"), str)
                or not (isinstance(entry.get("commit"), str) and _COMMIT.match(entry["commit"]))
                or not all(isinstance(entry.get(field), int) and not isinstance(entry.get(field), bool)
                           for field in ("owner_id", "repo_id"))):
            return INVALID
        name_ref = name.partition("@")[2].strip()
        if SHA40.match(name_ref):
            if entry["commit"] != f"sha1-{name_ref}":
                return INVALID
        elif entry["ref"] != name_ref:
            return INVALID
        uses = entry.get("uses", [])
        if not isinstance(uses, list) or any(ref_key(use) is None for use in uses):
            return INVALID
        valid.add(lookup)
        nested.update(ref_key(use) for use in uses)
    per_workflow: dict[str, set[str]] = {}
    for workflow, refs in workflows.items():
        if (not isinstance(workflow, str) or not isinstance(refs, list)
                or not _WORKFLOW_KEY.match(workflow) or os.path.normpath(workflow) != workflow
                or workflow in per_workflow):
            return INVALID
        keys = [ref_key(ref) for ref in refs]
        if any(lookup is None or lookup not in valid for lookup in keys):
            return INVALID
        per_workflow[workflow] = set(keys)
    if not nested <= valid:
        return INVALID
    return "valid", per_workflow
