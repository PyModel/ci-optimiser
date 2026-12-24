# ![ci-optimiser — Faster feedback. Full verification.](assets/banner.svg)

[![skills.sh installs](https://skills.sh/b/pymodel/ci-optimiser)](https://skills.sh/pymodel/ci-optimiser)
[![Release](https://github.com/PyModel/ci-optimiser/actions/workflows/release.yml/badge.svg)](https://github.com/PyModel/ci-optimiser/actions/workflows/release.yml)
[![Latest release](https://img.shields.io/github/v/release/PyModel/ci-optimiser)](https://github.com/PyModel/ci-optimiser/releases/latest)

An agent skill that makes CI faster without making it lie. It audits a repo's
push → trustworthy green → merge loop, measures where the time goes, and proposes one
reversible, benchmarked change at a time across seven modules: fast runners, native
lint/typecheck, bigger machines and test-worker reuse, caching and blobless clones,
parallel jobs, affected tasks, and pre-push hooks. It starts read-only and treats a
false green as worse than a slow build.

It auto-detects CI config and stack hints across GitHub Actions, GitLab CI,
CircleCI, Buildkite, Azure Pipelines and Jenkins. Repo settings and recent runs
confirm which configs are active. GitHub Actions has bundled history analysis;
GitLab has a single-pipeline helper. Other providers get static analysis and can
use authorized native telemetry when available. Every audit researches current
compatible options and rates for the detected stack, without sending private
repo evidence to search tools or defaulting to a vendor migration.

Before tuning runners, it designs four validation categories from the repository's
actual commands and policy: **code rules**, **change correctness**, **integrated main**,
and **release readiness**. The default targets for first-execution PR feedback on
the latest revision are p50 <60 seconds and p95 <120 seconds. Keep the full suite
in the merge queue before merging to main; selection narrows PR feedback only
and does not remove existing checks. The skill rejects retries, skipped tests and
weaker checks as optimizations, and ties releases to verified commits and artifacts.
For services it evaluates feature gates and progressive rollouts; for libraries and
other products it uses the appropriate compatibility, packaging and staging gates.
Detection produces evidence for agent review, not permission to remove checks.

## CI timing case study

![CI case study: 30–40 minutes before, under 13 minutes after.](assets/ci-timing-case-study.svg)

In an owner-reported test of `ci-optimiser`, CI elapsed time fell from **30–40
minutes to under 13 minutes** across Go, Android, web E2E, and simulator checks,
with no reported loss of verification quality. This is one project's result,
not a benchmark or a speed guarantee.

## Reported CI results: before and after

These figures come from a supplied screenshot. The project, timing window, and
whether the checks were equivalent were not established. The figures are not
independently verified and are not a speed guarantee.

![Reported CI times before and after; exact values in the table below.](assets/ci-results-before-after.svg)

<details>
<summary>View the reported CI results as a text table</summary>

| Metric | Before | After |
|---|---|---|
| Full CI run, median | 9 min 21 s | 1 min 30 s |
| Full CI run, slow runs (p95) | 20 min 1 s | 1 min 34 s |
| End-to-end tests | 6 min 48 s | 42 s |
| Backend tests | 5 min 58 s | 28 s |
| Frontend tests | 4 min 19 s | 33 s |
| Lint | ~30 s | 0.7 s |
| Typecheck | ~12 s | 0.3 s |
| Format check | 7 s | 0.09 s |
| Dependency install | ~30 s | 2 s |
| Retries for flaky tests | yes | none |
| Speedup | — | 6× median, 13× p95 |

</details>

## Contents

- [SKILL.md](skills/ci-optimiser/SKILL.md): the procedure agents follow, and the table that routes each request.
- Three engines for GitHub Actions, run as audit steps or on their own:
  - [ci-speedup](skills/ci-optimiser/ci-speedup/GUIDE.md): long poles and runner-minute waste measured from run history, each with a root cause and a hand-off prompt; its [guard](skills/ci-optimiser/ci-speedup/scripts/guard.py) blocks pull requests that add a speed anti-pattern.
  - [ci-score](skills/ci-optimiser/ci-score/GUIDE.md): eleven pass/fail configuration facts graded from the workflow YAML.
  - [ci-secure](skills/ci-optimiser/ci-secure/GUIDE.md): ten critical attack vectors with attacker scenarios, and a [vendored CI gate](skills/ci-optimiser/ci-secure/references/ci-gate.md) for adopters.
- [GitHub CI and PR setup for AI agents](skills/ci-optimiser/references/22-github-agent-ci.md) covers local fixes, PR monitoring, failure diagnosis and protected merges. Start with the [actionlint and zizmor workflow](skills/ci-optimiser/templates/github-workflow-checks.yml).
- [Strict performance contract](skills/ci-optimiser/references/14-two-minute-ci.md): exact budgets, full queue execution, honest measurements, activation blockers and cost.
- [Live research](skills/ci-optimiser/references/16-live-research.md): compatible releases, optimization candidates, prices and unknowns.
- [Release automation review](skills/ci-optimiser/references/17-release-automation.md): when to recommend Release Please, preserve release CI, or debug a stalled release. See the [release glossary](GLOSSARY.md) for state definitions.
- [JS/TS migration](skills/ci-optimiser/references/15-toolchain-migration.md): Bun, Oxlint, Oxfmt, TypeScript 7, tsrs and Vitest parity requirements.
- [references/](skills/ci-optimiser/references/): discovery matrix, playbook, safety rules, measurement, examples, dated sources, config recipes and [four-category validation architecture](skills/ci-optimiser/references/08-validation-architecture.md).
- [templates/](skills/ci-optimiser/templates/): audit report, optimization PR, paste-ready brief for agents without the skill.
- [scripts/](skills/ci-optimiser/scripts/): Python 3.10+ stdlib tools. The engines and their
  [shared](skills/ci-optimiser/shared/) modules also need PyYAML.
  - `discover_repo.py` inventories the stack and validation evidence, uses bounded regular-file reads, and refuses symlinks. Config fields can contain sensitive literals; keep raw evidence local.
  - `collect_gh.py` and `analyze_gh.py` pull read-only GitHub Actions data and produce p50/p95 baselines.
  - `benchmark.py` runs paired timing.
  - `select_affected.py` is a fail-closed affected-test selector.
  - [Measured adapters](skills/ci-optimiser/references/13-measured-adapters.md) add exact-revision
    GitHub check observations, artifact provenance verification, GitLab pipeline
    snapshots, cache inventory/economics, test shard planning, selector shadow
    comparison, and finite-capacity runner estimates. These are separate evidence
    types, not automatic release decisions.
- [evals/](skills/ci-optimiser/evals/README.md): independent behavior cases and grading protocol;
  included for maintainers, not evidence of executed model evaluations.
- [examples/](examples/README.md): reports the engines produced on public repositories before
  they were adopted here; [docs/methodology.md](docs/methodology.md) explains the measurement.
- [maintainers/](maintainers/): engine tooling that never ships: golden recordings, the agent eval
  runner, the pattern catalog builder and the skills.sh registry audit.

## Install

### Skills CLI

Install with the [skills.sh CLI](https://skills.sh/docs/cli) using Node.js 22.20 or later:

```bash
npx skills add PyModel/ci-optimiser --skill ci-optimiser
```

Choose your coding agents when prompted. The default installation is scoped to the
current project; add `--global` to make the skill available across projects. For a
project-scoped Codex installation:

```bash
npx skills add PyModel/ci-optimiser --skill ci-optimiser --agent codex
```

The complete package lives in `skills/ci-optimiser/`, with one `SKILL.md` entrypoint.
The installer keeps its `scripts/`, `references/`, `templates/`, engines, tests, behavior
cases and MIT license together. The helper scripts require Python 3.10+; the engines also
need PyYAML. On Python 3.10, Bun cache-config analysis also needs `tomli`;
without it the scanner reports that config unmeasured.
The [skills.sh directory](https://skills.sh/pymodel/ci-optimiser) and badge use real
CLI install telemetry; listing and count updates can take time to appear.

### Manual clone and symlinks

Clone the canonical repository:

```bash
git clone https://github.com/PyModel/ci-optimiser.git
cd ci-optimiser
```

For an existing clone, update its origin URL:

```bash
git remote set-url origin https://github.com/PyModel/ci-optimiser.git
```

For an existing installation, inspect the old `agent-ci-optimizer` symlink and
confirm that it points to this checkout before removing that symlink. Then use the
new name below so agents discover one copy of the skill. Keep any real directory
and its contents until you have migrated it deliberately.

The skill directory name must be `ci-optimiser`. Check each target first with
`ls -ld <target>`. If an old entry exists, rename or remove it, then link with `ln -sn`:

```bash
SKILL_DIR="$PWD/skills/ci-optimiser"   # the complete package in this clone
ln -sn "$SKILL_DIR" ~/.agents/skills/ci-optimiser
ln -sn ../../.agents/skills/ci-optimiser ~/.claude/skills/ci-optimiser
ln -sn ~/.agents/skills/ci-optimiser ~/.codex/skills/ci-optimiser
ln -sn ~/.agents/skills/ci-optimiser ~/.pi/agent/skills/ci-optimiser
```

A symlink install serves this working tree as-is, so uncommitted edits reach every agent.
To export only the complete package, run
`git archive HEAD:skills/ci-optimiser | tar -x -C <dest>` into an existing destination.

## Run a timing audit in GitHub's cloud

After the `CI timing audit` workflow is merged to the default branch, open
**Actions → CI timing audit → Run workflow** and select the default branch.
It uses this repository's built-in read-only `GITHUB_TOKEN`; no extra secret,
CloudBees account or runner installation is needed. It executes the deterministic
Python collector and analyzer, not an LLM agent. It cannot edit the repository.

The manual workflow samples the last 150 retained runs across all outcomes,
including incomplete runs, and collects available attempt history. It publishes
job waiting/setup/running p50 and p95 diagnostics in the run summary and a
one-day report/JSON artifact. Published JSON allows only timing fields, bounded
workflow/job labels and outcome counts; it excludes step names (which can contain
shell commands), branch metadata, raw API snapshots, logs and arbitrary extra fields.
Deleted/expired history remains unknown. The collector caps
attempt history at 100 per run; missing jobs, attempts or source identity fail
collection. Unknown/censored timings remain visible instead of becoming zeros.

**Protection and security/merge eligibility are not assessed.** The explicit
`collect_gh.py --timings-only` scope avoids administration-only protection reads;
the normal full audit still fails when required protection evidence is unavailable.
This workflow must not become a required merge check. Its green result confirms
the requested timing sample was collected, not that historical builds passed or
the PR speed target was met. It does not change the full-suite `ci` workflow.

Collection gets 180 seconds, analysis 10, report generation 5, summary output 2,
artifact upload 1 minute, and the job 5 minutes total. Collection uses zero retries
and a 10-second request timeout; workflow re-runs are rejected. These are bounds
for a manual history audit, not measurements of PR feedback. Standard GitHub-hosted
compute is free for this public repository; report artifacts use the account's
shared storage allowance. The one-day retention limits that usage.

## Test

```bash
python3 -m pip install --require-hashes -r .github/requirements-test.txt
python3 .github/run_repository_tests.py -n 4   # bundle, repository policy and maintainer suites
actionlint                                    # repository workflow lint
```

CI runs the same suite in eight parts per Python version (`--shard K/8`), balanced by
`.github/shard_weights.json`. For an installed copy, run `python3 -m pytest -q` from its
`ci-optimiser` directory; it needs pytest and PyYAML (`tomli` on Python 3.10 for full
Bun cache-config coverage) but no repository-only files.

## Automated releases

[Release Please](https://github.com/googleapis/release-please-action) maintains a
version and changelog PR after successful first-attempt `main` CI, using the same
built-in-token approach as [Jev Judge MCP](https://github.com/PyModel/jev-judge-mcp).
The existing `v0.1.0` tag and release remain unchanged. Use Conventional Commit
squash titles such as `fix: reject incomplete timing evidence` or
`feat: add a provider adapter`; plain descriptive history is not inferred as release notes.

Review the bot PR, select **Approve workflows to run** when GitHub requests it,
then use the normal full-suite merge queue. The bot creates a draft release.
Publication requires the exact current-main commit, complete green CI jobs and
steps on attempt 1, matching version/tag metadata, and a passing standalone skill
suite. It publishes source releases; it does not require a package registry.

One repository setting is required: **Settings → Actions → General → Workflow
permissions → Allow GitHub Actions to create and approve pull requests**. The
workflow itself never approves or merges a PR. No additional account, PAT, App
secret or paid runner service is needed. Read the
[release automation guide](docs/release-automation.md) for activation, versioning,
failure handling, bounds and the precise publication guarantees.

The [workflow lint diagnostics guide](docs/lint-timeout-diagnostics.md) preserves
the unexplained five-second lint failure, the measured experiments that did not
justify a tool change, and the bounded process evidence collected on a slow run.

## Local pre-push hook

The executable `.githooks/pre-push` enforces a strict nine-second budget. It checks
the actual pushed diff for whitespace errors, compiles changed Python commit blobs
for syntax errors, runs the packaging and feature-register contracts, and runs
`actionlint` when workflows change. Install the reviewed actionlint version before
pushing workflow changes; missing tools fail the hook.

Inspect `git config --show-origin --get core.hooksPath` and the active hooks
directory first. If existing hooks are active, integrate this hook through their
manager so none are disabled. Otherwise enable it for this clone:

```bash
git config --local core.hooksPath .githooks
test -x .githooks/pre-push
```

Push a clean, committed HEAD. The hook supports new branches, force updates, and
multiple destination branches at that HEAD; it rejects unavailable bases, other
candidate revisions and tags. Deletion-only pushes explicitly report that no
source candidate exists. Python syntax compilation is not static typechecking;
this repository has no configured formatter or static typechecker. Full CI
remains required because local hooks cannot govern GitHub API writes.

© 2026 PyModel LLC; the ci-speedup, ci-score and ci-secure engines © 2026 StarSling.
MIT [license](LICENSE).

### First audit and verification

Try “Audit this checkout read-only. Rank the observed cause of required PR wait,
show runner-minutes separately, and give the next measurement for unknowns.”
Example output using invented data: “Dependency setup added 18 seconds on 8 of
20 pushes. A second job limited the modeled wait reduction to 6 seconds on
those pushes. Verify with matched cold and warm cohorts.”

Use existing snapshots first. For GitHub, budget repository and history pages
plus job pages per run and attempt, protection endpoints and any retry allowance.
Estimate the actual fanout before collection; shared-token headroom and runner
billing are separate. Local analysis of saved evidence makes no provider requests.

For each agent and installation scope, record four observations separately:
installed path/version, discovery in a fresh session, invocation of the installed
entrypoint, and completion of an offline scenario. Mark untested stages unknown.
For a managed copy, use the installing CLI's removal command for the same agent
and scope (inspect its remove help first). For manual links, verify each with
`readlink` and unlink only the matching link, keeping the checkout.

### Results and contributions

A public result should link a reviewable PR and both run cohorts, show median
and tail with sample sizes, failure denominators, named test parity and the
verdict. Slower, mixed and inconclusive results qualify. Keep private runs
and screenshot-only observations labeled. For a skill correction, submit the
repository context, observed agent behavior, expected outcome and a failing
regression case. Label empirical results, provider facts, arithmetic and project
policy separately and give the source date and scope for external claims.
