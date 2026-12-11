"""Inspect a batch of audit YAML documents and return JSON facts for the coordinator."""
import json
from pathlib import Path
import sys

from gha_yaml import StrictWorkflowLoader, load_strict, yaml

sys.path.append(str(Path(__file__).resolve().parents[1] / "scripts"))
from audit_signals import non_github, workflow_signals


def workflow_document(source):
    """Parse once and index source ranges by job and semantic step identity."""
    def fields(node):
        if not isinstance(node, yaml.MappingNode):
            return {}
        return {key.value: value for key, value in node.value if isinstance(key, yaml.ScalarNode)}

    loader = StrictWorkflowLoader(source)
    locations = []
    try:
        node = loader.get_single_node()
        document = loader.construct_document(node) if node else None
        for job, block in fields(fields(node).get("jobs")).items():
            steps = fields(block).get("steps")
            if not isinstance(steps, yaml.SequenceNode):
                continue
            counts = {}
            for step in steps.value:
                props = fields(step)
                identity = next((props[k].value for k in ("id", "name", "uses") if
                                 isinstance(props.get(k), yaml.ScalarNode)), "run")
                counts[identity] = counts.get(identity, 0) + 1
                locations.append((step.start_mark.line + 1,
                    step.end_mark.line + int(step.end_mark.column > step.start_mark.column),
                    job, f"{identity}#{counts[identity]}"))
        return document, locations
    finally:
        loader.dispose()


def inspect(path, provider, source, required):
    result = {"rows": [], "locations": [], "trigger": None}
    if provider == "github_actions":
        workflow, result["locations"] = workflow_document(source)
        result["rows"] = list(workflow_signals(path, workflow, required))
        events = workflow.get("on")
        result["trigger"] = {
            "on": {k: {"paths": []} for k, v in events.items()
                   if k in ("pull_request", "merge_group") and isinstance(v, dict)
                   and ("paths" in v or "paths-ignore" in v)} if isinstance(events, dict) else {},
            "jobs": {k: {"name": v.get("name", k)} for k, v in workflow.get("jobs", {}).items()
                     if isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("name", k), str)}}
    else:
        result["rows"] = list(non_github(provider, path, load_strict(source), source))
    return result


def main():
    request = json.load(sys.stdin)
    for path, provider, source in request["documents"]:
        try:
            result = inspect(path, provider, source, request["required"])
            # Bound alias expansion in provider evidence before sending it across the pipe.
            parts, size = [], 0
            for part in json.JSONEncoder(allow_nan=False).iterencode(result):
                size += len(part)
                if size > 8_000_000:
                    raise ValueError("expanded evidence exceeds inspection limit")
                parts.append(part)
            print("".join(parts))
        except (yaml.YAMLError, ValueError, KeyError, AttributeError, TypeError, RecursionError) as exc:
            print(json.dumps({"error": type(exc).__name__}))


if __name__ == "__main__":
    main()
