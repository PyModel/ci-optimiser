# Repository guidance

This repo is one agent skill, `ci-optimiser`, packaged at
[skills/ci-optimiser/SKILL.md](skills/ci-optimiser/SKILL.md). The bundle holds the core
playbook ([references](skills/ci-optimiser/references/), [templates](skills/ci-optimiser/templates/),
stdlib [scripts](skills/ci-optimiser/scripts/)), three engines that SKILL.md routes to
([ci-speedup](skills/ci-optimiser/ci-speedup/GUIDE.md) for measured GitHub Actions long poles,
[ci-score](skills/ci-optimiser/ci-score/GUIDE.md) for configuration hygiene,
[ci-secure](skills/ci-optimiser/ci-secure/GUIDE.md) for attack vectors), and
[shared](skills/ci-optimiser/shared/) modules the engines read the same way.

- `SKILL.md` stays ≤200 lines and ≤13 KiB; frontmatter is `name: ci-optimiser` and a folded
  `description: >-` starting `Use when `. It is the only entrypoint: engine instructions live
  in `GUIDE.md` files without frontmatter, and every engine is routed from SKILL.md's
  "Route the request" table (`evals/routing.json` and `tests/test_routing.py` keep them agreeing).
- Scripts: Python 3.10+, no shell=True, missing data reported as `unknown`, never 0.
  The core `scripts/` stay standard-library-only. The three engines and their shared code
  may require PyYAML; optional `tomli` on Python 3.10 is for ci-speedup Bun cache-config
  analysis only. Without a TOML parser that analysis reports unmeasured.
  Provider access is read-only. ci-secure's `vendor.py --into` is a local repository edit
  and requires user authorization.
- Logic two engines need lives once in `shared/`; never copy it into an engine.
  Engines import it with `sys.path.append(<bundle>/shared)`, so a vendored sibling wins.
- Every behavior change gets a test beside the code it changes: `tests/` (core), `shared/tests/`,
  or `<engine>/tests/`. Tests that need repository-only files go in `.github/tests/` or
  `maintainers/*/tests/`, never in the bundle.
- Apply [SECURITY.md](SECURITY.md) to reports, fixtures and agent handoffs. Before sharing
  new evidence paths, test that private data and embedded instructions remain data at the render boundary.
- Tool versions, flags and prices in `references/` cite a dated URL in
  [06-official-sources.md](skills/ci-optimiser/references/06-official-sources.md); unverified claims go in its
  "Not confirmed" list.
- Before committing: `python3 -m pip install --require-hashes -r .github/requirements-test.txt`,
  then `python3 .github/run_repository_tests.py -n 4` from the root (the bundle, `.github/tests`
  and `maintainers`; extra arguments go to pytest), then `actionlint` on every file in
  `.github/workflows/`. An installed copy runs `python3 -m pytest -q` from its own directory.
  After moving or adding test files, refresh the CI split with
  `python3 .github/run_repository_tests.py -n 4 --store-shard-weights .github/shard_weights.json`.
- ci-speedup's pattern catalog `references/optimization-patterns.md` is generated: edit
  `references/patterns/*.md`, then run `python3 maintainers/ci-speedup/scripts/build_catalog.py`.
  After adding engine files, run `python3 maintainers/ci-speedup/scripts/build_install_manifest.py`.
- Enable the executable pre-push hook using the preservation-aware procedure in
  [README.md](README.md#local-pre-push-hook); its nine-second check supplements full CI.
- Keep one installable entrypoint under `skills/ci-optimiser`; do not add a root `SKILL.md`.
  The bundle must work without checkout-only README, CI, hook or `maintainers/` files and
  includes its MIT license.
- Manual clone installs can symlink `skills/ci-optimiser`: uncommitted edits reach every
  linked agent. Skills CLI installs use a managed copy; keep them separate from source checkouts.
- The engines were adopted from StarSling's MIT-licensed `skills` repository; see
  [docs/upstream/](docs/upstream/PROVENANCE.md) for their history. Maintainer tooling for them
  (golden recordings, eval runner, catalog builder, registry audit) lives in `maintainers/`.
