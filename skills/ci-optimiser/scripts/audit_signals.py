"""Structural signals from the shared inventory and reviewed run observations."""
import re

from audit_findings import observation
from inspect_workflows import inspect_workflow
from plan_shards import number


def workflow_document(source):
    """Parse once and index source ranges by job and semantic step identity."""
    from gha_yaml import StrictWorkflowLoader, yaml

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


def workflow_signals(path, workflow, required):
    inspected = inspect_workflow(workflow, path)
    for finding in inspected["findings"]:
        code = finding["code"]
        if "concurr" in code or code in {"pending_candidate_replacement", "invalid_cancellation",
                                        "queue_max_cancellation"}:
            if finding["severity"] == "unknown":
                continue
            yield observation("workflow", code, path, finding["message"], step=finding["location"],
                              dimension="correctness", priority=0)
    yield from required_paths(path, workflow, required)


def required_paths(path, workflow, required):
    events = workflow.get("on")
    filtered = isinstance(events, dict) and any(isinstance(opts, dict) and
        ("paths" in opts or "paths-ignore" in opts) for event, opts in events.items()
        if event in ("pull_request", "merge_group"))
    if filtered:
        for job_id, job in workflow["jobs"].items():
            if isinstance(job, dict) and job.get("name", job_id) in required:
                yield observation("workflow", "required.path-filter", path,
                    "The required workflow can disappear on filtered changes. Move selection inside "
                    "the workflow and require an always-running aggregate that verifies selection success.",
                    job=job_id, dimension="correctness", priority=0)


def non_github(provider, path, config, source):
    # Provider-native knobs only; full includes, Groovy and dynamic matrices
    # need the provider's expanded graph and run history.
    sites = []
    conditions = []
    if isinstance(config, dict):
        if provider == "gitlab_ci":
            conditions.extend(("path-selection", job) for job, spec in config.items()
                if isinstance(spec, dict) and isinstance(spec.get("rules"), list)
                and any(isinstance(r, dict) and "changes" in r for r in spec["rules"]))
            conditions.extend(("serialized-lane", job) for job, spec in config.items()
                              if isinstance(spec, dict) and spec.get("resource_group"))
        if provider == "azure_pipelines":
            conditions.extend(("path-selection", trigger) for trigger in ("trigger", "pr")
                              if isinstance(config.get(trigger), dict) and "paths" in config[trigger])
        if provider == "circleci" and isinstance(config.get("jobs"), dict):
            for job, spec in config["jobs"].items():
                if isinstance(spec, dict) and isinstance(spec.get("steps"), list) and any(
                    isinstance(step, dict) and "save_cache" in step for step in spec["steps"]):
                    conditions.append(("cache-producer", job))
    if provider == "jenkins" and re.search(r"(?m)^\s*changeset\s+", source):
        conditions.append(("path-selection", "pipeline"))
    if provider == "gitlab_ci" and isinstance(config, dict):
        sites = [(job, value["parallel"]) for job, value in config.items()
                 if isinstance(value, dict) and "parallel" in value]
    elif provider == "circleci" and isinstance(config, dict):
        sites = [(job, value["parallelism"]) for job, value in (config.get("jobs") or {}).items()
                 if isinstance(value, dict) and "parallelism" in value]
    elif provider in {"buildkite", "azure_pipelines"} and isinstance(config, dict):
        visited = set()
        def visit(node):
            if id(node) in visited:
                return
            visited.add(id(node))
            if isinstance(node, list):
                for item in node:
                    yield from visit(item)
            elif isinstance(node, dict):
                if provider == "buildkite" and "parallelism" in node:
                    yield str(node.get("key") or node.get("label") or "step"), node["parallelism"]
                if provider == "buildkite":
                    name = str(node.get("key") or node.get("label") or "step")
                    if "concurrency_group" in node:
                        conditions.append(("serialized-lane", name))
                    if "if_changed" in node:
                        conditions.append(("path-selection", name))
                strategy = node.get("strategy")
                if provider == "azure_pipelines" and isinstance(strategy, dict):
                    if "parallel" in strategy or "matrix" in strategy:
                        yield str(node.get("job", "job")), strategy
                for group in ("steps", "stages", "jobs"):
                    if group in node:
                        yield from visit(node[group])
        sites = list(visit(config))
    elif provider == "jenkins" and re.search(r"(?m)^\s*(?:parallel|matrix)\s*\{", source):
        sites = [("pipeline", "declarative parallel/matrix text marker")]
    for kind, job in conditions:
        yield observation("provider", kind, path,
            "Verify the expanded graph and admission policy against the native run evidence.",
            job=str(job), dimension="correctness" if kind == "path-selection" else "capacity",
            provider=provider, evidence_class="inferred")
    for job, value in sites:
        yield observation("provider", "parallelism.capacity", path, value, job=str(job),
                          dimension="capacity", provider=provider, evidence_class="inferred")


def measured_signals(runs, warning_threshold=20):
    for run in runs:
        path = run["workflow"]
        provider = run.get("provider", "github_actions")
        source = {"revision": run["revision"], "run_id": run["run_id"], "attempt": run["attempt"]}
        seen = set()
        for check in run.get("checks", []):
            name = check["name"]
            token = check.get("same_result_id")
            for applies, pattern in ((token and token in seen, "duplicate-check"),
                    (check.get("advisory") is True and check.get("required") is True, "advisory-required"),
                    (number(check.get("annotations")) and check["annotations"] > warning_threshold,
                     "reporter-noise")):
                if applies:
                    yield observation("telemetry", pattern, path, {**source, "check": check}, provider=provider,
                                      job=name, dimension="attention", evidence_class="measured",
                                      attention=3 if pattern == "advisory-required" else 2)
            if token:
                seen.add(token)
        if run.get("superseded_notification") is True:
            yield observation("telemetry", "superseded-notification", path, source, provider=provider,
                              dimension="attention", evidence_class="measured", attention=1)
        jobs = run.get("jobs", [])
        writers = {}
        for job in jobs:
            key = job.get("cache_write_key")
            if key and number(job.get("install_s")) and job["install_s"] > 0:
                writers.setdefault(key, []).append(job)
        for key, jobs_for_key in writers.items():
            if len(jobs_for_key) >= 2:
                yield observation("telemetry", "cache.repeated-producer", path,
                    {**source, "writers": len(jobs_for_key), "install_seconds": [j["install_s"] for j in jobs_for_key],
                     "experiment": "Compare existing restore/wheel reuse with one trusted producer and read-only consumers, including producer wait."},
                    step=str(key), provider=provider, dimension="capacity", evidence_class="experimental_hypothesis")
        gates = [j for j in jobs if j.get("independent_fast_gate") is True and j.get("resource_headroom") is True
                 and number(j.get("execution_s")) and number(j.get("setup_s")) and j["setup_s"] >= j["execution_s"]]
        if len(gates) >= 2:
            yield observation("telemetry", "gates.shared-setup", path,
                {**source, "jobs": [j["name"] for j in gates],
                 "experiment": "Benchmark bounded child processes; wait for and attribute every exit status."},
                provider=provider, dimension="latency", evidence_class="experimental_hypothesis")
