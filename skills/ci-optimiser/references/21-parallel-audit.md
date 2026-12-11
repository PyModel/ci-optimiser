# Parallel audit and topology experiments

Run [the audit](../scripts/run_parallel_audit.py) from the installed bundle. The target checkout is read-only. Direct stdout to a private location outside the target. The hosted engines retain their native collectors and isolated Python imports. Discovery supplies the workflow inventory and source to the structural pass. The legacy engines still inspect files themselves. A failed engine makes the command nonzero and leaves the other results available. Missing telemetry and stale research produce explicit gaps.

```sh
python3 scripts/run_parallel_audit.py --root /path/to/checkout --repo OWNER/REPO \
  --evidence /private/input.json --cache /private/research > /private/report.json
```

Omit `--repo` for offline inspection. Use `--workers 1` for serial comparisons. A reviewed host executable supplied as `--research-helper /absolute/path` receives one public category key as its only argument and returns JSON with `fact`, HTTPS `url` and UTC ISO-8601 `checked_at`. It should use the host's approved tools and read the primary page. The [manifest](research-freshness.json) sets each category's validity window and permitted sources. If a lookup is unavailable, the host can complete research separately. Treat technical compatibility, pricing, and account-specific entitlements separately.

## Interpreting evidence

Every finding has a provider, workflow file, job or scope, pattern family, root cause, stable ID and evidence list. The same checkout-depth finding from speed and score gets one recommendation. A credentials problem on that checkout is a separate cause. Evidence classes are measured, statically verified, provider-documented, inferred and experimental hypothesis. Measured waste does not establish the savings from a proposed change. Inspect high attention cost as well as correctness priority. Compare capacity, latency, cost, reliability and attention separately.

GitLab CI, CircleCI, Buildkite and Azure expose parallelism through provider-native mappings. Jenkins declarative parallel/matrix markers need confirmation against the expanded pipeline. Resolve dynamic includes, runner limits and admission rules from that provider before changing a pipeline. Absolute epoch job timestamps permit peak slot and slot-time calculations across overlapping runs in a cohort. A cohort's peak is a lower bound on organization usage.

A minimal optional input follows. Only declare verified settings and reserve slots across all other concurrent workflows.

```json
{"schema":"ci-audit-input/1","required_checks":["ci"],
 "capacity":{"provider_concurrency_limit":20,"reserved_non_ci_capacity":2,
 "expected_parallel_workflows":2,"expected_simultaneous_prs":2,"versions":2,
 "test_parallelism_target":16}}
```

Here other workflows consume two slots. Eight slots remain per PR, or four concurrent shards on each Python. A budget below the number of platforms needs waves; preserve every variant. GitHub documented Free/Pro/Team/Enterprise standard-hosted caps of 20/40/60/500, default listed cache storage of 10 GB and repository limits of 200 uploads and 1,500 downloads per minute on 2026-12-10. Refresh these before using them. [Actions limits](https://docs.github.com/en/actions/reference/limits)

Optional `runs` is a list of objects keyed by run_id, attempt, revision, event, workflow, configuration, platform and version, with result and observed_at. Supply `critical_path_s` only from revision receipt to the authoritative outcome. Job records support absolute start_s/end_s, queue_s, setup_s, execution_s, teardown_s, cache (hit/miss/not_applicable), shard and name. Set jobs_complete only for a complete inventory. For attention findings supply checks with name, same_result_id, advisory, required, annotations and run-level superseded_notification or superseded_compute_s. Separate duplicate names from proven duplicate results. Test outcomes use id/result (pass/fail/skip), optional owner and environmental correlation. Keep failures and cancellations; repair flakes at source. Missing outcomes and unknown timings cannot certify a rollout.

## Preserve admission and diagnose fan-out

On supersedable PRs use a PR-specific group and cancellation. For independent main/merge candidates use per-run groups. A serialized lane with `queue: max` keeps 100 pending entries and disallows `cancel-in-progress: true`. Check the overflow policy before relying on retention. The default single pending entry is replaced even when the active run cannot be cancelled. [GitHub concurrency](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)

Run required workflows for every eligible PR and merge candidate. Move path selection into a change-detection job and require a stable aggregate with `if: always()`. Check the change-detection job succeeded first. For each required domain accept exactly (needed=true, result=success) or (needed=false, result=skipped). Fail every other combination, including missing output. Verify branch/ruleset requirements before removing a fan-in. This repository's primary aggregate reads the checked-in job budget and approval scripts and needs its checkout.

For competing cache writers supply the resolved cache_write_key and measured install_s. Benchmark setup-python's existing pip/wheel reuse before adding a trusted producer. Compare producer wait, cold/warm restores, saves and total runner use. Limit consumers to restore access and keep untrusted publishers away from trusted reads. For short independent gates supply independent_fast_gate and resource_headroom only after profiling CPU and memory. Limit the number of simultaneous commands and wait for every PID, with a named exit status for each failure.

```bash
set -euo pipefail
names=(lint types)
python -m ruff check . & lint_pid=$!
python -m mypy . & types_pid=$!
pids=("$lint_pid" "$types_pid")
failed=0
for i in "${!pids[@]}"; do
  if ! wait "${pids[i]}"; then
    printf '%s failed\n' "${names[i]}" >&2
    failed=1
  fi
done
exit "$failed"
```

## Collect and compare shard trials

The repository's optional workflow benchmarks 8×4, 4×4, 4×bounded-auto and 2×4 on both Python versions. Keep the main workflow's 2×8×4 topology until a representative comparison wins. Record at least 20 independent runs per configuration where feasible, at one revision, on comparable runners, cache and load cohorts. Include failed trials and same-SHA reruns in the reliability analysis. Record the resolved Python and runner image so drift across a rolling alias can be ruled out. Never use a diagnostic trial's completion as authoritative push-to-green.

Obtain the authenticated run JSON and the complete paginated job list plus that attempt's artifacts. Example read-only collection for one previously authorized run:

```sh
gh api "repos/$repo" > repository.json
gh api "repos/$repo/actions/runs/$id" > run.json
gh api --paginate --slurp "repos/$repo/actions/runs/$id/attempts/1/jobs?per_page=100" > jobs.json
gh run download "$id" --repo "$repo" --dir artifacts
python3 scripts/import_shard_trial.py --repository repository.json --run run.json --jobs jobs.json --artifacts artifacts > observations.json
```

The [trial importer](../scripts/import_shard_trial.py) joins version/shard receipts, job boundaries, cache and test results. Pass each file with a repeated `--observations observations.json` argument. This preserves a separate input size bound for each trial. Review platform inventories, required checks, failure visibility, same-SHA flake rates and organization queue telemetry separately. Record critical_path_s, org_queue_s, flake_rate, coverage_equivalent and failures_visible only after that review. For cancelled or missing artifacts preserve the provider record and mark the experiment incomplete. Withhold the rollout if a configuration's measurements are incomplete.

Set `experiment` in the audit input to a reviewed policy, for example:

```json
{"baseline":"8x4","matrix_widths":{"8x4":16,"4x4":8,"4xauto":8,"2x4":4},
 "variants":["ubuntu-latest/3.10","ubuntu-latest/3.x"],"event":"workflow_dispatch",
 "workflow":".github/workflows/shard-experiment.yml","revision":"FULL_SHA",
 "objective":"critical_path_s","min_runs":20,"p95_tolerance_s":0,
 "org_queue_tolerance_s":0,"flake_tolerance":0,"setup_multiple":3}
```

Set the objective and tolerances before collecting results. Use total_runner_s for a runner-use objective. The three-times-setup hint is tunable. An added outer shard must reduce the slowest shard by more than the added queue/setup cost. Every eligible candidate must preserve coverage, failure visibility, tail latency and flake tolerance. A measured target is then capped by the organization slot budget.

## Review timing weights

Use the [weight evaluator](../scripts/refresh_shard_weights.py) with an independently collected inventory for **each** expected platform/version. Bind trusted_successful_run_ids to successful first attempts from the exact repository, workflow, default branch and revision using provider metadata. Never trust an artifact's claim about its own run. The policy fields are schema (`ci-shard-refresh/1`), repository, revision, configuration, shards, trusted_successful_run_ids, inventory (variant → full node ID list) and changed_tests. Keep only artifacts from this one topology in the input directory.

```sh
python3 scripts/refresh_shard_weights.py --policy policy.json \
  --committed .github/shard_weights.json --artifacts artifacts > weight-review.json
```

A proposal needs 20 trusted runs, at least 90% measured changed-test coverage per applicable variant, identical complete inventories and at least 5% predicted slowest-shard improvement on every variant. Compare predicted per-shard times with observed wall times; worker-summed durations and wall time differ under xdist. The output never rewrites weights. Confirm predicted benefit on trusted runs before adoption.
