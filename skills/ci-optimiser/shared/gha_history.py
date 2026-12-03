"""Whether a job's checkout must keep full git history (`fetch-depth: 0`).

`fetch-depth: 0` is load-bearing for a job that walks git history: changelog
generation, merge-base diffs, tag/describe, changeset publishing. Telling a
maintainer to shallow such a job is a broken build, not an optimization, so
every engine fails closed here: a missed finding costs less than advice that
breaks a job. ci-speedup's shallow-checkout pattern and ci-score's
shallow-checkout fact read this one predicate, so they cannot give one
repository contradictory advice about one line of YAML.

Each engine walks job steps with its own step reader and passes what it read.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterable

GIT_HISTORY_RE = re.compile(
    r"auto-?changeset|changeset(s)?[ -](version|publish|cli)|changesets/action|"
    r"changelog|release-please|"
    r"git\s+(fetch|show|log|describe|rev-list|rev-parse|tag)|"
    # History-walking ops a bot commit-back / sync job needs: `git pull --rebase`,
    # `git rebase`, `git merge`, `git cherry-pick` all require base history, so a
    # job running them genuinely needs `fetch-depth: 0` (mastra `regenerate`).
    r"git\s+(pull|rebase|merge|cherry-pick)\b|"
    r"git\s+diff\b.*(\.\.\.|origin/)|"
    # Two-SHA / two-ref diff: `git diff <base.sha> <head.sha>` (PR change
    # detection). A shallow checkout doesn't contain base.sha, so this needs
    # full history just like a `...` merge-base diff — but it has neither `...`
    # nor `origin/`. Match a `git diff` line that references a `.sha` expression.
    r"git\s+diff\b[^\n|]*\.sha\b|"
    # Diff against a base ref held in a shell variable: `git diff --name-only
    # "$base" HEAD` or as a positional parameter like `git diff "$1" HEAD`. The
    # base commit is just as absent from a shallow clone as a literal
    # `<sha>...HEAD` is — it simply carries no `...`, no `origin/` and no
    # `.sha` for the clauses above to see.
    #
    # The variable only counts where a REF operand can stand. Two positions on
    # the command line can never hold a ref, and a `$` reached through either
    # one says nothing about history:
    #   * past a redirection arrow — `git diff --stat >> $GITHUB_STEP_SUMMARY`
    #     and `git diff > $OUT` name the FILE the diff is written to;
    #   * past a bare `--` separator — everything after it is a pathspec, so
    #     `git diff --exit-code -- "$FILE"` names a path, not a base commit.
    # Option flags such as `--name-only` are not the separator (no trailing
    # space), so `git diff --no-renames --name-only "$base" HEAD` still counts.
    r"git\s+diff\b(?:(?!\s--\s|>)[^\n|])*\$[({]?[A-Za-z_0-9]|"
    # Object-reachability probe: `git cat-file -e "${base}^{commit}"` succeeds
    # only when the object is present in the clone, which is exactly what full
    # history buys. A cat-file whose operand is anchored at HEAD is the
    # opposite case — `git cat-file -p HEAD:package.json` reads a blob at the
    # checked-out commit, which every clone depth already has — so a HEAD
    # operand (but not `HEAD~1` / `HEAD^`, which do reach back) disqualifies
    # the clause. The lookahead stops at a command separator so a later,
    # unrelated HEAD read cannot cancel a genuine probe.
    r"git\s+cat-file\b(?![^\n|;&]*\bHEAD(?![~^]))|"
    r"fetch-tags|--tags|"
    # Change-detection actions that diff the head against a BASE ref need base
    # history: `dorny/paths-filter` with `base:` set, and `tj-actions/changed-files`
    # both run `git diff` against the base branch under the hood, so a shallow
    # checkout breaks them. Treating them as history ops (fail-closed) avoids the
    # OPT28 false positive of "shallow this, no git-history op found" on a
    # change-gate job (e.g. mastra `prebuild.yml` *-check-changes jobs).
    r"dorny/paths-filter|tj-actions/changed-files|"
    r"nx\s+affected|--affected|lerna\b.*--since|\[origin/|\.\.\.[A-Za-z]",
    re.I)
# A job whose NAME signals history work (the actual git op is often hidden in a
# repo script the YAML invokes, e.g. `node .github/scripts/auto-changeset.ts`).
HISTORY_JOB_NAME_RE = re.compile(
    r"changeset|changelog|release|version|snapshot|publish", re.I)

# A `uses:` naming THIS repository: `./path`, or the self-repository prefix
# `$/path` GitHub shipped 2026-07-30 (same commit, same files, no checkout
# needed). Both resolve to `<repo root>/path`, so `ref[2:]` strips either.
LOCAL_USES_PREFIXES = ("./", "$/")


def is_local_uses(uses: str) -> bool:
    """True for a `uses:` that names an action or reusable workflow in this
    repository (`./…` or the self-repository `$/…`)."""
    return uses.startswith(LOCAL_USES_PREFIXES)


# A `run:` block routinely breaks ONE shell command across several lines with a
# trailing backslash, and every clause of `GIT_HISTORY_RE` is line-scoped. Join
# the continuations back together before matching, so a git command whose
# history-revealing operand sits on the next line is still seen as one command.
LINE_CONTINUATION_RE = re.compile(r"\\\n[ \t]*")
_INLINE_TOOL_PREFIX = (
    r"(?:^|[\n;&|])\s*(?:(?:env|sudo|time)\s+)*"
    r"(?:(?:npx|bunx|yarn|pnpm\s+exec)\s+)?"
)
_INLINE_HISTORY_OPERAND_RE = re.compile(
    _INLINE_TOOL_PREFIX
    + r"(?:pnpm|turbo)\b[^\n;&|]*--filter(?:=|\s+)[^\n;&|]*\.\.\.\[[^\]\n]+\]|"
    + _INLINE_TOOL_PREFIX
    + r"(?:jest|vitest|eslint|nx|lerna|turbo)\b[^\n;&|]*"
      r"--(?:changedSince|changed|diffBase|base|since)(?:=|\s+)['\"]?[^\s'\"]+",
    re.I,
)
_INLINE_PARENT_ONLY_OPERAND_RE = re.compile(
    _INLINE_TOOL_PREFIX
    + r"(?:pnpm|turbo)\b[^\n;&|]*--filter(?:=|\s+)"
      r"['\"]?\.\.\.\[\s*HEAD(?:~\d+|\^\d*)+\s*\]['\"]?|"
    + _INLINE_TOOL_PREFIX
    + r"(?:jest|vitest|eslint|nx|lerna|turbo)\b[^\n;&|]*"
      r"--(?:changedSince|changed|diffBase|base|since)(?:=|\s+)"
      r"['\"]?HEAD(?:~\d+|\^\d*)+['\"]?",
    re.I,
)


def has_git_history_op(text: str) -> bool:
    """True when `text` runs a git operation that needs full history. Applied to
    every surface `GIT_HISTORY_RE` is matched against, so line continuations are
    joined in exactly one place."""
    joined = LINE_CONTINUATION_RE.sub(" ", text)
    # A parent-only operand has a safe finite checkout depth
    # (`inline_parent_operand_depth`), not full history.
    joined = _INLINE_PARENT_ONLY_OPERAND_RE.sub("", joined)
    return bool(GIT_HISTORY_RE.search(joined)
                or _INLINE_HISTORY_OPERAND_RE.search(joined))


# One deliberately bounded hop into a first-party script invoked directly by a
# workflow run step. This is narrower than `GIT_HISTORY_RE`: prose and
# working-tree-only commands inside a general-purpose script must not make a
# full-history checkout look load-bearing.
_FIRST_PARTY_SCRIPT_RE = re.compile(
    r"(?:^|[\n;&|])\s*(?:(?:if|then|while|until|!|exec|time|sudo|env)\s+|"
    r"[A-Za-z_][A-Za-z_0-9]*=[^\s;&|]+\s+)*(?:"
    r"(?P<direct>(?:\./|\$GITHUB_WORKSPACE/|\$\{\{\s*github\.workspace\s*\}\}/)[^\s;&|]+)|"
    r"(?:bash|sh|python(?:\d+(?:\.\d+)?)?|node)"
    r"(?!\s+-(?:m|c)\b)(?:\s+-(?!-?(?:m|c)\b)\S+)*\s+"
    r"(?P<interpreter>(?!-)(?:\./)?[^\s;&|]+)"
    r")(?=[\s;&|]|$)",
    re.M,
)
_SCRIPT_GIT_HISTORY_RE = re.compile(
    r"(?:^|[\n;&|(`]|\b(?:if|then|while|until)\s+)\s*[@+-]?\s*(?:shell\s+)?(?:"
    r"git\s+(?:rev-list|describe|merge-base)\b|"
    r"git\s+log\b[^\n|;&]*\.\.\.?|"
    r"git\s+diff\b(?:(?!\s--\s|>)[^\n|;&])*(?:\.\.\.?|\borigin/|\brefs/|HEAD[~^]|\.sha\b|\$[({]?[A-Za-z_0-9])|"
    r"git\s+fetch\b[^\n|;&]*(?:--unshallow\b|--depth(?:=|\s)|--tags\b)|"
    r"(?:npx\s+|pnpm\s+|yarn\s+)?changesets?\b|"
    r"(?:dorny/paths-filter|tj-actions/changed-files)\b"
    r")",
    re.I | re.M,
)
_SCRIPT_SHELL_CALL_RE = re.compile(
    r"(?:execSync|exec|os\.system|subprocess\.(?:run|call|check_call|"
    r"check_output|Popen))\s*\(\s*(['\"])(?P<command>git\s+.*?)\1",
    re.I,
)
_SCRIPT_LITERAL_CALL_RE = re.compile(
    r"subprocess\.(?:run|call|check_call|check_output|Popen)\s*\(\s*\[(?P<python>[^\]\n]*)\]|"
    r"(?:spawn|spawnSync|execFile|execFileSync)\s*\(\s*['\"]git['\"]\s*,\s*\[(?P<node>[^\]\n]*)\]",
    re.I,
)
_SCRIPT_LITERAL_ARG_RE = re.compile(r"(['\"])(.*?)\1")
_SCRIPT_COMMENT_LINE_RE = re.compile(r"^\s*(?:#|//).*$", re.M)
_SCRIPT_GIT_ARGS_RE = re.compile(
    r"^git\s+(?:rev-list|describe|merge-base)\b|"
    r"^git\s+log\b.*\.\.\.?|"
    r"^git\s+diff\b(?:(?!\s--\s|>).)*(?:\.\.\.?|\borigin/|\brefs/|HEAD[~^]|\.sha\b|\$[({]?[A-Za-z_0-9])|"
    r"^git\s+fetch\b.*(?:--unshallow\b|--depth(?:=|\s)|--tags\b)",
    re.I,
)
SCRIPT_MAX_BYTES = 1024 * 1024
_MAKE_CALL_RE = re.compile(r"(?:^|[\n;&|])\s*(?:env\s+)?make(?:\s|$)", re.M)
_SNAPCRAFT_CALL_RE = re.compile(r"(?:^|[\n;&|])\s*snapcraft(?:\s|$)", re.M)
BUILD_TOOL_SCRIPT_REFS = {"Makefile", "snap/snapcraft.yaml"}
_SCRIPT_PARENT_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:HEAD|[A-Za-z0-9_./-]+)"
    r"(?P<chain>(?:~\d+|\^\d*)+)",
    re.I,
)
_SCRIPT_PARENT_PART_RE = re.compile(r"~(\d+)|\^(\d*)")


def first_party_script_refs(text: str) -> set[str]:
    """Return direct, relative script operands from a workflow `run:` block."""
    joined = LINE_CONTINUATION_RE.sub(" ", text)
    refs = {ref.strip("'\"") for match in _FIRST_PARTY_SCRIPT_RE.finditer(joined)
            if (ref := (match.group("direct") or match.group("interpreter")))}
    normalized = set()
    for ref in refs:
        ref = re.sub(r"^\$GITHUB_WORKSPACE/", "$/", ref)
        ref = re.sub(r"^\$\{\{\s*github\.workspace\s*\}\}/", "$/", ref)
        normalized.add(ref)
    if _MAKE_CALL_RE.search(joined):
        normalized.add("Makefile")
    if _SNAPCRAFT_CALL_RE.search(joined):
        normalized.add("snap/snapcraft.yaml")
    return normalized


def script_working_directory(job: dict, step: dict,
                              workflow: dict | None = None) -> str:
    """The step's effective Actions working directory, relative to root."""
    defaults = job.get("defaults")
    run_defaults = defaults.get("run") if isinstance(defaults, dict) else None
    workflow_defaults = workflow.get("defaults") if isinstance(workflow, dict) else None
    workflow_run = (workflow_defaults.get("run")
                    if isinstance(workflow_defaults, dict) else None)
    workflow_inherited = (workflow_run.get("working-directory")
                          if isinstance(workflow_run, dict) else None)
    inherited = (run_defaults.get("working-directory")
                 if isinstance(run_defaults, dict) else workflow_inherited)
    value = step.get("working-directory", inherited)
    return str(value).strip() if value not in (None, "") else "."


def script_ref_key(ref: str, working_directory: str) -> str:
    if ref.startswith("$/"):
        return ref
    return ref if working_directory in ("", ".") else f"{working_directory}\0{ref}"


def script_key_parts(key: str) -> tuple[str, str]:
    working_directory, separator, ref = key.partition("\0")
    return (working_directory, ref) if separator else (".", working_directory)


def local_script_path(root: Path, key: str) -> "Path | None":
    """Resolve a relative script ref only when its real path stays in root."""
    working_directory, ref = script_key_parts(key)
    root_relative = ref.startswith("$/")
    candidate = root / (ref[2:] if ref.startswith(("./", "$/")) else ref)
    if working_directory != "." and not root_relative:
        candidate = root / working_directory / (ref[2:] if ref.startswith("./") else ref)
    try:
        root_n = os.path.realpath(root)
        candidate_n = os.path.realpath(candidate)
        if os.path.commonpath([root_n, candidate_n]) != root_n:
            return None
    except ValueError:
        return None
    return candidate


def read_local_script(root: Path, key: str) -> "str | None":
    path = local_script_path(root, key)
    if path is None:
        return None
    try:
        if path.stat().st_size > SCRIPT_MAX_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None


def has_script_git_history_op(text: str) -> bool:
    without_comments = _SCRIPT_COMMENT_LINE_RE.sub("", text)
    joined = LINE_CONTINUATION_RE.sub(" ", without_comments)
    if _SCRIPT_GIT_HISTORY_RE.search(joined):
        return True
    for match in _SCRIPT_SHELL_CALL_RE.finditer(joined):
        if _SCRIPT_GIT_ARGS_RE.search(match.group("command")):
            return True
    for match in _SCRIPT_LITERAL_CALL_RE.finditer(joined):
        raw = match.group("python") or match.group("node") or ""
        args = [value for _quote, value in _SCRIPT_LITERAL_ARG_RE.findall(raw)]
        if match.group("python") is not None:
            if not args or args.pop(0).lower() != "git":
                continue
        command = "git " + " ".join(args)
        if _SCRIPT_GIT_ARGS_RE.search(command):
            return True
    return False


def script_parent_depth(text: str) -> int:
    """Smallest checkout depth that contains every parent-only operand."""
    without_comments = _SCRIPT_COMMENT_LINE_RE.sub("", text)
    distances = []
    for match in _SCRIPT_PARENT_REF_RE.finditer(without_comments):
        distance = 0
        for tilde, caret in _SCRIPT_PARENT_PART_RE.findall(match.group("chain")):
            distance += int(tilde or caret or "1")
        distances.append(distance)
    return max(distances, default=0) + 1 if distances else 0


def inline_parent_operand_depth(text: str) -> int:
    """Finite depth required by a recognized tool revision operand."""
    return max(
        (script_parent_depth(match.group(0))
         for match in _INLINE_PARENT_ONLY_OPERAND_RE.finditer(text)),
        default=0,
    )


def local_script_needs_history(root: Path, key: str) -> bool:
    """Read exactly one invoked script; unreadable or external refs fail closed."""
    text = read_local_script(root, key)
    return text is None or has_script_git_history_op(text)


# A local `uses:` reference written inside an action or reusable-workflow file
# (`./…` or the self-repository `$/…`), quoted or bare.
NESTED_LOCAL_USES_RE = re.compile(r"['\"]?uses['\"]?:\s*['\"]?((?:\./|\$/)[^\s'\"#]+)")
# How many local references deep the history read follows a chain before it
# gives up. Past the cap the chain is unproven, so it fails CLOSED.
MAX_LOCAL_ACTION_DEPTH = 16


def local_ref_path(root: Path, ref: str) -> "Path | None":
    """`<root>/<ref[2:]>` for a local ref (`./…` or `$/…`), or None when that
    path resolves outside the repository root (including symlinks): a file there
    is not this repository's, so the caller fails CLOSED on it."""
    base = root / ref[2:]  # strip leading "./" or "$/"
    try:
        root_n = os.path.realpath(root)
        base_n = os.path.realpath(base)
        if os.path.commonpath([root_n, base_n]) != root_n:
            return None
    except ValueError:
        return None
    return base


def read_local_history_file(root: Path, ref: str) -> "str | None":
    """Text of the file a local ref names: `<root>/<ref[2:]>` itself when it is
    a `.yml`/`.yaml` (a reusable workflow), else that directory's `action.yml`
    or `action.yaml`. None when no candidate file is readable, or when the
    ref resolves outside the repository root."""
    base = local_ref_path(root, ref)
    if base is None:
        return None
    candidates = [base] if base.suffix in (".yml", ".yaml") else [
        base / "action.yml", base / "action.yaml"]
    for cand in candidates:
        try:
            return cand.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):   # ValueError: an embedded NUL byte
            continue
    return None


def local_action_needs_history(root: Path, ref: str) -> bool:
    """True when the local action `ref` names, or any local action or reusable
    workflow it reaches through nested `uses:` references, runs a git-history
    op. A composite action routinely delegates to another local action, and the
    inner one can be the step that walks history. Any link that cannot be read
    (or a chain deeper than `MAX_LOCAL_ACTION_DEPTH`) fails CLOSED: it cannot
    be PROVEN history-free. A cycle terminates on the visited set."""
    seen: set[str] = set()
    queue: list[tuple[str, int]] = [(ref, 0)]
    while queue:
        cur, depth = queue.pop()
        if cur in seen:
            continue
        seen.add(cur)
        if depth > MAX_LOCAL_ACTION_DEPTH:
            return True
        text = read_local_history_file(root, cur)
        if (text is None or has_git_history_op(text)
                or inline_parent_operand_depth(text)):
            return True
        queue += [(m.split("@")[0].strip(), depth + 1)
                  for m in NESTED_LOCAL_USES_RE.findall(text)]
    return False


def index_local_scripts(root: Path, keys: Iterable[str]) -> tuple[set[str], dict[str, int]]:
    """Invoked first-party scripts (`script_ref_key` keys) that need full
    history, and the finite checkout depth each remaining script's parent-only
    revision operands need. A build-tool file (`Makefile`, snapcraft) counts
    only when it exists."""
    refs = {key for key in keys
            if (script_key_parts(key)[1] not in BUILD_TOOL_SCRIPT_REFS
                or (local_script_path(root, key) or Path()).is_file())}
    history = {key for key in refs if local_script_needs_history(root, key)}
    depths: dict[str, int] = {}
    for key in refs - history:
        depth = script_parent_depth(read_local_script(root, key) or "")
        if depth:
            depths[key] = depth
    return history, depths


def index_local_actions(root: Path, refs: Iterable[str]) -> set[str]:
    """Local `uses:` refs whose action or reusable workflow runs a history op,
    directly or through a nested local reference. Anything unproven fails closed
    (see `local_action_needs_history`)."""
    return {ref for ref in refs if is_local_uses(ref) and local_action_needs_history(root, ref)}


def job_needs_git_history(run_blob: str, uses_values: Iterable[str], script_keys: Iterable[str],
                          job_name: str, local_actions: set[str], local_scripts: set[str]) -> bool:
    """True when shallowing this job's checkout would break it.

    `run_blob` is the job's `run:` text, `uses_values` its raw `uses:` values,
    `script_keys` the first-party scripts its steps invoke. A local action may
    run the git op internally (the workflow shows only `uses: ./...`), so the
    per-scan indexes are consulted. A changeset/release/version job name almost
    always needs history even when the op hides in an invoked script, so it is
    never recommended for shallowing.
    """
    uses_values = list(uses_values)
    if has_git_history_op(run_blob) or has_git_history_op("\n".join(uses_values)):
        return True
    if any(uses.split("@")[0].strip() in local_actions for uses in uses_values):
        return True
    if any(key in local_scripts for key in script_keys):
        return True
    return bool(HISTORY_JOB_NAME_RE.search(job_name))
