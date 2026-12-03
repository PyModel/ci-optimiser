"""Strict YAML parsing for GitHub Actions facts, shared by every engine.

Plain YAML keeps the last of two equal mapping keys, so a malformed entry
followed by a valid one would read as valid. These loaders refuse duplicate
keys. Workflow documents also use GitHub's YAML 1.2 boolean spellings:
PyYAML's 1.1 resolver reads ON/YES/OFF/NO as booleans, which would reject
distinct environment-variable names such as `ON` and `YES` as duplicates.
"""
from __future__ import annotations

import re
import sys
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover - surfaced loudly if missing
    print("ERROR: PyYAML is required by the ci-optimiser audit engines "
          "(`python3 -m pip install pyyaml`).", file=sys.stderr)
    raise SystemExit(1)


class DuplicateKeyError(yaml.YAMLError):
    """A mapping repeats a key; the message names it ("duplicated key 'x'")."""


class StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses a duplicated mapping key."""


def _no_duplicate_keys(loader: yaml.SafeLoader, node: Any, deep: bool = False) -> Any:
    seen = set()
    for key_node, _value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in seen
            seen.add(key)
        except TypeError:
            raise yaml.YAMLError("unhashable mapping key")
        if duplicate:
            raise DuplicateKeyError(f"duplicated key {key!r}")
    return loader.construct_mapping(node, deep=deep)


StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicate_keys)


def _github_booleans(loader: type[yaml.SafeLoader]) -> None:
    """Give `loader` its own resolver table with only GitHub's boolean spellings."""
    loader.yaml_implicit_resolvers = {
        first: [(tag, pattern) for tag, pattern in entries if tag != "tag:yaml.org,2002:bool"]
        for first, entries in loader.yaml_implicit_resolvers.items()
    }
    loader.add_implicit_resolver(
        "tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
        list("tTfF"))


class StrictWorkflowLoader(StrictLoader):
    """Strict mappings with GitHub's YAML 1.2 boolean spellings."""


class GitHubBooleanLoader(yaml.SafeLoader):
    """GitHub's boolean spellings; a repeated key keeps the last value, as GitHub reads it."""


_github_booleans(StrictWorkflowLoader)
_github_booleans(GitHubBooleanLoader)


def _load(loader: yaml.SafeLoader) -> Any:
    # Instantiating the SafeLoader subclass directly keeps the safety boundary
    # explicit to static analyzers; parser resources are released on errors too.
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def load_strict(text: str, *, workflow: bool = False) -> Any:
    """Parse one document with safe constructors and strict mapping keys."""
    return _load(StrictWorkflowLoader(text) if workflow else StrictLoader(text))


def load_github_booleans(text: str) -> Any:
    """Parse one workflow document with GitHub's boolean spellings."""
    return _load(GitHubBooleanLoader(text))
