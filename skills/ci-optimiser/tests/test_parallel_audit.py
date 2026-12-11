"""End-to-end contracts for concurrent observations, experiment gates and trusted timing refresh."""
import copy
from datetime import datetime, timezone, timedelta
from pathlib import Path
import sys
import json
import subprocess
import time
from unittest.mock import patch
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import audit_experiments
import audit_findings
import audit_research
import audit_scorecard
import audit_signals
import import_shard_trial
import refresh_shard_weights
import run_parallel_audit


class AuditTest(unittest.TestCase):
    def test_advisory_survives_outside_ranked_findings(self):
        item = dict(pattern="OPT48", advisory=True, measured_evidence={"runs": 120})
        with tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory)
            (scratch / "ci-speedup.json").write_text(json.dumps({"findings": [item]}))
            with patch.object(run_parallel_audit, "invoke"):
                report = run_parallel_audit.engine("ci-speedup", scratch, None, scratch, 5)
        self.assertEqual(audit_findings.merge(report["rows"]), [])
        self.assertEqual(report["advisories"][0]["advisory"], True)
        self.assertEqual(report["advisories"][0]["measured_evidence"], {"runs": 120})

    def test_security_coverage_is_preserved_and_marks_gaps(self):
        note = {"workflow_file": "ci.yml", "reason": "computed workflow ref"}
        for notes, drops in [([], []), ([note], []), ([], [note])]:
            payload = {"findings": [], "coverage_notes": notes, "dropped_matches": drops,
                       "suppressed_findings": [note]}
            with tempfile.TemporaryDirectory() as directory, patch.object(run_parallel_audit, "invoke"):
                scratch = Path(directory)
                (scratch / "ci-secure.json").write_text(json.dumps(payload))
                report = run_parallel_audit.engine("ci-secure", scratch, "test/repo", scratch, 5)
            self.assertEqual(report["coverage_notes"], notes)
            self.assertEqual(report["dropped_matches"], drops)
            self.assertEqual(bool(report["gaps"]), bool(notes or drops))

    def test_core_without_site_packages_keeps_text_and_empty_inventory(self):
        script = Path(run_parallel_audit.__file__)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for path in (None, "Jenkinsfile"):
                if path:
                    (root / path).write_text('changeset "src/*"')
                output = subprocess.run([sys.executable, "-S", str(script), "--root", directory],
                                        capture_output=True, check=True)
                report = json.loads(output.stdout)
                self.assertEqual(report["tasks"]["configuration"]["status"], "ok")
                if path:
                    self.assertEqual(report["findings"][0]["pattern_family"], "path-selection")

    def test_yaml_inspection_keeps_duplicate_errors_local(self):
        paths = [".github/workflows/a.yml", ".gitlab-ci.yml", "azure-pipelines.yml"]
        sources = {paths[0]: "on: push\njobs: {}\njobs: {}\n", paths[1]: "job:\n  parallel: 4\n"}
        sources[paths[2]] = "jobs:\n- job: build\n  strategy:\n    matrix:\n      leg: {1: a, '1': b}\n"
        report = run_parallel_audit.configuration({"found": {"ci": paths}}, sources, Path("."), [])
        self.assertTrue(any(paths[2] in gap for gap in report["gaps"]))
        self.assertTrue(any(paths[0] in gap and "DuplicateKey" in gap for gap in report["gaps"]))
        self.assertEqual(report["rows"][0][0][0], "gitlab_ci")

    def test_provider_telemetry_requires_matching_reviewed_runs(self):
        script = Path(run_parallel_audit.__file__)
        run = dict(event="push", run_id=1, attempt=1, platform="linux", version="3",
                   revision="abc", workflow="ci", configuration="default", result="success")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".gitlab-ci.yml").write_text("test:\n  script: pytest\n")
            for observations, missing in [([], True), ([run], True), ([dict(run, provider="gitlab_ci")], False)]:
                evidence = root / "reviewed.json"
                evidence.write_text(json.dumps({"schema": "ci-audit-input/1", "runs": observations}))
                output = subprocess.check_output([sys.executable, str(script), "--root", directory,
                                                  "--evidence", str(evidence)])
                report = json.loads(output)
                self.assertEqual(any("gitlab_ci" in gap and "telemetry" in gap for gap in report["gaps"]), missing)
                self.assertEqual(report["status"], "partial" if missing else "complete")

    def test_timed_out_engine_cannot_write_after_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            driver = root / "driver.py"
            child = root / "child.py"
            child.write_text("import time\nfrom pathlib import Path\n"
                             "Path('started').touch()\ntime.sleep(1.8)\nPath('late').touch()\n")
            driver.write_text("import subprocess,sys,time\n"
                              "subprocess.Popen([sys.executable,'child.py'])\ntime.sleep(10)\n")
            result = run_parallel_audit.execute(
                {"driver": lambda: run_parallel_audit.invoke(driver, [], root, 1)}, 1)
            self.assertEqual(result["driver"]["status"], "failed")
            self.assertTrue((root / "started").exists())
            time.sleep(1.2)
            self.assertFalse((root / "late").exists())

    def test_independent_tasks_overlap_and_errors_survive(self):
        barrier = threading.Barrier(2)
        def rendezvous():
            return barrier.wait(timeout=5)
        def broken():
            raise ValueError("broken")
        result = run_parallel_audit.execute({"a": rendezvous, "b": rendezvous, "c": broken}, 2)
        self.assertEqual([row["status"] for row in result.values()], ["ok", "ok", "failed"])

    def test_cross_engine_cause_carries_both_proofs_and_stable_id(self):
        finding = dict(pattern="OPT28", workflow_file="ci.yml", affected_jobs=["test"], line=21,
                       measured_evidence={"run": 20}, fix_strategy="limit-fetch")
        scored = {"ci_score": {"checks": [dict(check_id="ci.checkout.shallow-clone", state="fail",
                                               files=["ci.yml"], evidence="deep checkout")]}}
        def records():
            return audit_findings.merge([*audit_findings.engine_rows("ci-speedup", {"findings": [finding]}),
                                         *audit_findings.engine_rows("ci-score", scored)])
        before, = records()
        finding["line"] += 100
        after, = records()
        self.assertEqual(before["id"], after["id"])
        self.assertEqual(after["dimensions"], ["hygiene", "latency"])
        self.assertIn("measured", [row["class"] for row in after["evidence"]])

    def test_semantic_step_identity_survives_comments_and_unrelated_steps(self):
        source = "on: push\njobs:\n  test:\n    steps:\n      - id: checkout\n        uses: actions/checkout@v4\n"
        documents = [source, "# comment\n" + source.replace("      - id:", "      - run: date\n      - id:")]
        records = []
        for doc in documents:
            path = ".github/workflows/ci.yml"
            config = run_parallel_audit.configuration({"found": {"ci": [path]}}, {path: doc}, Path("."), [])
            ranges = config["locations"][path]
            line = next(i for i, value in enumerate(doc.splitlines(), 1) if "uses: " in value)
            row = audit_findings.observation("ci-speedup", "OPT28", "ci.yml", {"line": line}, job="test")
            record, = audit_findings.merge([row], {"ci.yml": ranges})
            records.append(record)
        self.assertEqual(records[0]["step"], "checkout#1")
        self.assertEqual(records[0]["id"], records[1]["id"])

    def test_freshness_is_typed_and_scoped(self):
        now = datetime.now(timezone.utc)
        def record(key):
            url = ("https://docs.github.com/en/actions/reference/limits" if key.endswith("limits")
                   else "https://pypi.org/project/pytest-xdist/")
            return {"url": url, "fact": "observed", "checked_at": now.isoformat()}
        keys = ["github.actions.runner_limits", "pytest_xdist.stable_version"]
        with tempfile.TemporaryDirectory() as d:
            cache = Path(d)
            first = audit_research.research(keys, cache, record, now=now)
            self.assertEqual({v["status"] for v in first.values()}, {"refreshed"})
            later = audit_research.research(keys, cache, now=now + timedelta(hours=25))
            self.assertEqual([later[k]["status"] for k in keys], ["refresh_required", "cached"])
            bad = lambda k: {**record(k), "url": "https://pypi.org/project/unrelated/"}
            self.assertEqual(audit_research.research(keys[1:], cache, bad, force=True,
                                                     now=now)[keys[1]]["status"], "refresh_failed")

    def test_capacity_and_comparable_variants(self):
        capacity = dict(provider_concurrency_limit=20, reserved_non_ci_capacity=2,
                        expected_parallel_workflows=2, expected_simultaneous_prs=2,
                        test_parallelism_target=16, versions=2)
        self.assertEqual(audit_scorecard.capacity(capacity)["recommended_matrix_width"], 8)
        policy = dict(baseline="8x4", matrix_widths={"8x4": 16, "4x4": 8}, variants=["linux/3"],
                      event="push", workflow="ci", revision="a", min_runs=2, p95_tolerance_s=0,
                      org_queue_tolerance_s=1, flake_tolerance=0)
        runs = [dict(event="push", workflow="ci", revision="a", attempt=1, platform="linux", version="3",
                     configuration=cfg, run_id=i, critical_path_s=wall, jobs_complete=True, org_queue_s=1,
                     coverage_equivalent=True, failures_visible=True, flake_rate=0,
                     tests=[dict(id="required", result="pass")],
                     jobs=[dict(shard=j+1, execution_s=40, setup_s=5, queue_s=1, start_s=10, end_s=60)
                           for j in range(policy["matrix_widths"][cfg])])
                for cfg, wall in (("8x4", 55), ("4x4", 51)) for i in range(2)]
        self.assertEqual(audit_experiments.compare(policy, runs)["configuration"], "4x4")
        runs[-1]["tests"] = []
        self.assertEqual(audit_experiments.compare(policy, runs)["status"], "hold")
        runs[-1]["tests"] = runs[0]["tests"]
        runs[-1]["jobs"].pop()
        self.assertEqual(audit_experiments.compare(policy, runs)["status"], "hold")
        runs[0]["coverage_equivalent"] = False
        self.assertEqual(audit_experiments.compare(policy, runs)["status"], "hold")

    def test_attention_and_occupancy(self):
        run = dict(event="push", workflow="ci", revision="a", platform="linux", version="3.10",
                   configuration="4x4", run_id=1, attempt=1, observed_at="2026-12-10", result="failure",
                   checks=[dict(name="a", same_result_id="x", advisory=False), dict(name="b", same_result_id="x",
                         advisory=True, required=True, annotations=50)], superseded_notification=True,
                   jobs_complete=True, jobs=[dict(name=k, shard=k, start_s=10, end_s=15, execution_s=1,
                        setup_s=3, cache_write_key="abc", install_s=2, resource_headroom=True,
                        independent_fast_gate=True) for k in ("a", "b")],
                   tests=[dict(id="t", result="fail", owner="oncall")])
        rerun = {**run, "run_id": 2, "result": "success", "tests": [dict(id="t", result="pass")]}
        card, = audit_scorecard.scorecard([run, rerun])
        self.assertEqual((card["slot_peak"], card["total_runner_seconds"]), (4, 20))
        self.assertEqual((card["duplicate_check_count"], card["advisory_required_count"]), (1, 1))
        self.assertIsNone(card["critical_path_p95"])
        self.assertEqual(card["flakes"][0]["incidence_rate"], .5)
        self.assertEqual(card["same_sha_flip_rate"], 1)
        self.assertEqual(len({key[5] for key, _ in audit_signals.measured_signals([run])}), 6)

    def test_admission_paths_and_native_parallel_sites(self):
        workflow = {"on": {"push": {"paths": ["docs/**"]}, "pull_request": {}}, "jobs": {"required": {}}}
        self.assertFalse(list(audit_signals.required_paths("ci", workflow, ["required"])))
        workflow["on"]["pull_request"] = {"paths-ignore": ["docs/**"]}
        self.assertEqual(len(list(audit_signals.required_paths("ci", workflow, ["required"]))), 1)
        for provider, config, source, cause in (
            ("gitlab_ci", {"test": {"rules": [{"changes": ["src/*"]}]}}, "", "path-selection"),
            ("circleci", {"jobs": {"t": {"steps": [{"save_cache": {}}]}}}, "", "cache-producer"),
            ("buildkite", {"steps": [{"concurrency_group": "release"}]}, "", "serialized-lane"),
            ("azure_pipelines", {"pr": {"paths": {"include": ["src"]}}}, "", "path-selection"),
            ("jenkins", None, 'changeset "src/*"', "path-selection")):
            self.assertIn(cause, [k[5] for k, _ in audit_signals.non_github(provider, "ci", config, source)])
        for provider, config in [("gitlab_ci", {"tests": {"parallel": 4}}),
               ("circleci", {"jobs": {"tests": {"parallelism": 4}}}),
               ("azure_pipelines", {"jobs": [{"job": "tests", "strategy": {"parallel": 4}}]}),
               ("buildkite", {"steps": [{"key": "tests", "parallelism": 4}]}), ("jenkins", None)]:
            with self.subTest(provider=provider):
                self.assertTrue(list(audit_signals.non_github(provider, "ci", config, "parallel {")))

    def test_weight_refresh_is_bound_to_trusted_test_inventory(self):
        ids = [k+"::t" for k in "abcd"]
        policy = dict(schema="ci-shard-refresh/1", inventory={"linux": ids}, changed_tests=ids,
                      shards=2, trusted_successful_run_ids=list(range(20)), revision="a",
                      repository="owner/repo", configuration="2x4")
        old = dict.fromkeys("abcd", 1)
        legs = [dict(run_id=i, attempt=1, revision="a", repository="owner/repo", configuration="2x4",
                 variant="linux", shard=s+1, shard_count=2, exit_code=0, test_wall_s=24,
                 tests={t:dict(duration_s=10 if t[0] in "ac" else 1, outcome="passed") for t in ids[s::2]})
                for i in range(20) for s in range(2)]
        self.assertEqual(refresh_shard_weights.propose(policy, legs, old)["status"], "propose")
        self.assertEqual(refresh_shard_weights.propose({**policy,"trusted_successful_run_ids":[]},[],old)["status"],"hold")
        with self.assertRaisesRegex(ValueError, "missing shard"):
            refresh_shard_weights.propose(policy, legs[:-1], old)
        with self.assertRaisesRegex(ValueError, "exit status"):
            refresh_shard_weights.propose(policy, [{**legs[0], "exit_code": 3}], old)
        bad = copy.deepcopy(legs)
        bad[0]["tests"].pop(ids[0])
        with self.assertRaisesRegex(ValueError, "inventory changed"):
            refresh_shard_weights.propose(policy, bad, old)
        mixed = copy.deepcopy(legs)
        for leg in mixed:
            if leg["run_id"] < 11 and ids[0] in leg["tests"]:
                leg["tests"][ids[0]] = {"outcome": "skipped", "duration_s": .001}
        mixed_report = refresh_shard_weights.propose(policy, mixed, old)
        self.assertEqual(mixed_report["candidate"], refresh_shard_weights.propose(policy, legs, old)["candidate"])
        self.assertEqual(mixed_report["skipped_observations"]["linux"][ids[0]], 11)
        for leg in legs:
            for case in leg["tests"].values():
                case["outcome"] = "skipped"
        self.assertEqual(refresh_shard_weights.propose(policy, legs, old)["status"], "hold")

    def test_weight_review_predicts_the_split_ci_plans(self):
        # Heavy file: two measured cases on their own parts, its other 30 s in two
        # 15 s chunks; a new unweighted file joins the lightest part, like CI.
        weights = {"heavy.py": 120, "heavy.py::t0": 50, "heavy.py::t2": 40, "light.py": 15}
        timings = {"heavy.py::t0": 50, "heavy.py::t1": 1, "heavy.py::t2": 40,
                   "light.py::a": 15, "new.py::x": 5}
        self.assertEqual(refresh_shard_weights.predicted_times(timings, weights, 3), [50, 45, 16])

    def test_trial_import_requires_every_provider_leg(self):
        run = dict(event="workflow_dispatch", path=".github/workflows/shard-experiment.yml", run_attempt=1,
                   status="completed", id=1, head_branch="main", head_sha="abc", updated_at="today",
                   repository={"full_name":"owner/repo"}, conclusion="success")
        jobs, artifacts = [], []
        for version in ("3.10", "3.x"):
            for i in (1, 2):
                jobs.append(dict(name=f"trial ({version}, 2x4, {i})", run_id=1, run_attempt=1,
                                 head_sha="abc", steps=[]))
                artifacts.append(dict(configuration="2x4", variant="ubuntu-latest/"+version, shard=i,
                                      shard_count=2, revision="abc", run_id="1", repository="owner/repo",
                                      attempt=1, tests={str(i): {"outcome":"passed"}}))
        repo = {"full_name": "owner/repo", "default_branch": "main"}
        run["head_repository"] = {"full_name": "owner/repo"}
        with self.assertRaisesRegex(ValueError, "default branch"):
            import_shard_trial.convert({**run, "head_branch": "experimental"}, jobs, artifacts, repo)
        rows = import_shard_trial.convert(run, jobs, artifacts, repo)["runs"]
        self.assertEqual([len(row["tests"]) for row in rows], [2, 2])
        self.assertIsNone(rows[0]["critical_path_s"])
        with self.assertRaisesRegex(ValueError, "incomplete"):
            import_shard_trial.convert(run, jobs, artifacts[:-1], repo)
        # The 16x4 topology CI now runs: every one of its 32 legs must import.
        jobs16, artifacts16 = [], []
        for version in ("3.10", "3.x"):
            for i in range(1, 17):
                jobs16.append(dict(name=f"trial ({version}, 16x4, {i})", run_id=1, run_attempt=1,
                                   head_sha="abc", steps=[]))
                artifacts16.append(dict(configuration="16x4", variant="ubuntu-latest/"+version, shard=i,
                                      shard_count=16, revision="abc", run_id="1", repository="owner/repo",
                                      attempt=1, tests={f"{version}-{i}": {"outcome": "passed"}}))
        rows16 = import_shard_trial.convert(run, jobs16, artifacts16, repo)["runs"]
        self.assertEqual([row["configuration"] for row in rows16], ["16x4", "16x4"])
        self.assertEqual([len(row["jobs"]) for row in rows16], [16, 16])
        self.assertEqual([len(row["tests"]) for row in rows16], [16, 16])
        with self.assertRaisesRegex(ValueError, "incomplete"):
            import_shard_trial.convert(run, jobs16, artifacts16[:-1], repo)
