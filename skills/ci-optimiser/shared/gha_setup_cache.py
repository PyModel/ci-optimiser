"""Whether a `setup-*` action step restores a dependency cache with no `cache:` input.

ci-speedup prices the cache it measures from this verdict and ci-score credits
Dependency caching from it, so both engines read one table. Engine-specific
narrowing (ci-score's version comments and runner gate) stays in the engine.

Defaults, read from each action's `action.yml`:
  * `actions/setup-go`   - `cache`, default on from v4.
  * `astral-sh/setup-uv` - `enable-cache`, default `auto` from v5 (on only on
    GitHub-hosted runners; counting it as on everywhere can only withhold).
  * `ruby/setup-ruby`    - `bundler-cache`, default off.
Every other `setup-*` action is switched by `cache:` and is off without it.

`actions/setup-node` from v5 also caches with no `cache:` input when the
`package.json` at `$GITHUB_WORKSPACE` names the package manager, unless
`package-manager-cache` (default `true`) is set to anything but `true`; setup-node
reads it as `(input || 'true').toUpperCase() === 'TRUE'`. The field rule differs
by major (`getNameFromPackageManagerField` in each tag's `src/main.ts`):
  * v5.0.0 - top-level `packageManager` only, `^(?:\\^)?(npm|yarn|pnpm)@`: npm,
    yarn and pnpm auto-cache, and a bare `npm` (no `@`) does not.
  * v6+    - `devEngines.packageManager` (an object or array of objects, by
    `.name`) first, then top-level `packageManager`, each matched against
    `^(\\^)?npm(@.*)?$`: npm only.
"""
from __future__ import annotations

import re
from typing import Any

# {action: (the input that switches its cache, first major whose default is on,
# or None when the default is off)}
INPUTS: dict[str, tuple[str, int | None]] = {
    "actions/setup-go": ("cache", 4),
    "astral-sh/setup-uv": ("enable-cache", 5),
    "ruby/setup-ruby": ("bundler-cache", None),
}
# Actions that restore a dependency cache of their own without a `setup-*` shape.
SELF_CACHING_ACTIONS = (
    "swatinem/rust-cache", "gradle/actions/setup-gradle", "gradle/gradle-build-action",
    "mozilla-actions/sccache-action", "hendrikmuhs/ccache-action", "bahmutov/npm-install",
)
SETUP_NODE_AUTO_CACHE_FROM_MAJOR = 5
OFF_VALUES = ("false", "no", "off")
_SETUP_NODE_V5_MANAGER = re.compile(r"^(?:\^)?(npm|yarn|pnpm)@")
_SETUP_NODE_NPM = re.compile(r"(\^)?npm(@.*)?")  # fullmatch = JS ^...$


def ref_major(ref: str) -> int | None:
    """The major a version tag names (`v5`, `v5.1`, `5.1.2`), or None.

    A commit SHA names no major, even one starting with digits (`@49933ea5...`
    is not major 49933), and neither does a branch: both take the unknown-major
    path, where a default-on action counts as caching and setup-node is decided
    only when its v5 and v6+ rules agree.
    """
    match = re.fullmatch(r"v?(\d+)(?:\.\d+){0,2}", (ref or "").strip())
    if not match or len(match.group(1)) > 4:
        return None
    return int(match.group(1))


def setup_node_auto_cache(major: int | None, package_json: Any) -> str:
    """setup-node's automatic cache for one parsed `package.json`: `on`, `off`,
    or `maybe` when the file is unknown or the v5 and v6+ rules disagree on a
    ref that names no major. A value of the wrong type is skipped as the JS does."""
    if not isinstance(package_json, dict):
        return "maybe"

    def v5() -> bool:
        manager = package_json.get("packageManager")
        return isinstance(manager, str) and bool(_SETUP_NODE_V5_MANAGER.match(manager))

    def v6() -> bool:
        dev = package_json.get("devEngines")
        dev_manager = dev.get("packageManager") if isinstance(dev, dict) else None
        items = (dev_manager if isinstance(dev_manager, list) else [dev_manager]) if dev_manager else []
        for item in items:
            name = item.get("name") if isinstance(item, dict) else None
            if isinstance(name, str) and _SETUP_NODE_NPM.fullmatch(name):
                return True
        manager = package_json.get("packageManager")
        return isinstance(manager, str) and bool(_SETUP_NODE_NPM.fullmatch(manager))

    if major is None:
        old, new = v5(), v6()
        return ("on" if old else "off") if old == new else "maybe"
    if major == SETUP_NODE_AUTO_CACHE_FROM_MAJOR:
        return "on" if v5() else "off"
    return "on" if v6() else "off"


def state(uses: str, with_in: dict[str, Any], package_json: Any = None) -> str:
    """Whether the `uses:` step restores a cache: `on`, `off`, `maybe` (it
    depends on a repository file that is unknown) or `expr` (its cache input is
    an unevaluated `${{ ... }}` expression).

    An input that is set decides it; an absent input falls back to the action's
    own default, never to "off". `package_json` is the parsed file setup-node
    reads, or None when it is unknown or not the file this step reads.
    """
    action, _, ref = uses.partition("@")
    action = action.strip().lower()
    major = ref_major(ref)
    input_name, on_from = INPUTS.get(action, ("cache", None))
    raw = with_in.get(input_name)
    node_auto = action == "actions/setup-node" and (
        major is None or major >= SETUP_NODE_AUTO_CACHE_FROM_MAJOR)
    if raw is not None:
        value = str(raw).strip()
        if "${{" in value:
            return "expr"
        if not value and node_auto:
            # setup-node v5+: `if (cache) {...} else if (packagemanagercache) {auto}`,
            # so an empty `cache:` falls through to the automatic cache.
            raw = None
        else:
            return "off" if (not value or value.lower() in OFF_VALUES) else "on"
    if on_from is not None and (major is None or major >= on_from):
        return "on"
    if node_auto:
        manager_cache = with_in.get("package-manager-cache")
        manager_value = "" if manager_cache is None else str(manager_cache).strip()
        if "${{" in manager_value:
            return "expr"
        if manager_value and manager_value.upper() != "TRUE":
            return "off"
        return setup_node_auto_cache(major, package_json)
    return "off"
