"""Strict YAML keeps SafeLoader's security boundary, refuses duplicate keys,
and reads workflow booleans the way GitHub does."""
import ast
from pathlib import Path

import pytest
import yaml

import gha_yaml

BUNDLE = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("source", sorted(BUNDLE.glob("*/scripts/*.py")) + sorted(BUNDLE.glob("shared/*.py")),
                         ids=lambda path: path.relative_to(BUNDLE).as_posix())
def test_no_generic_yaml_load_calls(source):
    """`yaml.load` takes any Loader; every engine parses with a SafeLoader subclass."""
    tree = ast.parse(source.read_text(encoding="utf-8"))
    calls = [node.lineno for node in ast.walk(tree)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
             and isinstance(node.func.value, ast.Name)
             and node.func.value.id in ("yaml", "_yaml") and node.func.attr in ("load", "load_all")]
    assert calls == []


@pytest.mark.parametrize("workflow", [False, True])
def test_standard_values_parse(workflow):
    assert gha_yaml.load_strict("items: [1, true, null]\n", workflow=workflow) == {"items": [1, True, None]}


@pytest.mark.parametrize("text", ["key: 1\nkey: 2\n", "outer: {key: 1, key: 2}"])
@pytest.mark.parametrize("workflow", [False, True])
def test_duplicate_keys_are_refused(text, workflow):
    with pytest.raises(gha_yaml.DuplicateKeyError, match="duplicated key"):
        gha_yaml.load_strict(text, workflow=workflow)


@pytest.mark.parametrize("tag", ["python/tuple", "python/object:builtins.object"])
@pytest.mark.parametrize("workflow", [False, True])
def test_python_tags_are_refused(tag, workflow):
    # Construct inert tags; never include an executable payload in a fixture.
    with pytest.raises(yaml.constructor.ConstructorError):
        gha_yaml.load_strict("!!" + tag + " []", workflow=workflow)


def test_workflow_boolean_rules_do_not_change_lockfile_rules():
    text = "env: {ON: '1', YES: '2'}"
    assert gha_yaml.load_strict(text, workflow=True) == {"env": {"ON": "1", "YES": "2"}}
    with pytest.raises(gha_yaml.DuplicateKeyError):
        gha_yaml.load_strict(text)
