# Maintainer routes

Use these only in the **ci-optimiser source checkout**. These tools and their
recordings are not installed with the skill. If the source checkout is not
available, report that limitation; don't run unrelated copies from the target.

| Intent | Source checkout resource |
|---|---|
| Investigate a stale skills.sh security verdict | `maintainers/skills-registry-security/README.md` and `GUIDE.md`; start with `registry_audit.py --no-install` for read-only evidence. Ask before installing, attempting re-indexing or scheduling future checks. |
| Change or test an optimisation detector | `maintainers/ci-speedup/MAINTAINERS.md`; update the detector, pattern and offline evidence together, then regenerate the catalog and install inventory. |
| Check for undeserved score changes | `maintainers/ci-score/MAINTAINERS.md` and the frozen offline scoring baseline. |
| Compare configured required checks with observed CI | `maintainers/ci-secure/MAINTAINERS.md` and `scripts/required_check_census.py` in that directory. |
| Exercise all three engines with recorded evidence or agent evaluations | `maintainers/ci-speedup/golden/README.md` for replay; `maintainers/scripts/run_skill_evals.py` for agent evaluations. Obtain permission before paid model runs. |

Keep captured logs and private repository data out of good-as-shipped fixtures
and public reports. Replays, rendered examples, executed model evaluations and
live CI timing are different evidence types.
