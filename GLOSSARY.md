# CI optimisation

`ci-optimiser` evaluates how a repository verifies changes and releases tested
source or artifacts.

## Release language

**Release PR**:
A proposal for the next version and its changelog. Merging it is distinct from
making the release visible to users.

**Draft release**:
An unpublished release record. Its presence is not evidence that users can
obtain the release.

**Published release**:
A release made available to its intended audience. It does not imply a separate
registry publication or deployment.

**CI approval hold**:
A workflow attempt waiting for a maintainer to authorize execution. An
approval-only attempt has a verified record of zero jobs executed.

## Engine language

**Engine**:
A routed part of the skill with its own guide, scripts and tests (`ci-speedup`,
`ci-score`, `ci-secure`). Engines report; the core audit ranks and ships changes.

**Long pole**:
The required check a typical pull request waits for longest, measured from run
history. ci-speedup drills each one to a root cause.

**Fact**:
A pass/fail statement computed from workflow configuration (ci-score's eleven, or
ci-secure's security facts). An unread input makes a fact unmeasured, never a pass.

**Finding**:
A matched catalog pattern with evidence and a hand-off prompt. Findings inform the
ranking; they never apply a change on their own.

**Gate / guard**:
A CI check built from an engine: ci-secure's gate fails on a failed security fact;
ci-speedup's guard fails a pull request that adds a blocking speed pattern.
