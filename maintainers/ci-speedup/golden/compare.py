#!/usr/bin/env python3
"""Compare a replayed ci-speedup result with independent golden facts."""

from __future__ import annotations

import json
import gzip
import importlib.util
import math
import re
import statistics
from datetime import datetime
from fnmatch import fnmatchcase
from itertools import product
from pathlib import Path
from typing import Any

import yaml

# The engine replay lives beside this file. test_golden_repositories.py loads
# compare.py alone by path and reaches the replay through the names bound here.
_replay_spec = importlib.util.spec_from_file_location(
    "golden_engine_replay", Path(__file__).with_name("engine_replay.py"))
assert _replay_spec and _replay_spec.loader
_engine_replay = importlib.util.module_from_spec(_replay_spec)
_replay_spec.loader.exec_module(_engine_replay)
load = _engine_replay.load
_fixture_name = _engine_replay._fixture_name
_dynamic_replay_copy = _engine_replay._dynamic_replay_copy
restore_snapshot_names = _engine_replay.restore_snapshot_names
replay = _engine_replay.replay


def engine_facts(findings: dict[str, Any]) -> dict[str, Any]:
    critical = findings.get("pr_critical_path") or {}
    checks = [
        row for row in critical.get("checks") or []
        if isinstance(row, dict) and row.get("required_reachable") is not False]
    checks.sort(key=lambda row: (-int(row.get("pole_n") or 0), -float(row.get("p50_s") or 0), str(row.get("name") or "")))
    wall = critical.get("commit_wall_clock") or {}
    # The chain summary covers the representative PR population.  The direct
    # wall sample may contain only a handful of commits whose check-run API
    # rows happened to be complete, so it is a fallback rather than the primary
    # comparison surface.
    typical = (critical.get("chain_summary") or {}).get("makespan_p50_s")
    if typical is None:
        typical = wall.get("p50_s")
    return {
        "sampled_pr_count": int(critical.get("sampled_pr_count") or 0),
        "gate_population_count": int(critical.get("check_present_n_pr") or 0),
        "typical_pr_wait_s": float(typical or 0.0),
        "gate_order": [str(row.get("name") or "") for row in checks if int(row.get("pole_n") or 0) > 0],
        "gates": {
            str(row.get("name") or ""): {
                "last_on": int(row.get("pole_n") or 0),
                "present_on": int(row.get("present_on") or 0),
                "p50_s": float(row.get("p50_s") or 0.0),
            }
            for row in checks if int(row.get("pole_n") or 0) > 0
        },
    }


def _matching_gate(expected_name: str, actual_gates: dict[str, Any]) -> str | None:
    if expected_name in actual_gates:
        return expected_name
    expected_depth = expected_name.count(" / ")
    candidates = [
        name for name in actual_gates
        if (expected_name.endswith(" / " + name)
            and name.count(" / ") >= max(0, expected_depth - 1))
        or name.endswith(" / " + expected_name)
    ]
    return candidates[0] if len(candidates) == 1 else None


def _bottom_line(report: str) -> str:
    for line in report.splitlines():
        if line.lstrip().startswith("> **Bottom line.**"):
            return line
    return ""


def _wilson_interval(count: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval used to compare low-share gates meaningfully."""
    if total <= 0:
        return (0.0, 1.0)
    proportion = max(0.0, min(1.0, count / total))
    denominator = 1.0 + z * z / total
    center = (proportion + z * z / (2.0 * total)) / denominator
    radius = (z * math.sqrt(
        proportion * (1.0 - proportion) / total
        + z * z / (4.0 * total * total)
    ) / denominator)
    return (max(0.0, center - radius), min(1.0, center + radius))


def _rendered_pole_order(report: str) -> list[str]:
    return [
        match.group(1)
        for match in re.finditer(
            r"(?m)^## [^\n]*Long pole \d+: `[^`]+` ▸ `([^`]+)` - ", report)
    ]


def compare(findings: dict[str, Any], expected: dict[str, Any], report: str = "",
            *, recording: Path | None = None) -> list[str]:
    oracle = (_oracle_for_engine_span(recording, findings)
              if recording is not None else expected.get("oracle") or {})
    actual = engine_facts(findings)
    differences: list[str] = []
    verifier_failures = findings.get("_golden_verifier_failures") or []
    if not verifier_failures and findings.get("_golden_verifier_failure"):
        verifier_failures = [findings["_golden_verifier_failure"]]
    for verifier_failure in verifier_failures:
        differences.append("full report verifier failed: " + str(verifier_failure))
    expected_completed = int((oracle.get("sample") or {}).get("completed_with_eligible_jobs") or 0)
    observed_denominator = int(actual.get("gate_population_count") or 0)
    if actual["sampled_pr_count"] < min(100, expected_completed):
        differences.append(
            f"sampled {actual['sampled_pr_count']} PR commits; independent recording has {expected_completed} completed commits"
        )
    oracle_rows = [row for row in oracle.get("gates") or [] if isinstance(row, dict)]
    expected_order = list(oracle.get("gate_order") or [])
    comparable = [
        match for name in expected_order
        if (match := _matching_gate(str(name), actual["gates"])) is not None
    ]
    actual_order = [name for name in actual["gate_order"] if name in set(comparable)]
    oracle_by_name = {
        str(row.get("check") or ""): row for row in oracle_rows
    }
    order_supported = not oracle_rows
    if oracle_rows and len(comparable) >= 2:
        positions = {name: index for index, name in enumerate(actual_order)}
        supported_pairs: list[tuple[str, str]] = []
        for left_index, left_expected in enumerate(expected_order):
            left_row = oracle_by_name.get(str(left_expected))
            left_actual = _matching_gate(str(left_expected), actual["gates"])
            if not left_row or left_actual is None:
                continue
            left_interval = _wilson_interval(
                int(left_row.get("last_on") or 0), int(left_row.get("out_of") or 0))
            for right_expected in expected_order[left_index + 1:]:
                right_row = oracle_by_name.get(str(right_expected))
                right_actual = _matching_gate(str(right_expected), actual["gates"])
                if not right_row or right_actual is None:
                    continue
                right_interval = _wilson_interval(
                    int(right_row.get("last_on") or 0),
                    int(right_row.get("out_of") or 0))
                if left_interval[0] > right_interval[1]:
                    supported_pairs.append((left_actual, right_actual))
        order_supported = all(
            positions.get(left, 10**9) < positions.get(right, -1)
            for left, right in supported_pairs)
    elif len(comparable) >= 2:
        order_supported = actual_order == comparable
    if len(comparable) >= 2 and not order_supported:
        differences.append(
            "gate order differs: engine=" + repr(actual_order) + ", oracle=" + repr(comparable)
        )
    expected_wait = float(oracle.get("typical_pr_wait_s") or 0.0)
    actual_wait = float(actual["typical_pr_wait_s"] or 0.0)
    if expected_wait and abs(actual_wait - expected_wait) > max(60.0, expected_wait * 0.35):
        differences.append(
            f"typical PR wait differs: engine={actual_wait:.1f}s, oracle={expected_wait:.1f}s"
        )
    expected_gates = oracle_rows
    if expected_gates:
        lead_name = str(expected_gates[0].get("check") or "")
        if lead_name and _matching_gate(lead_name, actual["gates"]) is None:
            differences.append(f"independent leading gate absent: {lead_name!r}")
    for row in expected_gates:
        expected_name = str(row.get("check") or "")
        actual_name = _matching_gate(expected_name, actual["gates"])
        if actual_name is None:
            if float(row.get("share") or 0.0) >= 0.05 and expected_name != lead_name:
                differences.append(f"frequent gate absent: {expected_name!r}")
            continue
        actual_gate = actual["gates"][actual_name]
        oracle_share = float(row.get("share") or 0.0)
        # The oracle population excludes commits whose independent job evidence
        # is unavailable.  Compare counts over that same eligible denominator;
        # the report still discloses the broader sampled-pr count separately.
        actual_share = (float(actual_gate["last_on"])
                        / max(1, observed_denominator or expected_completed))
        oracle_count = int(row.get("last_on") or 0)
        oracle_total = int(row.get("out_of") or expected_completed)
        actual_count = int(actual_gate["last_on"])
        actual_total = max(1, observed_denominator or expected_completed)
        oracle_interval = _wilson_interval(oracle_count, oracle_total)
        actual_interval = _wilson_interval(actual_count, actual_total)
        if (actual_interval[1] < oracle_interval[0]
                or oracle_interval[1] < actual_interval[0]):
            differences.append(
                f"gate share differs for {expected_name!r}: "
                f"engine={actual_share:.3f}, oracle={oracle_share:.3f}"
            )
        oracle_p50 = float(row.get("p50_s") or 0.0)
        actual_p50 = float(actual_gate["p50_s"] or 0.0)
        if oracle_p50 and abs(actual_p50 - oracle_p50) > max(120.0, oracle_p50 * 0.35):
            differences.append(
                f"gate p50 differs for {expected_name!r}: "
                f"engine={actual_p50:.1f}s, oracle={oracle_p50:.1f}s"
            )
    required = set((expected.get("human_review") or {}).get("findings_must_appear") or [])
    present = {str(row.get("pattern") or "") for row in findings.get("findings") or [] if isinstance(row, dict)}
    for pattern in sorted(required - present):
        differences.append(f"required finding absent: {pattern}")
    forbidden = set((expected.get("human_review") or {}).get("findings_must_not_appear") or [])
    for pattern in sorted(forbidden & present):
        differences.append(f"forbidden finding present: {pattern}")
    review = expected.get("human_review") or {}
    bottom_line = str(review.get("bottom_line_must_contain") or "")
    if bottom_line and bottom_line not in _bottom_line(report):
        differences.append(f"Bottom line does not contain reviewed text: {bottom_line!r}")
    for text in review.get("report_must_contain") or []:
        if str(text) not in report:
            differences.append(f"reviewed report text absent: {text!r}")
    for text in review.get("report_must_not_contain") or []:
        if str(text) in report:
            differences.append(f"forbidden report text present: {text!r}")
    reviewed_poles = [str(name) for name in review.get("rendered_pole_order") or []]
    if reviewed_poles:
        rendered_poles = _rendered_pole_order(report)
        if rendered_poles != reviewed_poles:
            differences.append(
                "rendered pole order differs: engine=" + repr(rendered_poles)
                + ", reviewed=" + repr(reviewed_poles))
    if recording is not None:
        with gzip.open(recording / "month-wide.json.gz", "rt", encoding="utf-8") as stream:
            month = json.load(stream)
        selected = {
            str(row.get("sha") or "")
            for row in (findings.get("pr_critical_path") or {}).get("chain_facts") or []
            if isinstance(row, dict)
        }
        selected_days = {
            max(
                (str(run.get("created_at") or "")
                 for run in row.get("runs") or [] if isinstance(run, dict)),
                default=str(row.get("created_at") or ""),
            )[:10]
            for row in month.get("pr_commits") or []
            if (isinstance(row, dict)
                and str(row.get("sha") or "") in selected
                and (row.get("created_at") or row.get("jobs")))
        }
        oracle_days = (len(selected_days) if selected_days
                       else int((oracle.get("sample") or {}).get("distinct_days") or 0))
        actual_days = int((findings.get("pr_critical_path") or {}).get(
            "sample_distinct_days") or 0)
        if actual_days < oracle_days:
            differences.append(
                f"sample day spread differs: engine={actual_days}, oracle={oracle_days}")
        incomplete = {
            str(row.get("sha") or "")
            for row in month.get("pr_commits") or []
            if isinstance(row, dict) and not bool(row.get("completed"))
        }
        for sha in sorted(incomplete & selected):
            differences.append(
                f"in-flight commit entered the completed-only sample: {sha}")
    return differences


def _recorded_required_checks(recording: Path) -> set[str]:
    """Read required-check names from recorded classic protection/rulesets."""
    api = recording / "api"
    if not api.is_dir():
        return set()

    def read_payload(path: Path) -> Any:
        if path.suffix == ".gz":
            with gzip.open(path, "rt", encoding="utf-8") as stream:
                return json.load(stream)
        return json.loads(path.read_text(encoding="utf-8"))

    default_branch = ""
    manifest_path = recording / "manifest.json"
    if manifest_path.is_file():
        manifest = load(manifest_path)
        repository = str(manifest.get("repository") or "")
        if repository:
            base = api / _fixture_name(f"repos/{repository}")
            for repo_path in (base, Path(str(base) + ".gz")):
                if not repo_path.is_file():
                    continue
                payload = read_payload(repo_path)
                if isinstance(payload, dict):
                    default_branch = str(payload.get("default_branch") or "")
                break
    names: set[str] = set()
    candidates = [
        path for path in api.iterdir()
        if path.is_file()
        and ("_protection" in path.name or "_rulesets_" in path.name)
        and (path.name.endswith(".json") or path.name.endswith(".json.gz"))
    ]
    for path in candidates:
        try:
            payload = read_payload(path)
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if "_rulesets_" in path.name:
            enforcement = str(payload.get("enforcement") or "")
            if enforcement and enforcement != "active":
                continue
            refs = (payload.get("conditions") or {}).get("ref_name") or {}
            if default_branch and isinstance(refs, dict):
                target = f"refs/heads/{default_branch}"
                includes = [str(value) for value in refs.get("include") or []]
                excludes = [str(value) for value in refs.get("exclude") or []]
                if (includes
                        and "~ALL" not in includes
                        and "~DEFAULT_BRANCH" not in includes
                        and not any(fnmatchcase(target, value) for value in includes)):
                    continue
                if ("~ALL" in excludes
                        or "~DEFAULT_BRANCH" in excludes
                        or any(fnmatchcase(target, value) for value in excludes)):
                    continue
        classic = (payload if "_protection_" in path.name
                   else payload.get("required_status_checks"))
        if isinstance(classic, dict):
            names.update(
                str(name) for name in classic.get("contexts") or [] if name)
            names.update(
                str(row.get("context") or "")
                for row in classic.get("checks") or [] if isinstance(row, dict)
            )
        for rule in payload.get("rules") or []:
            if not isinstance(rule, dict) or rule.get("type") != "required_status_checks":
                continue
            parameters = rule.get("parameters") or {}
            if not isinstance(parameters, dict):
                continue
            names.update(
                str(row.get("context") or "")
                for row in parameters.get("required_status_checks") or []
                if isinstance(row, dict)
            )
    return {name for name in names if name}


def _matches_required_job(job: dict[str, Any], required: str) -> bool:
    name = str(job.get("name") or "").strip()
    workflow = str(job.get("workflow") or "").strip()
    qualified = f"{workflow} / {name}" if workflow and name else name or workflow
    return (required in {name, qualified}
            or qualified.endswith(" / " + required)
            or required.endswith(" / " + name))


def _job_name_pattern(template: str) -> re.Pattern[str]:
    expression = re.compile(r"\$\{\{[^}]+\}\}")
    pieces: list[str] = []
    cursor = 0
    for match in expression.finditer(template):
        pieces.append(re.escape(template[cursor:match.start()]))
        pieces.append(r".+?")
        cursor = match.end()
    pieces.append(re.escape(template[cursor:]))
    return re.compile(
        r"^" + "".join(pieces) + r"(?: \([^)]*\))?(?: / .+)?$")


def _required_matches_job_template(
        workflow: str, template: str, required: str) -> bool:
    candidates = {required}
    prefix = workflow + " / "
    if workflow and required.startswith(prefix):
        candidates.add(required[len(prefix):])
    pattern = _job_name_pattern(template)
    return any(pattern.fullmatch(candidate) for candidate in candidates)


_MATRIX_NAME_EXPRESSION = re.compile(r"\$\{\{\s*matrix\.([\w.-]+)\s*\}\}")


def _literal_matrix_legs(matrix: Any) -> list[dict[str, Any]] | None:
    """Expand literal GitHub matrix axes, exclusions, and additions."""
    if not isinstance(matrix, dict):
        return None

    def literal(value: Any) -> bool:
        if isinstance(value, dict):
            return all(literal(item) for item in value.values())
        if isinstance(value, list):
            return all(literal(item) for item in value)
        return value is None or isinstance(value, (bool, int, float)) or (
            isinstance(value, str) and "${{" not in value)

    axes = {name: values for name, values in matrix.items()
            if name not in {"include", "exclude"}}
    include = matrix.get("include", [])
    exclude = matrix.get("exclude", [])
    if (not all(isinstance(values, list) and literal(values) for values in axes.values())
            or not all(isinstance(rows, list) and all(
                isinstance(row, dict) and literal(row) for row in rows
            ) for rows in (include, exclude))):
        return None

    # Bound static expansion to GitHub Actions' maximum jobs per matrix.
    if math.prod(len(values) for values in axes.values()) > 256 or len(include) > 256:
        return None
    originals = [dict(zip(axes, values)) for values in product(*axes.values())] if axes else []
    originals = [leg for leg in originals if not any(
        all(key in leg and leg[key] == value for key, value in row.items())
        for row in exclude
    )]
    legs = [dict(leg) for leg in originals]
    for row in include:
        targets = [index for index, original in enumerate(originals) if all(
            key not in original or original[key] == value for key, value in row.items()
        )]
        if targets:
            for index in targets:
                legs[index].update(row)
        else:
            legs.append(dict(row))
    return legs if len(legs) <= 256 else None


def _recorded_job_displays(job_id: str, job: dict[str, Any]) -> list[str]:
    template = str(job.get("name") or job_id)
    if (not _MATRIX_NAME_EXPRESSION.search(template)
            or "${{" in _MATRIX_NAME_EXPRESSION.sub("", template)):
        return [template]
    strategy = job.get("strategy")
    legs = _literal_matrix_legs(strategy.get("matrix")) if isinstance(strategy, dict) else None
    if legs is None:
        return [template]

    names = []
    for leg in legs:
        def substitute(match: re.Match[str]) -> str:
            value: Any = leg
            for key in match[1].split("."):
                if not isinstance(value, dict) or key not in value:
                    return match[0]
                value = value[key]
            if value is None:
                return ""
            if isinstance(value, bool):
                return str(value).lower()
            return str(value) if isinstance(value, (str, int, float)) else match[0]

        display = _MATRIX_NAME_EXPRESSION.sub(substitute, template)
        if "${{" in display:
            return [template]
        names.append(display)
    return list(dict.fromkeys(names))


def _recorded_gate_job_patterns(
        recording: Path,
        required_names: set[str],
) -> dict[str, list[re.Pattern[str]]]:
    """Derive required jobs and their `needs:` ancestors from the snapshot."""
    workflows = recording / "checkout" / ".github" / "workflows"
    patterns: dict[str, list[re.Pattern[str]]] = {}
    if not workflows.is_dir():
        return patterns
    paths = sorted([*workflows.glob("*.yml"), *workflows.glob("*.yaml")])
    for path in paths:
        try:
            payload = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), dict):
            continue
        workflow = str(payload.get("name") or path.relative_to(
            recording / "checkout").as_posix())
        jobs = payload["jobs"]
        displays = {
            str(job_id): _recorded_job_displays(str(job_id), row)
            for job_id, row in jobs.items() if isinstance(row, dict)
        }
        needed_by: dict[str, list[str]] = {}
        for job_id, row in jobs.items():
            if not isinstance(row, dict):
                continue
            needs = row.get("needs")
            needed_by[str(job_id)] = (
                [str(value) for value in needs]
                if isinstance(needs, list)
                else [str(needs)] if needs else []
            )
        selected = {
            job_id for job_id, names in displays.items()
            if any((_matches_required_job(
                        {"workflow": workflow, "name": display}, required)
                    or _required_matches_job_template(
                        workflow, display, required))
                for display in names for required in required_names)
        }
        pending = list(selected)
        while pending:
            job_id = pending.pop()
            for dependency in needed_by.get(job_id, []):
                if dependency in displays and dependency not in selected:
                    selected.add(dependency)
                    pending.append(dependency)
        if selected:
            patterns[workflow] = [
                _job_name_pattern(display) for job_id in sorted(selected)
                for display in displays[job_id]
            ]
    return patterns


# A short job that only collects others is not what a PR waits on (#491).
_COLLECTOR_MAX_P50_S = 60.0


def _recorded_collector_checks(recording: Path, month: dict[str, Any]) -> set[str]:
    """Name the recorded checks of short jobs that `needs:` two or more jobs.

    The workflow snapshot supplies each job's `needs:`; the month recording
    supplies its timings. A job is a collector when it needs at least two jobs
    and its recorded P50 duration is under 60 s.
    """
    workflows = recording / "checkout" / ".github" / "workflows"
    if not workflows.is_dir():
        return set()
    candidates: dict[tuple[str, str], list[re.Pattern[str]]] = {}
    for path in sorted([*workflows.glob("*.yml"), *workflows.glob("*.yaml")]):
        try:
            payload = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), dict):
            continue
        workflow = str(payload.get("name") or path.relative_to(
            recording / "checkout").as_posix())
        for job_id, row in payload["jobs"].items():
            if not isinstance(row, dict):
                continue
            needs = row.get("needs")
            if not isinstance(needs, list) or len({str(value) for value in needs}) < 2:
                continue
            candidates[(workflow, str(job_id))] = [
                _job_name_pattern(display)
                for display in _recorded_job_displays(str(job_id), row)
            ]
    if not candidates:
        return set()
    durations: dict[tuple[str, str], list[float]] = {key: [] for key in candidates}
    names: dict[tuple[str, str], set[str]] = {key: set() for key in candidates}
    # A month repeats a few hundred job names across 10^5 job rows: match each
    # (workflow, name) once, and time only the rows of a candidate.
    matches: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for commit in month.get("pr_commits") or []:
        if not isinstance(commit, dict):
            continue
        for job in commit.get("jobs") or []:
            if not isinstance(job, dict) or job.get("conclusion") == "skipped":
                continue
            workflow = str(job.get("workflow") or "").strip()
            name = str(job.get("name") or "").strip()
            keys = matches.get((workflow, name))
            if keys is None:
                keys = matches[(workflow, name)] = [
                    key for key, patterns in candidates.items()
                    if key[0] == workflow and any(pattern.fullmatch(name) for pattern in patterns)
                ]
            if not keys:
                continue
            try:
                seconds = (
                    datetime.fromisoformat(str(job["completed_at"]).replace("Z", "+00:00"))
                    - datetime.fromisoformat(str(job["started_at"]).replace("Z", "+00:00"))
                ).total_seconds()
            except (KeyError, TypeError, ValueError):
                continue
            for key in keys:
                durations[key].append(seconds)
                names[key].add(f"{workflow} / {name}" if workflow and name else name)
    return {
        name for key, values in durations.items()
        if values and statistics.median(values) < _COLLECTOR_MAX_P50_S
        for name in names[key]
    }


def _oracle_for_engine_span(recording: Path, findings: dict[str, Any]) -> dict[str, Any]:
    """Recompute independent facts over the same public sample definition.

    The month recording is broader than the engine's bounded candidate walk.
    Comparing a five-day engine sample with a 30-day oracle, or comparing
    required/reachable checks with every terminal bookkeeping job, creates a
    definition mismatch rather than an implementation check.
    """
    with gzip.open(recording / "month-wide.json.gz", "rt", encoding="utf-8") as stream:
        month = json.load(stream)
    critical = findings.get("pr_critical_path") or {}
    first = str(critical.get("sample_span_first") or "")
    last = str(critical.get("sample_span_last") or "")
    def latest_attempt_view(source: dict[str, Any]) -> dict[str, Any]:
        """Rebuild each workflow at its latest recorded run, independently."""
        runs = [run for run in source.get("runs") or [] if isinstance(run, dict)]
        if not runs:
            return dict(source)
        by_workflow: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        for index, run in enumerate(runs):
            by_workflow.setdefault(str(run.get("workflow") or ""), []).append(
                (index, run))
        chosen = {
            max(rows, key=lambda pair: (
                str(pair[1].get("created_at") or pair[1].get("updated_at") or ""),
                pair[0],
            ))[0]
            for rows in by_workflow.values()
        }
        key_to_index = {
            str(run.get("run_key")): index
            for index, run in enumerate(runs) if run.get("run_key")
        }
        jobs_by_run: dict[int, list[dict[str, Any]]] = {
            index: [] for index in range(len(runs))
        }
        for job in source.get("jobs") or []:
            if not isinstance(job, dict):
                continue
            tagged = key_to_index.get(str(job.get("run_key") or ""))
            candidates = [
                index for index, run in enumerate(runs)
                if str(run.get("workflow") or "") == str(job.get("workflow") or "")
            ]
            if tagged is not None:
                selected = tagged
            elif candidates:
                job_end = str(job.get("completed_at") or job.get("started_at") or "")
                selected = min(candidates, key=lambda index: (
                    abs((datetime.fromisoformat(
                        str(runs[index].get("updated_at") or runs[index].get("created_at"))
                        .replace("Z", "+00:00"))
                         - datetime.fromisoformat(job_end.replace("Z", "+00:00")))
                        .total_seconds())
                    if job_end and (runs[index].get("updated_at")
                                    or runs[index].get("created_at"))
                    else float("inf"),
                    index,
                ))
            else:
                continue
            jobs_by_run[selected].append(job)
        row = dict(source)
        row["runs"] = [run for index, run in enumerate(runs) if index in chosen]
        row["jobs"] = [job for index in chosen for job in jobs_by_run[index]]
        return row

    required_names = _recorded_required_checks(recording)
    in_span = []
    for source in month.get("pr_commits") or []:
        if not isinstance(source, dict):
            continue
        created = str(source.get("created_at") or "")
        if (first and created < first) or (last and created > last):
            continue
        in_span.append(latest_attempt_view(source))

    sample_count = int(critical.get("sampled_pr_count") or 0)
    if critical.get("sample_job_list_cap_hit"):
        sample_count = max(
            0, sample_count - int(critical.get("sample_partial_count") or 0)
        )
    # Path-conditional required checks can describe disjoint PR types.  The
    # representative walk scopes only to a required name that can actually
    # supply its requested complete population; a four-commit release gate
    # must not replace an 86-commit ordinary-PR sample.  Re-derive that choice
    # from recording jobs rather than accepting the engine's selected SHAs.
    required_counts = {
        name: sum(
            any(_matches_required_job(job, name)
                for job in source.get("jobs") or [] if isinstance(job, dict))
            for source in in_span
        )
        for name in required_names
    }
    representative_count = max(required_counts.values(), default=0)
    requested_count = min(sample_count or representative_count, representative_count)
    representative_required: set[str] = set()
    representative_sources = list(in_span)
    for name, _count in sorted(
            required_counts.items(), key=lambda item: (-item[1], item[0])):
        candidates = [
            source for source in representative_sources
            if any(_matches_required_job(job, name)
                   for job in source.get("jobs") or [] if isinstance(job, dict))
        ]
        if len(candidates) < requested_count:
            continue
        representative_required.add(name)
        representative_sources = candidates
    gate_patterns = _recorded_gate_job_patterns(
        recording, representative_required)
    eligible = []
    for source in in_span:
        jobs = [job for job in source.get("jobs") or [] if isinstance(job, dict)]
        if (representative_required
                and not all(any(_matches_required_job(job, name) for job in jobs)
                            for name in representative_required)):
            continue
        if (representative_required
                and any(any(_matches_required_job(job, name) for job in jobs)
                        for name in required_names - representative_required)):
            continue
        row = dict(source)
        if representative_required:
            row["jobs"] = [
                job for job in jobs
                if (any(pattern.fullmatch(str(job.get("name") or ""))
                        for pattern in gate_patterns.get(
                            str(job.get("workflow") or ""), []))
                    or any(_matches_required_job(job, name)
                           for name in representative_required))
            ]
            included_workflows = {
                str(job.get("workflow") or "") for job in row["jobs"]
            }
            row["runs"] = [
                run for run in source.get("runs") or []
                if isinstance(run, dict)
                and str(run.get("workflow") or "") in included_workflows
            ]
        eligible.append(row)
    commits = sorted(
        eligible, key=lambda row: str(row.get("created_at") or ""), reverse=True
    )[:sample_count or None]
    scoped = dict(month)
    scoped["pr_commits"] = commits

    oracle_path = Path(__file__).with_name("oracle.py")
    spec = importlib.util.spec_from_file_location("golden_span_oracle", oracle_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # The comparison aligns only the public timestamp span and bounded sample
    # size. Commit identities, eligible jobs, check names, completion times, and
    # each commit's gate all come from the recording, so the engine cannot
    # provide its own answer to the oracle. Every recording credits the job that
    # finishes last, the real-finish-order definition the engine uses (#491),
    # passing over short collector jobs to the last check they waited on.
    return module.compute(
        scoped, bookkeeping_cutoff_s=0, gate_by_completion=True,
        collector_checks=_recorded_collector_checks(recording, month),
    )
