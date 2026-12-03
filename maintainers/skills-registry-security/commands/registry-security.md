---
description: Check a published skill's skills.sh security audit, decide the next action, and drive a stale badge to green unattended
argument-hint: [owner/repo/skill]
---

Run ci-optimiser's maintainer registry audit against `$ARGUMENTS`
(default `pymodel/ci-optimiser/ci-optimiser`).

Follow [the maintainer guide](../GUIDE.md). In short:

1. Run the audit and read the `NEXT ACTION` verdict:

   ```bash
   python3 maintainers/skills-registry-security/scripts/registry_audit.py <owner/repo/skill> --repo-root .
   ```

   The default does not install. Ask before using `--install`.

2. Act on the verdict:
   - `RESOLVED` — the badge is clean. Report and stop.
   - `ACTION_REQUIRED` — a cited literal is still in HEAD. It is a real finding;
     surface it with the code and stop. Do not fix silently.
   - `MONITOR` — the finding is stale, there is nothing to patch, and the
     registry's own re-audit is what clears it. Set up recurring checks only
     if the user asks.
   - `DISAGREEMENT` / `UNVERIFIED` — surfaces disagree or could not be
     classified. Re-check before trusting; never report a badge as clean.

Always: never rename or re-slug a published
skill, never auto-file an issue on the registry's repo, and keep any research
subagents read-only.
