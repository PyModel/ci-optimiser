"""Read-only GitHub CLI transport, fixture replay, and process-wide fetch limits."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

# Keep the collector's log channel for both script and library callers.
logger = logging.getLogger("collect_runs")


# =============================================================================
# gh client — minimal wrapper around the gh CLI
# =============================================================================

# Filesystem-safe chars a fixture filename may contain verbatim; everything
# else in the endpoint string collapses to `_`. Kept as a plain set (no `re`
# import) so this helper — the whole surface of the replay seam outside the
# class — stays a trivial, auditable one-off.
_FIXTURE_SAFE_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-"
)


# The one pair of REAL colliding endpoints the pipeline actually issues: a monthly-
# volume window (`created=>=X`) and a pinned sampling window (`created=<=X`) differ
# only in an operator whose chars are both unsafe, so both used to collapse to
# `…_created___X` — opposite windows, one filename. Spell the operators out BEFORE the
# safe-char pass so they survive it. Order matters: `>=`/`<=` before the bare forms.
_FIXTURE_OPERATOR_WORDS = ((">=", "gte"), ("<=", "lte"), (">", "gt"), ("<", "lt"))


def _fixture_name(endpoint: str, ext: str) -> str:
    """Deterministic, filesystem-safe fixture filename for a gh `endpoint`
    string, shared by replay mode (`GhClient` reads it from
    `CI_SPEEDUP_GH_FIXTURES`) and record mode (`GhClient` writes it to
    `CI_SPEEDUP_GH_RECORD`) — the two must agree on the mapping or a
    recording never replays. Comparison operators are spelled out (`>=` → `gte`),
    then every remaining char outside `[A-Za-z0-9._-]` becomes `_`; endpoints whose
    safe form exceeds 200 chars are truncated to 200 and suffixed with an 8-char
    sha256 hash of the FULL endpoint (so two long `contents/` paths that differ only
    past char 200 stay distinct).

    Still LOSSY in principle: the char→`_` mapping is not injective, so two DISTINCT
    short endpoints could in theory map to one filename, and the sha8 disambiguation
    only fires on the >200-char branch. The one collision the pipeline ACTUALLY
    issued (the `created=>=` / `created=<=` windows above) is now spelled out of
    existence, and `GhClient._record` RAISES on any collision it does see rather than
    overwriting — because last-writer-wins there means replay serves one endpoint's
    body under another's name, i.e. valid-but-WRONG JSON (a `{"default_branch":…}`
    body answering a check-runs request reads back as "this commit ran no checks").
    Do not ASSUME distinct endpoints yield distinct filenames; rely on the guard."""
    endpoint_safe = endpoint
    for op, word in _FIXTURE_OPERATOR_WORDS:
        endpoint_safe = endpoint_safe.replace(op, word)
    safe = "".join(c if c in _FIXTURE_SAFE_CHARS else "_" for c in endpoint_safe)
    if len(safe) > 200:
        safe = safe[:200] + hashlib.sha256(endpoint.encode()).hexdigest()[:8]
    return f"{safe}.{ext}"


# =============================================================================
# Fetch concurrency — ONE process-wide pool + ONE token-wide rate governor
# =============================================================================
#
# Every gh call this module makes is an idempotent, latency-bound GET. They are
# issued through ONE shared, bounded pool (`_fetch_pool`) rather than a pool per
# call site: a pool per workflow spends most of its life partly-idle (an 8-wide
# pool over 10 runs = one full wave + a 25%-utilised tail, then teardown), and N
# live pools can put N × width calls in flight at once. One shared executor makes
# the in-flight ceiling exactly `_FETCH_CONCURRENCY`, everywhere, always.
#
# WIDTH 12 — the measured-safe default, raised from the original 8 (see the block below for
# the before/after and why 12). It is env-overridable via `CI_SPEEDUP_FETCH_CONCURRENCY`.
#
# The re-orchestration to ONE shared pool was itself peak-neutral: 8 was exactly the width
# this module already used at its three pre-existing pooled call sites, so consolidating them
# did not raise peak in-flight. Raising the DEFAULT to 12 does raise it — peak is now 12, up
# from 8 (and the raw-log prefetch buffer scales with it; see `_TEXT_WINDOW`). Peak
# concurrency is NOT the whole rate-limit story, though (see `_REST_RATE_PER_MIN`): finishing
# the same ~700 calls faster also raises the SUSTAINED request rate, and GitHub's binding
# secondary limit is a rate. The governor below is what makes that rate safe; the width is
# what bounds the blast radius when it isn't.
#
# The precondition for a wider pool — rate-limit DETECTION + BACKOFF — has now LANDED (the
# main merge). Every live call funnels through `GhClient._invoke`, which classifies a
# secondary-limit 403/429, honours the server's `retry-after` / `x-ratelimit-reset`, retries
# with jittered backoff, pauses every worker (`_record_block`), and trips a global breaker
# on a sustained block. A lost 403 is no longer silent data loss, and every live attempt
# (including `_invoke` retries and `_paginate`'s page 2+) is paced by the governor below.
#
# DEFAULT WIDTH = 12, up from the original 8, with the before/after the earlier comment
# here asked for. The pass is latency-bound (each `gh api` call is a fresh subprocess +
# TLS handshake, ~0.5s), so more in-flight calls is a near-linear wall-clock win. Measured
# on gravitational/teleport (541 sampled runs — the largest CI history in the dogfood set,
# and the WORST case for the secondary rate limit): 8 → 151s, 12 → 120s (−21%), 16 → 110s
# (−27%), all with ZERO rate-limit blocks and identical findings. Smaller repos see −30-41%
# at width 12-16 (mid-size 6-repo A/B). 12 is the DEFAULT because it clears the worst case
# with margin: width 20 on that same repo DID trip GitHub's secondary limit (2x SLOWER +
# half the findings dropped) — the governor below assumes 1 point/request, but the
# `actions/*` endpoints cost more, so a wide-enough burst outruns it. 12 stays comfortably
# under that cliff.
#
# The knob is env-overridable (`CI_SPEEDUP_FETCH_CONCURRENCY`) for operators on a DEDICATED
# token who want to push toward 16 — but note ~20+ risks the secondary-limit trip on very
# large repos. That trip is no longer silent: an up-front block renders a loud
# `collection_failed` banner (see the `diagnose_unavailability` fix), so an over-eager
# override fails visibly rather than shipping a quiet half-audit.
_FETCH_CONCURRENCY_DEFAULT = 12
# GitHub's hard secondary limit is "no more than 100 concurrent requests" (see the block
# below), so a width above 100 can never help and only guarantees the trip — clamp there.
_FETCH_CONCURRENCY_MAX = 100


def _resolve_fetch_concurrency() -> int:
    """Resolve the pool width from `CI_SPEEDUP_FETCH_CONCURRENCY`, defensively.

    The override is operator-supplied, so it must never crash the whole pass: a non-integer
    value (a typo) would otherwise raise at MODULE IMPORT and take the entire skill down, and
    a value < 1 would blow up later at `ThreadPoolExecutor(max_workers=...)` mid-run. Both
    degrade to the safe default instead, with a warning. The width is also clamped to
    [1, 100] — 100 is GitHub's documented concurrent-request ceiling, above which a wider
    pool cannot help and only guarantees the secondary-limit trip."""
    raw = os.environ.get("CI_SPEEDUP_FETCH_CONCURRENCY")
    if not raw:
        return _FETCH_CONCURRENCY_DEFAULT
    try:
        width = int(raw)
    except ValueError:
        logger.warning("CI_SPEEDUP_FETCH_CONCURRENCY=%r is not an integer; using default %d",
                       raw, _FETCH_CONCURRENCY_DEFAULT)
        return _FETCH_CONCURRENCY_DEFAULT
    clamped = max(1, min(width, _FETCH_CONCURRENCY_MAX))
    if clamped != width:
        logger.warning("CI_SPEEDUP_FETCH_CONCURRENCY=%d out of range [1, %d]; clamped to %d",
                       width, _FETCH_CONCURRENCY_MAX, clamped)
    return clamped


_FETCH_CONCURRENCY = _resolve_fetch_concurrency()

# PEAK-MEMORY bound on the raw-log (text) prefetch — see `GhClient.prefetch_text`.
#
# Job logs are the heaviest responses in the pass (multi-MB each). A flat `pool.map` over
# the whole log plan holds EVERY planned log live at once (O(plan) — hundreds of MB to GB
# on a large repo); the serial path it replaced held exactly one. So the log plan is drained
# through a window: at most `_TEXT_WINDOW` logs parked at any moment, refilled once the
# parked count drops to `_TEXT_LOW_WATER`.
#
# The low-water mark is what keeps the refills WAVES rather than a serial trickle: refilling
# on every single pop would issue batches of one. At the default width 12, 24/12 means each
# refill is a 12-endpoint batch — a full-width wave — with one wave's worth of results
# already in hand. Both scale with `_FETCH_CONCURRENCY`, so a wider pool raises the peak
# raw-log (multi-MB each) buffer proportionally: width 12 parks up to 24 logs live (vs 16 at
# the old width 8), a ~50% higher peak-memory ceiling that a raised override scales further.
_TEXT_WINDOW = 2 * _FETCH_CONCURRENCY      # 24 at the default width 12
_TEXT_LOW_WATER = _FETCH_CONCURRENCY       # 12 at the default width 12

# ---------------------------------------------------------------------------
# WHAT GITHUB ACTUALLY LIMITS (read this before touching the two constants below)
# ---------------------------------------------------------------------------
#
# From "Rate limits for the REST API" → Secondary rate limits, verbatim:
#
#   "No more than 100 concurrent requests are allowed. This limit is shared across the
#    REST API and GraphQL API."
#   "No more than 900 points per minute are allowed for REST API endpoints, and no more
#    than 2,000 points per minute are allowed for the GraphQL API endpoint."
#   "In general, no more than 80 content-generating requests per minute [...] are allowed."
#
# The 900 is an **AGGREGATE** budget for the token across the whole REST API — NOT a
# per-route allowance. The giveaway is the sentence's own parallel structure: the GraphQL
# half scores 2,000/min against "the GraphQL API endpoint", which is a SINGLE route. There
# is no per-route allowance anywhere in GitHub's rate-limit documentation; the only other
# secondary limits are the 100-concurrent and 80-content-generating ones, both per-token.
#
# An earlier version of this module keyed the token bucket PER ROUTE and cited "900 points
# per minute per REST route". That was a misreading, and it made the governor close to
# inert: N routes × one bucket each = N × the budget admissible in aggregate, and a route
# whose key was never collapsed (a per-SHA check-runs read, a per-file `contents` read) got
# a fresh full bucket on every call — i.e. no pacing at all. The bucket is now GLOBAL: one
# bucket for the process, which is the thing GitHub scores.
#
# Every call this module issues is a GET = 1 point, so points == requests here.

# SUSTAINED pace for the WHOLE REST API on this token, in requests/minute.
#
# 600/min is 67% of the documented 900. The remaining third is not slack for its own sake:
#   * the budget is the TOKEN's, and the user's `gh` token is usually also driving their
#     shell, their editor, and any other tooling in the session — we do not get all 900;
#   * "Some REST API endpoints have a different point cost that is not shared publicly"
#     (GitHub's words), so a request is a LOWER BOUND on its point cost, not a known one;
#   * a 403 still COSTS: `_invoke`'s backoff/`retry-after` recovery (see `_FETCH_CONCURRENCY`)
#     turns it into a slower run rather than lost data, but an exhausted retry budget is lost
#     data again, and every block pauses the whole pool. Riding at 94% of the ceiling to lean
#     on that recovery path is not a tradeoff worth making for wall-clock we do not measurably
#     gain — see below.
#
# It costs nothing measurable: the pass is latency-bound at width 8 (measured ~534 calls/min
# on `better-auth/better-auth`), so a 600/min sustained cap does not bind on a real repo.
# It binds exactly where it should — a large repo whose responses come back fast enough for
# the pool to outrun the budget.
_REST_RATE_PER_MIN = 600

# BURST allowance, in requests — the token bucket's CAPACITY, deliberately decoupled from
# the refill rate.
#
# A token bucket admits, in any 60s window, at most `capacity + rate × 60` requests. So a
# bucket whose capacity IS the per-minute budget admits TWICE the budget in the first
# minute of a cold start — which is the exact shape of a large repo's job-listing wave and
# the exact failure the governor exists to prevent. Capacity is therefore its own knob:
#
#     worst case in any 60s window = _REST_BURST + _REST_RATE_PER_MIN
#                                  =         100 +                600  =  700  <  900 ✅
#
# 100 requests of cold-start burst is still ~12 full waves at width 8, so a small repo
# (whose whole pass is a few hundred latency-bound calls) never notices the governor; a
# large one is paced from the first second instead of the 44th.
_REST_BURST = 100

_ROUTE_ID_RE = re.compile(r"\d+")
# A commit SHA / tree-ish in a path segment: hex, 7-40 chars. `abc` (3) and a workflow
# FILE NAME (`ci.yml` — has a dot) are correctly excluded; `deadbeef` is not a route.
_ROUTE_SHA_RE = re.compile(r"[0-9a-f]{7,40}")


def _route_key(endpoint: str) -> str:
    """A TEMPLATED-ROUTE LABEL for an endpoint — `repos/*/*/actions/runs/*/jobs` — used
    for DEBUG observability ("which family is the governor pausing on?"), NOT for
    admission control.

    ADMISSION IS GLOBAL (`_RestRateLimiter` holds ONE bucket): GitHub's 900 points/min is
    an aggregate budget for the token across the REST API, so a per-route bucket would
    admit `N_routes × the budget` and is not a partition of anything GitHub scores. It is
    emphatically NOT "more conservative" to key more narrowly — more buckets means MORE
    admissions, which is precisely how the earlier per-route version of this governor came
    to pace almost nothing.

    The template collapses every part of the path that is a PARAMETER rather than a route:

      * owner and repo (`repos/{owner}/{repo}/…`) — a process auditing N repos is hitting
        ONE route as far as GitHub is concerned;
      * numeric ids (run / job / workflow);
      * SHA-shaped hex segments — `commits/{sha}/check-runs` is one route, not one per
        commit;
      * everything under `/contents/` — `contents/.github/workflows/ci.yml` and
        `contents/.github/workflows/release.yml` are one route, not one per file (and the
        path can contain slashes, so it collapses to a single `*`).
    """
    segs = endpoint.split("?", 1)[0].split("/")
    out: list[str] = []
    i = 0
    while i < len(segs):
        seg = segs[i]
        if seg == "repos" and i + 2 < len(segs):
            out.extend(["repos", "*", "*"])       # {owner}/{repo} are params, not routes
            i += 3
            continue
        if seg == "contents":
            out.extend(["contents", "*"])         # {path} may contain slashes — one param
            break
        out.append("*" if (_ROUTE_ID_RE.fullmatch(seg) or _ROUTE_SHA_RE.fullmatch(seg))
                   else seg)
        i += 1
    return "/".join(out)


class _RestRateLimiter:
    """ONE token bucket for the whole REST API on this token, pacing live gh calls at
    `_REST_RATE_PER_MIN` (see the constants above for why the bucket is global, and what
    GitHub's documentation actually says).

    The bucket holds up to `burst` tokens (`_REST_BURST`) and refills at `per_min / 60`
    tokens/sec. `acquire(route)` takes one token, blocking exactly long enough for the next
    token to accrue when the bucket is dry. `route` is a LABEL — it appears in the DEBUG
    line and nowhere else; it does not select a bucket. The limiter is shared across the
    fetch pool's threads, so it paces the process's AGGREGATE request rate, not per thread.

    CAPACITY IS NOT THE PER-MINUTE BUDGET (see `_REST_BURST`). The most the bucket can
    admit in any 60s window is `burst + per_min`, so setting capacity = per_min would admit
    2× the documented budget from a cold start — the governor would only start pacing in
    the *second* minute of sustained load, and GitHub's secondary limit is precisely
    burst-sensitive. 100 + 600 = 700 < 900 keeps the worst case inside the budget.

    `now`/`sleep` are injected so the pacing is unit-testable against a fake clock
    (no real sleeping in tests)."""

    def __init__(self, per_min: int = _REST_RATE_PER_MIN,
                 burst: int = _REST_BURST,
                 now: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._capacity = float(burst)
        self._rate = per_min / 60.0          # tokens per second
        self._now = now
        self._sleep = sleep
        self._lock = threading.Lock()
        self._tokens = float(burst)
        self._last = now()

    # Floating-point slack on the "is a whole token available?" test. `wait` is computed as
    # exactly the time for the missing fraction of a token to accrue, but
    # `tokens + wait * rate` re-rounds to a hair UNDER 1.0 — so an exact `>= 1.0` can loop
    # forever, sleeping ever-tinier slivers and never admitting. One nanosecond of a token
    # is not a rate-limit risk; an infinite loop in the fetch path is.
    _TOKEN_EPS = 1e-9

    def acquire(self, route: str = "") -> None:
        while True:
            with self._lock:
                now = self._now()
                tokens = min(self._capacity,
                             self._tokens + max(0.0, now - self._last) * self._rate)
                self._last = now
                if tokens >= 1.0 - self._TOKEN_EPS:
                    self._tokens = max(0.0, tokens - 1.0)
                    return
                self._tokens = tokens
                wait = (1.0 - tokens) / self._rate
            logger.debug("rate governor: REST budget dry (next call on route %s) — "
                         "pausing %.2fs", route or "?", wait)
            self._sleep(wait)


_POOL_LOCK = threading.Lock()
_FETCH_POOL: ThreadPoolExecutor | None = None


def _fetch_pool() -> ThreadPoolExecutor:
    """The one process-wide fetch executor (lazily created, never shut down —
    interpreter exit joins its threads). Every concurrent gh site maps over THIS pool,
    so at most `_FETCH_CONCURRENCY` gh calls are ever in flight for the whole run, no
    matter how many fan-out sites are active."""
    global _FETCH_POOL
    with _POOL_LOCK:
        if _FETCH_POOL is None:
            _FETCH_POOL = ThreadPoolExecutor(max_workers=_FETCH_CONCURRENCY,
                                             thread_name_prefix="gh-fetch")
        return _FETCH_POOL


# Sentinel for "not in the prefetch buffer" (None is a legitimate buffered value —
# a failed fetch — and must not be confused with a miss).
_NO_PREFETCH = object()


# --- failure classification + retry policy ------------------------------------
#
# Every live gh call funnels through `GhClient._invoke`, so the retry/backoff
# policy is stated ONCE here rather than per call site. The failure mode this
# exists to kill: a GitHub secondary-rate-limit block used to be indistinguishable
# from a 404 — both were a `returncode != 0` logged at DEBUG (invisible at the
# default INFO level) that returned `None`. A rate-limited run therefore SHRANK
# its own sample and still rendered a confident, plausible, WRONG report. A
# truncated sample presented as complete is a false negative; it must be loud.

# Attempts per endpoint (the first try plus retries) for a RETRYABLE failure.
_GH_MAX_ATTEMPTS = 3
# GitHub's documented floor for a secondary-rate-limit block: "wait at least one
# minute before retrying". Also the FLOOR under any header-derived rate-limit wait:
# an `x-ratelimit-reset` describes the PRIMARY hourly bucket, so a secondary block
# discovered seconds before that bucket rolls over would otherwise back off ~3s,
# retry into the same block, and burn the whole attempt budget in a few seconds.
_GH_RATE_LIMIT_FLOOR_S = 60.0
# Base for the transient (5xx / timeout) backoff: 1s / 2s / 4s, plus jitter.
_GH_TRANSIENT_BASE_S = 1.0
# Random jitter added to EVERY backoff (both paths). Without it, N concurrent
# workers blocked at the same instant compute the identical wait, wake together,
# and fire N simultaneous requests straight back into the limit — the classic
# thundering herd, which burns the attempt budget in lockstep.
_GH_JITTER_S = 5.0
# Ceiling on any single sleep. A primary-limit `x-ratelimit-reset` can be an hour
# out; blocking a whole audit on that is worse than giving up and surfacing a loud
# coverage gap, so we cap the wait and let the attempt budget run out.
_GH_MAX_BACKOFF_S = 300.0
# --- the GLOBAL circuit breaker -----------------------------------------------
# The attempt budget above is PER CALL. That alone makes a sustained OUTAGE (a
# primary 5000/hr bucket exhausted mid-audit with its reset 40 minutes out; a
# GitHub 5xx incident; an API that accepts the connection and never answers)
# unbounded in aggregate: every remaining call burns its attempts, gives up — and
# the NEXT call starts fresh at attempt 1. Several hundred remaining calls is HOURS
# of wall-clock with no terminal condition: a fast wrong answer traded for a hang,
# which is its own product failure.
#
# So the "better to fail loudly than hang" rule is applied GLOBALLY, at the client:
# once either budget below is spent, the client is terminally `gave_up`, every later
# call short-circuits to None WITHOUT sleeping or spawning a subprocess, and
# `collect()` aborts through the same disclosed-coverage-gap path the workflow-list
# failure uses.
#
# The breaker counts EVERY retryable exhaustion — rate limit, 5xx, AND timeout —
# not just rate limits. An earlier revision fed it only rate-limit give-ups, which
# left the worst case completely unbounded: a hung API times out each attempt at
# `timeout` seconds (60 for json, 90 for text), so ONE endpoint costs 3 minutes and
# a several-hundred-call audit is still the multi-hour hang the breaker exists to
# kill. A timeout means the same thing a 5xx does — "the data exists; GitHub isn't
# giving it to us" — and a sustained one has to end the run just as loudly.
#
# Consecutive exhaustions (each already cost `_GH_MAX_ATTEMPTS` tries and their
# backoffs) before the breaker trips. Two is enough evidence that the failure is
# sustained rather than a one-off burst we out-waited; a single success resets the
# count, so a healthy audit with two unlucky calls spread across it never trips.
_GH_MAX_GIVEUPS = 2
# Cumulative seconds this client may spend SLEEPING on backoff (rate-limit or
# transient) across the WHOLE run. An audit that has already burned this much
# waiting is not going to finish inside a useful wall-clock; abort with a disclosed
# gap instead.
_GH_TOTAL_BACKOFF_BUDGET_S = 900.0
# Pages a single paginated endpoint may walk before we stop and shout. 100
# items/page × 50 pages far exceeds any real run's job count or commit's check
# count; a walk that long means the stop condition is broken, and spinning against
# the API forever is worse than a loud gap.
_GH_MAX_PAGES = 50

_HTTP_STATUS_RE = re.compile(r"http\D{0,3}(\d{3})", re.IGNORECASE)
# The status line `gh api -i` prints as the first stdout line: `HTTP/2.0 403 Forbidden`.
_HTTP_STATUS_LINE_RE = re.compile(r"^HTTP/[\d.]+\s+(\d{3})", re.IGNORECASE)


def _http_status_from_stderr(stderr: str) -> int | None:
    """The HTTP status gh reported, parsed out of its stderr line (gh writes
    e.g. `gh: Not Found (HTTP 404)` or `HTTP 403: ... (https://api.github.com/…)`).
    None when the message carries no recognisable status (gh not installed, a
    network error, an auth failure)."""
    m = _HTTP_STATUS_RE.search(stderr or "")
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:                                          # pragma: no cover
        return None


# The blank-line terminators that can end an HTTP header block. `subprocess.run(
# text=True)` applies universal-newline translation, so a live gh response reaches us
# with `\n` only — the `\r`-bearing forms exist for a stub/pipe that hands us raw bytes.
_HEADER_TERMINATORS = ("\n\n", "\n\r\n", "\r\n\r\n", "\r\n\n")


def _split_header_block(rest: str) -> tuple[str, str] | None:
    """Split the post-status-line stdout at the FIRST blank line — the real HTTP
    framing boundary — into (header block, body). None when there is NO blank line
    at all, i.e. the header block is unterminated and the split cannot be trusted.

    Scans only far enough to find the terminator (a `find`, not a full line-split of
    the payload): a job log is multi-MB, and materializing every one of its lines to
    locate a boundary that lives in the first ~1KB is O(n) work and a transient copy
    of the whole body on every fetch."""
    if rest.startswith("\n"):                   # blank line immediately: no headers
        return "", rest[1:]
    if rest.startswith("\r\n"):
        return "", rest[2:]
    best: tuple[int, int] | None = None         # (index, terminator length)
    for term in _HEADER_TERMINATORS:
        i = rest.find(term)
        if i == -1:
            continue
        if best is None or i < best[0] or (i == best[0] and len(term) > best[1]):
            best = (i, len(term))
    if best is None:
        return None
    i, n = best
    return rest[:i], rest[i + n:]


def _split_headers_body(stdout: str) -> tuple[int | None, dict[str, str], str]:
    """Split the stdout of `gh api -i` into (status, headers, body).

    Every live call runs with `-i` (see `GhClient._invoke`), which prints the
    response's status line + headers, a blank line, then the body — on SUCCESS and
    on FAILURE alike. Verified against live endpoints on both paths: a 404 puts the
    header block (including `x-ratelimit-reset`) on stdout while gh's message goes to
    stderr, and the job-log SUCCESS path (`/jobs/{id}/logs` → 302 → blob storage)
    yields exactly ONE header block — Go's HTTP client follows the redirect and prints
    only the final response — so every log byte crosses this seam intact. One request
    therefore yields both the body AND the server's own retry guidance; the
    alternative (a second `gh api -i` probe fired at the endpoint that just
    rate-limited us, from every blocked worker) is exactly what GitHub's
    secondary-limit guidance tells you not to do.

    The split point is the first blank line AFTER the status line, so a body that
    happens to contain `\\n\\nKey: value` cannot move it.

    Two degrade-to-raw cases return `(None, {}, stdout)` — the ENTIRE stdout, unharmed,
    so a malformed split can never silently truncate (or empty) a job log:
      - no status line at all (never seen from gh; a stub/pipe could produce it);
      - a status line + headers with NO terminating blank line. This one used to fall
        out of the loop with `body = ""` and hand back an EMPTY body on a SUCCESSFUL
        (`rc == 0`) call — a job log silently reading as empty, which `_persist_pole_logs`
        would take as a fetched-but-empty log rather than a gap: precisely the
        silent-drop class this seam exists to kill.

    NOTE the body is not byte-for-byte identical to the wire: `subprocess.run(text=True)`
    applies universal-newline translation upstream of us, so a lone `\\r` in a job log
    (a progress bar) is already an `\\n` by the time we see it. That is pre-existing and
    orthogonal to the split; what this function guarantees is that it neither drops nor
    reorders what `text=True` handed it."""
    if not stdout:
        return None, {}, ""
    first, sep, rest = stdout.partition("\n")
    m = _HTTP_STATUS_LINE_RE.match(first.strip())
    if not sep or not m:
        return None, {}, stdout
    split = _split_header_block(rest)
    if split is None:                           # unterminated header block
        return None, {}, stdout
    head, body = split
    status = int(m.group(1))
    headers: dict[str, str] = {}
    for line in head.splitlines():
        key, kv_sep, value = line.partition(":")
        if kv_sep:
            headers[key.strip().lower()] = value.strip()
    return status, headers, body


# `gh api` REFUSES to print a response containing terminal escape sequences unless
# this flag is passed — it exits 1 with "the response contains terminal escape
# sequences" while the HTTP status is a perfectly good 200. CI job logs are
# COLOURED, so without the flag essentially every log fetch fails, and it fails in
# the quietest possible way: job logs are always fetched `allow_missing=True` (an
# expired log is a legitimate absence), so the failure is not even counted. Measured
# 2026-09-15 against a live repo: all 13 reds came back `log-unavailable` while all
# 13 logs were served 200 at ~450KB each.
#
# Asking for that output moves gh's duty onto us: whatever it hands back is
# sanitised here (`_strip_terminal_escapes`) before any consumer — or any rendered
# report — can see it. A log line is attacker-influenced content.
_ESCAPE_FLAG = "--allow-escape-sequences"

# Discovered ONCE per process, not per call: a gh too old to know the flag rejects
# it with "unknown flag", and paying for that rejection on every one of a repo's
# logs would double the log budget.
_ESCAPE_FLAG_SUPPORTED = True
_ESCAPE_FLAG_LOCK = threading.Lock()

# CSI (`ESC[…`, with any of the `<=>?` private-parameter openers), OSC
# (`ESC]…BEL` / `ESC]…ESC\`), and every other ESC-led sequence: an optional run
# of intermediate bytes (0x20-0x2F) then one final byte (0x30-0x7E) — which
# covers `ESC(B` (what `tput sgr0` emits), `ESC=`/`ESC>` keypad modes, `ESC c`,
# and the classic two-character escapes alike.
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-9;:<=>?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[ -/]*[0-~]")
# The remaining C0 controls, minus the three that are ordinary text in a log:
# tab (\x09), newline (\x0a) and carriage return (\x0d).
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _strip_terminal_escapes(text: str) -> str:
    """Remove escape sequences and stray control characters from a response body.

    This is the other half of passing `_ESCAPE_FLAG`. gh withholds this output to
    protect the terminal; we ask for it anyway, so we owe the sanitising. Colour
    codes are dropped and the message they wrapped is kept — a log that says
    `\x1b[31mFAIL\x1b[0m test_login` still says `FAIL test_login`.
    """
    if not text or "\x1b" not in text and not _CONTROL_CHAR_RE.search(text):
        return text
    return _CONTROL_CHAR_RE.sub("", _ANSI_ESCAPE_RE.sub("", text))


def _gh_argv(endpoint: str) -> list[str]:
    """The `gh api` command line, with the escape-sequence flag while it is known
    to be supported."""
    argv = ["gh", "api", "-i"]
    if _ESCAPE_FLAG_SUPPORTED:
        argv.append(_ESCAPE_FLAG)
    argv.append(endpoint)
    return argv


def _flag_was_rejected(stderr: str) -> bool:
    """Did this gh reject the flag itself (as opposed to failing the request)?"""
    s = (stderr or "").lower()
    return _ESCAPE_FLAG in s and ("unknown flag" in s or "unknown shorthand" in s
                                  or "flag provided but not defined" in s)


def _classify_gh_failure(stderr: str, status: int | None = None,
                         headers: dict[str, str] | None = None) -> str:
    """Bucket a failed `gh api` call by what the failure MEANS, which is what
    decides whether we retry and whether it counts as a coverage gap:

      `rate_limit`   — 429, or ANY message that says rate limit / abuse detection.
                       RETRYABLE with backoff; if it never succeeds it is a REAL
                       coverage gap (the data exists, we were blocked from it) —
                       loud even on an `allow_missing` endpoint.
      `server_error` — 5xx. RETRYABLE (transient); same coverage-gap rule.
      `auth`         — 401, or a 403 whose response says the credential is bad,
                       expired, or needs authentication. A repeated auth failure
                       after successful calls means the token stopped working.
      `not_found`    — 404. The `allow_missing` contract's intended case.
      `forbidden`    — a 403 that is NOT a rate limit (no admin on the audited
                       repo). Also an `allow_missing` case, never retried.
      `other`        — unclassifiable (no status in the message). Legacy
                       behaviour: honour `allow_missing`, do not retry.

    `status` and `headers` are the status line and header block `gh api -i`
    returned; when the status is absent we fall back to parsing gh's stderr message.

    THE HEADERS ARE EVIDENCE, and outrank the prose. `-i` already put
    `x-ratelimit-remaining: 0` / `retry-after` in hand, so a 403/429 carrying either
    is a rate limit *no matter what gh's message says*. Without this, a 403 whose
    body gh renders without the keywords classifies as `forbidden` — no retry, and
    on an `allow_missing` endpoint (which is EVERY job log) not even a count: a
    rate-limited audit that silently shrinks its own sample to nothing and reports
    zero errors. That is the exact silent-truncation bug this classifier exists to
    kill.

    The rate-limit KEYWORD is likewise decisive on its OWN — it does not require the
    status to parse. A stderr that literally says "You have exceeded a secondary rate
    limit" must never be classified `other` just because gh wrapped the message, a
    proxy rewrote it, or gh changed its format. A false positive costs one retry; a
    false negative costs a silently truncated report."""
    s = (stderr or "").lower()
    if status is None:
        status = _http_status_from_stderr(s)
    limited = ("rate limit" in s or "abuse detection" in s
               or "exceeded a secondary" in s)
    h = headers or {}
    # The response's OWN rate-limit evidence, for a status that CAN be one (a 404
    # served while the bucket happens to read 0 is still a 404).
    if status in (403, 429):
        remaining = str(h.get("x-ratelimit-remaining", "")).strip()
        if remaining == "0" or str(h.get("retry-after", "")).strip():
            return "rate_limit"
    if status == 429 or limited:
        return "rate_limit"
    if status == 401:
        return "auth"
    if status == 403 and (
            "bad credentials" in s
            or "requires authentication" in s
            or "token expired" in s
            or "token has expired" in s):
        return "auth"
    if status == 404:
        return "not_found"
    if status == 403:
        return "forbidden"
    if status is not None and 500 <= status <= 599:
        return "server_error"
    return "other"


class GhClient:
    def __init__(self) -> None:
        self.queries = 0
        self.errors = 0
        # The check-run sampling fetches concurrently (see _select_repr_shas), so
        # the `queries`/`errors` counters are read-modify-write under threads — guard
        # them. The gh subprocess itself is thread-safe (its own process); only these
        # tallies (and `_blocked_until` / `_recorded_from` below) need the lock.
        self._lock = threading.Lock()
        # Token-wide REST pacing for LIVE calls (replay never touches the network, so it
        # never acquires). Shared by every thread in `_fetch_pool`.
        self._governor = _RestRateLimiter()
        # PREFETCH BUFFER — how this module parallelises without restructuring every
        # consumer. `prefetch_json`/`prefetch_text` issue a batch of endpoints through
        # the shared pool and park each response here; the ordinary `json()`/`text()`
        # call at the original site then finds it already fetched. Consumption is
        # POP-ONCE (`_take_prefetched`), never a cache: a second request for the same
        # endpoint re-issues live, exactly as today. That keeps the run's gh call
        # multiset byte-identical to the serial version — this PR changes WHEN calls
        # are issued, never WHICH or HOW MANY.
        #
        # KEYED BY `(endpoint, allow_missing)`, NOT BY ENDPOINT ALONE. `allow_missing`
        # decides the ACCOUNTING RULE the fetch was made under (does a failure count
        # toward `errors`, and so toward the report's partial-coverage banner?). It is
        # applied at PREFETCH time, on a pool thread. If a value fetched under the
        # permissive rule could be served to a call site that passes the strict one, a
        # failure would already have gone uncounted and the consumer would just see
        # `None` — a manufactured silent drop. The flag is part of the key, so a
        # mismatched consumer MISSES the buffer and fetches live under its own rule
        # (and the mismatch is logged: it means a plan has drifted from its call site).
        #
        # A QUEUE PER KEY, not a single slot: a wave never skips an endpoint that is
        # already parked-but-unconsumed. Skipping is how a pop-once buffer quietly
        # becomes a cross-phase CACHE — a later call site would pop a value fetched in
        # an earlier phase instead of issuing its own call. Each planned endpoint is
        # fetched, parked, and popped in FIFO order, so plan N's response goes to call
        # site N.
        self._prefetched_json: dict[tuple[str, bool], deque[Any]] = {}
        self._prefetched_text: dict[str, deque[str | None]] = {}
        # The RAW-LOG plan, not yet fetched — see `prefetch_text` / `_pump_text`. A job log
        # is the heaviest response in the pass (multi-MB), so the text buffer is a bounded
        # WINDOW, not a flat wave: only `_TEXT_WINDOW` logs are ever held live, no matter
        # how long the plan is.
        self._text_plan: deque[str] = deque()
        # Prefetched-but-never-consumed endpoints would be calls the serial path never
        # made. Nothing should land here; a non-zero count at the end of a run means a
        # prefetch plan drifted from its call site, and is logged loudly.
        self.prefetch_unconsumed = 0
        # Shared rate-limit deadline (epoch seconds): when ANY worker is told to back
        # off, every worker waits — one client is shared across the fetch pool, and 8
        # threads independently hammering an endpoint GitHub just blocked is how a
        # 3-attempt budget evaporates in seconds. Read/written under `_lock`.
        self._blocked_until = 0.0
        # --- the global circuit breaker (see `_GH_MAX_GIVEUPS`) -------------------
        # Terminal: once set, every later call short-circuits to None WITHOUT sleeping,
        # so a sustained failure (rate limit, 5xx, OR timeout) ends the audit in bounded
        # time with a disclosed gap instead of hanging for hours. Read/written under
        # `_lock` (the fetch pool shares one client, so one worker's give-up must stop
        # the others too).
        self._gave_up = False
        self._had_successful_invoke = False
        self._consecutive_auth_failures = 0
        self._consecutive_plain_job_forbidden = 0
        # Of those tentative plain 403s, how many were NOT already counted in
        # `errors` (only `allow_missing` callers skip the count).
        self._plain_job_forbidden_uncounted = 0
        self.auth_interrupted = False
        self.job_fetch_count = 0
        self.job_fetch_failed_count = 0
        self._giveups = 0
        self._backoff_spent = 0.0
        # Final HTTP status for a failed endpoint, keyed rather than global because
        # pooled workers fail independently. Pagination uses this only for the
        # jobs-endpoint 502 fallback; every other failure keeps the ordinary loud-gap
        # path. Cleared when the same endpoint later succeeds.
        self._failure_status_by_endpoint: dict[str, int | None] = {}
        self._failure_message_by_endpoint: dict[str, str] = {}
        # Deterministic offline replay/record — see `_fixture_name` above. Read
        # once here (not re-checked per call) so a run's mode is fixed for its
        # lifetime. Both unset (the default) is byte-identical to the live path
        # that existed before this seam: neither branch below is ever taken.
        self._fixtures_dir = os.environ.get("CI_SPEEDUP_GH_FIXTURES") or None
        # Why `available()` last returned False (gh's first stderr line), or None.
        self.probe_failure: str | None = None
        self._record_dir = os.environ.get("CI_SPEEDUP_GH_RECORD") or None
        # Record-mode collision guard: fixture filename -> the endpoint that
        # first wrote it this session. `_fixture_name` is lossy (see its
        # docstring), so two DISTINCT endpoints can target one file; the second
        # write would silently clobber the first's body, and replay would then
        # serve valid-but-WRONG JSON. We can't widen the filename scheme without
        # renaming the committed corpus, so instead we detect the collision at
        # record time and RAISE (see `_record`). The check and the claim are one
        # critical section under `_lock`: pooled workers record concurrently.
        self._recorded_from: dict[str, str] = {}
        # Replay-mode consumption log (test-only, like the seam above): when
        # `CI_SPEEDUP_GH_FIXTURES_LOG` names a file, every fixture the run
        # actually READS in replay mode is appended to it. Lets an offline e2e
        # assert its committed corpus is fully consumed — so an `allow_missing`
        # fixture (whose absence degrades gracefully rather than failing) is
        # still a regression backstop: a change that stops requesting it is
        # caught by its absence from the log.
        self._replay_access_log = os.environ.get("CI_SPEEDUP_GH_FIXTURES_LOG") or None

    def _bump(self, *, query: bool = False, error: bool = False) -> None:
        with self._lock:
            self.queries += int(query)
            self.errors += int(error)

    def record_job_fetch(self, failed: bool) -> None:
        """Count logical run-job fetches, not pages, retries or memo hits.

        Queued fetches skipped by the breaker still failed to supply their data.
        """
        with self._lock:
            self.job_fetch_count += 1
            self.job_fetch_failed_count += int(failed)

    def _remember_failure_status(
            self, endpoint: str, status: int | None, message: str = "") -> None:
        with self._lock:
            self._failure_status_by_endpoint[endpoint] = status
            if message:
                self._failure_message_by_endpoint[endpoint] = message
            else:
                self._failure_message_by_endpoint.pop(endpoint, None)

    def _clear_failure_status(self, endpoint: str) -> None:
        with self._lock:
            self._failure_status_by_endpoint.pop(endpoint, None)
            self._failure_message_by_endpoint.pop(endpoint, None)

    def failure_status(self, endpoint: str) -> int | None:
        """Final HTTP status from this endpoint's latest failed live request."""
        with self._lock:
            return self._failure_status_by_endpoint.get(endpoint)

    def failure_message(self, endpoint: str) -> str | None:
        """GitHub's structured message from this endpoint's latest failure."""
        with self._lock:
            return self._failure_message_by_endpoint.get(endpoint)

    def recover_failure(self, endpoint: str) -> None:
        """Remove a counted endpoint failure after its complete fallback succeeds."""
        with self._lock:
            if endpoint in self._failure_status_by_endpoint:
                self.errors = max(0, self.errors - 1)
                del self._failure_status_by_endpoint[endpoint]
                self._failure_message_by_endpoint.pop(endpoint, None)

    @property
    def gave_up(self) -> bool:
        """True once the global breaker tripped: the client is DONE talking to gh for
        the rest of this run. `collect()` reads this and aborts with a disclosed
        coverage gap — a loud, fast, honest failure instead of a multi-hour hang."""
        with self._lock:
            return self._gave_up

    def _trip_breaker(self, why: str) -> None:
        with self._lock:
            already = self._gave_up
            self._gave_up = True
        if not already:
            self._warn_giving_up(why)

    @staticmethod
    def _warn_giving_up(why: str) -> None:
        logger.warning(
            "gh: GIVING UP on the whole gh pass — %s. Every remaining call will "
            "fail immediately (no backoff). A sustained block cannot be waited "
            "out inside a useful wall-clock, so the audit aborts with a DISCLOSED "
            "coverage gap rather than hanging for hours and then rendering a "
            "confident report off whatever survived.", why)

    def _note_giveup(self, kind: str) -> None:
        """One endpoint just burned its whole attempt budget against a RETRYABLE
        failure — a rate limit, a 5xx, or a timeout. Enough of those in a row means
        the failure is sustained, not a burst.

        Every retryable kind counts, not just `rate_limit`. A hung API is the worst
        case, not the mildest: each attempt costs the full `timeout` (60s for json,
        90s for text), so an unbounded run against one is hours of nothing. Feeding
        only rate limits in here left exactly that case with no terminal condition."""
        with self._lock:
            self._giveups += 1
            n = self._giveups
        if n >= _GH_MAX_GIVEUPS:
            self._trip_breaker(
                f"{n} endpoint(s) exhausted their retries against a sustained "
                f"{kind.replace('_', ' ')} (limit {_GH_MAX_GIVEUPS})")

    def _note_success(self) -> None:
        """A call succeeded, so whatever failure we hit was transient — reset the
        consecutive-give-up count. The breaker fires on a SUSTAINED failure, not on two
        unlucky calls spread across an otherwise healthy audit."""
        with self._lock:
            self._giveups = 0

    def _spend_backoff(self, seconds: float) -> None:
        """Charge a wait (rate-limit OR transient) against the run-wide backoff
        budget. Both paths charge here: a budget that only sees rate-limit sleeps
        cannot bound a 5xx storm."""
        with self._lock:
            self._backoff_spent += max(0.0, seconds)
            spent = self._backoff_spent
        if spent >= _GH_TOTAL_BACKOFF_BUDGET_S:
            self._trip_breaker(
                f"cumulative gh backoff reached {spent:.0f}s "
                f"(budget {_GH_TOTAL_BACKOFF_BUDGET_S:.0f}s)")

    def _record(self, endpoint: str, ext: str, payload: str) -> None:
        """Write-through a successful live response to `CI_SPEEDUP_GH_RECORD`,
        using the same filename `_fixture_name` computes for replay — this is the
        canonical statement of the record↔replay filename contract (record and
        replay MUST agree on the mapping or a recording never replays). Best-effort:
        a write failure (e.g. read-only fixture dir, or the record path is a file)
        must never fail the collection run that's recording it. Logged at WARNING,
        not DEBUG: the default level is INFO, and a silently-incomplete recorded
        corpus is exactly what a maintainer recording fixtures needs to see.

        Collision guard: because `_fixture_name` is lossy, a DIFFERENT endpoint
        can map to a filename already written this session. Last-writer-wins there
        is NOT survivable: the file would hold endpoint B's body under endpoint A's
        name, and replay would serve A valid-but-WRONG JSON — e.g. a check-runs
        fixture overwritten by `{"default_branch": "main"}`, which reads back as
        "this commit ran no checks" and builds a clean critical path on nothing.
        So a collision RAISES: it refuses to write the second body, and the recording
        run fails loudly rather than producing a corpus that cannot faithfully replay
        what it recorded. (Record mode is maintainer-only and opt-in via
        `CI_SPEEDUP_GH_RECORD`; no end-user run can reach this.) A write ERROR — a
        read-only dir, a bad path — stays best-effort and only warns; that damages
        nothing already on disk.

        `_recorded_from` is read-modify-written from the pooled fetch threads
        (`prefetch_json` / `prefetch_text` run `_FETCH_CONCURRENCY` workers through
        one client), so the CHECK and the CLAIM are one critical section under the
        same `_lock` as the counters. Checking under the lock, writing, and only
        then claiming would let two colliding workers in one wave both see "unclaimed",
        both write, and both succeed — last writer wins, and the guard above never
        fires. The claim is therefore taken BEFORE the write, and is kept even if the
        write then fails: a collision is a property of what this run REQUESTED, not of
        what reached the disk, and a later colliding endpoint must still be refused.
        Re-recording the SAME endpoint (a legitimate re-request — consumption is
        pop-once) is not a collision and overwrites its own fixture.

        The file itself is written to a temp file in the record dir and renamed into
        place (`os.replace`, atomic on POSIX), so a fixture on disk is either COMPLETE
        or ABSENT. A truncate-in-place write interrupted mid-body (Ctrl-C, a timeout, a
        crash) would leave a prefix that replays as valid-but-SHORT JSON — a
        `{"jobs": [` stub reads back as "no jobs" — where an absent file replays as
        honestly missing. The temp file is removed on every exit path the interpreter
        runs (success, an `OSError`, Ctrl-C); only a hard kill (SIGKILL, power loss)
        between the write and the rename can leave it, and a leftover is harmless:
        it is dot-prefixed, replay looks fixtures up by exact name and never reads
        it, and the corpus-inventory test fails loudly if one is ever committed."""
        fname = _fixture_name(endpoint, ext)
        with self._lock:
            prior = self._recorded_from.get(fname)
            if prior is not None and prior != endpoint:
                raise RuntimeError(
                    f"gh record: fixture name collision on {fname!r} — endpoint "
                    f"{endpoint!r} maps to the same file already recorded from "
                    f"{prior!r} (the lossy _fixture_name mapping). Refusing to "
                    f"overwrite: the corpus could not replay both, and the survivor "
                    f"would be served under the loser's name (valid-but-WRONG JSON). "
                    f"Widen _fixture_name or record these endpoints separately.")
            self._recorded_from[fname] = endpoint      # claimed: a collider now raises
        record_dir = Path(self._record_dir)
        final = record_dir / fname
        tmp = record_dir / f".{fname}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            record_dir.mkdir(parents=True, exist_ok=True)
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, final)                      # whole, or not there at all
        except OSError as e:
            logger.warning("gh record: failed to write fixture for %s: %s", endpoint, e)
        finally:
            try:
                tmp.unlink()                            # a no-op after a successful rename
            except OSError:
                pass

    def _note_replay_access(self, fname: str) -> None:
        """Append a successfully-read fixture filename to the replay-access log
        (`CI_SPEEDUP_GH_FIXTURES_LOG`), if set. Best-effort — never raises. Held under
        `self._lock` because replay reads now also run from the shared fetch pool."""
        if not self._replay_access_log:
            return
        try:
            with self._lock, open(self._replay_access_log, "a", encoding="utf-8") as fh:
                fh.write(fname + "\n")
        except OSError:
            pass

    # -- prefetch ------------------------------------------------------------
    #
    # The parallelism seam. A caller that is ABOUT to issue a known set of endpoints
    # serially hands them here first; they are fetched through the one shared pool and
    # parked, so each original `json()`/`text()` call site is then a buffer hit. The
    # consuming code is untouched — same order, same results, same call count — which
    # is what keeps the sampled data provably identical.
    #
    # CONTRACT (both directions matter):
    #   - Prefetch ONLY endpoints the caller is certain to request. A parked response
    #     nobody consumes is a gh call the serial path never made (counted in
    #     `prefetch_unconsumed` and logged at the end of the run).
    #   - Consumption is POP-ONCE. Requesting the same endpoint twice issues two calls,
    #     as it does today; a caller that legitimately re-requests loses nothing.
    #   - The json buffer's key is `(endpoint, allow_missing)`. A consumer passing a
    #     DIFFERENT `allow_missing` than the plan used misses the buffer and fetches
    #     live under its own accounting rule — the flag is never silently reused.

    def _take_prefetched(self, buf: dict[Any, deque], key: Any) -> Any:
        """Pop the OLDEST response parked under `key` (FIFO), or `_NO_PREFETCH`."""
        with self._lock:
            q = buf.get(key)
            if not q:
                return _NO_PREFETCH
            value = q.popleft()
            if not q:
                del buf[key]
            return value

    def _park(self, buf: dict[Any, deque], key: Any, value: Any) -> None:
        buf.setdefault(key, deque()).append(value)

    def prefetch_json(self, endpoints: Any, *, allow_missing: bool = False) -> None:
        """Issue `endpoints` (deduped within the wave, order-insensitive) through the
        shared fetch pool and park each response for the matching `json()` call.

        `allow_missing` is part of the buffer KEY, so a call site that passes a different
        value than the plan did does not get this response — it misses, fetches live under
        its own accounting rule, and the mismatch is logged (see `json`). A wave never
        skips an endpoint that is already parked: responses queue per key, FIFO."""
        todo = [e for e in dict.fromkeys(endpoints) if e]
        if not todo:
            return
        logger.debug("prefetch: %d json endpoint(s) at width %d",
                     len(todo), _FETCH_CONCURRENCY)
        results = list(_fetch_pool().map(
            lambda e: self._json_live(e, allow_missing), todo))
        with self._lock:
            for endpoint, result in zip(todo, results):
                self._park(self._prefetched_json, (endpoint, bool(allow_missing)), result)

    def prefetch_text(self, endpoints: Any) -> None:
        """`prefetch_json` for the raw-text (job-log) endpoints — but fetched through a
        BOUNDED WINDOW, not as one flat wave. Every text fetch is a job log, always issued
        with allow_missing=True (see `_pump_text` / `_fetch_job_log`), so the accounting
        rule is CONSTANT across every text call and the buffer key is the endpoint alone —
        unlike the json buffer, which keys on `(endpoint, allow_missing)`.

        WHY THIS ONE IS NOT A FLAT WAVE. A job log is the heaviest response in the whole
        pass (multi-MB; a big test job's log runs to tens of MB). `pool.map` over the whole
        plan materialises EVERY planned log before the first consumer runs, and the buffer
        then holds all of them live until each is popped — peak memory O(plan), which on a
        large repo (every cache-family finding × `cap` runs, plus the pole drills) is
        hundreds of MB to GB. The serial path it replaced held exactly one log at a time:
        fetch, parse, discard.

        So the plan is QUEUED here and drained in chunks: at most `_TEXT_WINDOW` logs are
        ever parked, and the window is topped back up (in `text()`) as the call site
        consumes them. Peak memory is O(window) — independent of plan length — while the
        pool still runs full-width inside each chunk, so the wall-clock win is unchanged.

        The JSON waves stay flat on purpose: their responses (run lists, job listings) are
        RETAINED by the consumer for the rest of the pass anyway (`jobs_per_run_by_wf` holds
        the entire sample), so buffering them adds no new peak — unlike logs, which are
        parse-and-discard."""
        todo = [e for e in dict.fromkeys(endpoints) if e]
        if not todo:
            return
        logger.debug("prefetch: %d log endpoint(s) queued, window %d at width %d",
                     len(todo), _TEXT_WINDOW, _FETCH_CONCURRENCY)
        with self._lock:
            self._text_plan.extend(todo)
        self._pump_text()

    def _pump_text(self) -> None:
        """Top the raw-log window back up to `_TEXT_WINDOW` from the queued plan.

        Refills only when the parked count has fallen to `_TEXT_LOW_WATER` or below, so the
        refill is a WAVE (≥ `_FETCH_CONCURRENCY` endpoints — the pool runs full-width),
        never a one-at-a-time trickle that would quietly re-serialise the log fetches."""
        with self._lock:
            parked = sum(len(q) for q in self._prefetched_text.values())
            if parked > _TEXT_LOW_WATER or not self._text_plan:
                return
            take = min(_TEXT_WINDOW - parked, len(self._text_plan))
            batch = [self._text_plan.popleft() for _ in range(take)]
        # Every prefetched log is a job log, which the only `text()` call site
        # (`_fetch_job_log`) fetches with allow_missing=True — an absent log (retention
        # window, or a job that never ran) is a disclosed drill-down gap, not a collection
        # error. Fetch under the SAME rule here so the buffered value's accounting matches
        # the live call it stands in for (a rate-limit / 5xx block still counts — `_invoke`).
        results = list(_fetch_pool().map(
            lambda e: self._text_live(e, allow_missing=True), batch))
        with self._lock:
            for endpoint, result in zip(batch, results):
                self._park(self._prefetched_text, endpoint, result)

    def _unqueue_text(self, endpoint: str) -> None:
        """Drop `endpoint` from the not-yet-fetched log plan — the call site is asking for
        it NOW and will fetch it live, so the window must not fetch it a second time later.
        (Only reachable when a call site consumes its plan far out of order; the three
        planned sites consume in plan order.)"""
        with self._lock:
            try:
                self._text_plan.remove(endpoint)
            except ValueError:
                pass

    def _warn_flag_mismatch(self, endpoint: str, allow_missing: bool) -> None:
        """A buffer MISS on `(endpoint, allow_missing)` while the SAME endpoint sits
        parked under the other flag is not a coincidence — it is a prefetch plan that
        disagrees with its call site about whether a failure here counts. The response is
        NOT served (that would apply the plan's accounting rule to the call site's call);
        say so, because the parked value is now a paid-for call nobody will consume."""
        with self._lock:
            stranded = (endpoint, not bool(allow_missing)) in self._prefetched_json
        if stranded:
            logger.warning(
                "prefetch: %s was prefetched with allow_missing=%s but requested with "
                "allow_missing=%s — the plan disagrees with its call site about whether a "
                "failure here counts; fetching live under the call site's rule",
                endpoint, not bool(allow_missing), bool(allow_missing))

    def drain_prefetch(self) -> int:
        """Discard every prefetch a call site never consumed and return how many there
        were. Non-zero means a prefetch plan drifted from its call site — the caller logs
        it loudly AND records it in the findings document's `data_sources`, so a committed
        report carries the evidence.

        THREE kinds of leftover, all drift, all counted:
          * a parked JSON response nobody popped — a gh call the serial path never made;
          * a parked LOG nobody popped — likewise;
          * a QUEUED log endpoint the window never reached (`_text_plan`). This one cost no
            gh call (the bounded window never issued it), but it is the same bug: a plan
            that asked for a log its call site does not read. Counting it keeps the guard's
            sensitivity to a drifted TAIL, which a flat wave would have caught by paying
            for it."""
        with self._lock:
            n = (sum(len(q) for q in self._prefetched_json.values())
                 + sum(len(q) for q in self._prefetched_text.values())
                 + len(self._text_plan))
            self._prefetched_json.clear()
            self._prefetched_text.clear()
            self._text_plan.clear()
        self.prefetch_unconsumed += n
        return n

    def _replay_json(self, endpoint: str, allow_missing: bool) -> Any:
        """Replay-mode `json()`: read the canned response from
        `CI_SPEEDUP_GH_FIXTURES` instead of spawning `gh`. An absent fixture
        file mirrors the live path's failure/missing return (`None`) — it
        never raises — and bumps `errors` under the same `allow_missing` rule
        the live path uses."""
        path = Path(self._fixtures_dir) / _fixture_name(endpoint, "json")
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            if not allow_missing:
                self._bump(error=True)
            return None
        self._note_replay_access(path.name)
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            if not allow_missing:
                self._bump(error=True)
            return None

    def _replay_text(self, endpoint: str, allow_missing: bool) -> str | None:
        """Replay-mode `text()`: same contract as `_replay_json` but for the
        raw-text fixtures (`.txt`), including the same `allow_missing` rule."""
        path = Path(self._fixtures_dir) / _fixture_name(endpoint, "txt")
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            if not allow_missing:
                self._bump(error=True)
            return None
        self._note_replay_access(path.name)
        return raw

    def _rate_limit_wait(self, headers: dict[str, str], attempt: int) -> float:
        """How long to wait before retrying a rate-limited call, in the order
        GitHub documents: `retry-after` (seconds) if present, else
        `x-ratelimit-reset` (epoch seconds), else the documented floor ("wait at
        least one minute") doubled per attempt. `headers` come from the FAILED
        response itself (`gh api -i`), so this costs no extra request.

        A header-derived wait is FLOORED at `_GH_RATE_LIMIT_FLOOR_S`: the reset
        header describes the PRIMARY hourly bucket, but a SECONDARY block (the one
        a concurrent audit actually trips) needs ≥60s regardless. Honouring a
        3-seconds-from-rollover `x-ratelimit-reset` literally would retry straight
        back into the same block and spend the whole attempt budget in ~3 seconds.
        `retry-after` IS the server's answer for this block and is taken as given.

        Jittered so N blocked workers don't wake in lockstep, and capped at
        `_GH_MAX_BACKOFF_S` — a wait longer than that is better spent failing
        loudly than hanging."""
        wait: float | None = None
        floored = True
        try:
            if headers.get("retry-after"):
                wait = float(headers["retry-after"])
                floored = False             # the server's own answer for THIS block
            elif headers.get("x-ratelimit-reset"):
                wait = float(headers["x-ratelimit-reset"]) - time.time()
        except (TypeError, ValueError):
            wait = None
        if wait is None or wait <= 0:
            wait = _GH_RATE_LIMIT_FLOOR_S * (2 ** (attempt - 1))
        elif floored:
            wait = max(wait, _GH_RATE_LIMIT_FLOOR_S)
        wait += random.uniform(0, _GH_JITTER_S)
        return min(max(wait, 1.0), _GH_MAX_BACKOFF_S)

    def _record_block(self, wait: float) -> None:
        """Publish a rate-limit block to EVERY worker: the pool shares one client,
        so one thread's discovery must pause the others. Without this, 8 threads
        each independently discover the same block, each burns its own attempt
        budget hammering the endpoint GitHub just told us to stop hitting, and the
        audit ends with 8 coverage gaps instead of one honest pause."""
        with self._lock:
            self._blocked_until = max(self._blocked_until, time.time() + wait)

    def _sleep_until_unblocked(self, *, retry_at_cap: bool = False) -> None:
        """Sleep off any block another worker (or a previous attempt) recorded.
        The single place a backoff is actually served, so a thread never
        double-sleeps its own block. A retry already clamped to the cap serves
        that full wait even if publishing the deadline and logging took time;
        other workers join the shared block at its remaining duration.

        RE-CHECKS after waking: another worker can EXTEND `_blocked_until` while this
        thread is asleep, and a single-shot sleep would wake straight back into the
        live block and burn an attempt on a call GitHub is still refusing. Each
        DISTINCT deadline is served at most once — the loop re-reads the deadline and
        sleeps again only if someone pushed it FURTHER OUT. (Not "sleep until the clock
        passes it": `time.sleep` can return early — a signal, or a test stub — and a
        clock-based loop would then spin.) Every served wait is charged to the run-wide
        backoff budget, so a sustained block trips the breaker instead of hanging."""
        served_until = 0.0
        while True:
            with self._lock:
                if self._gave_up:
                    return
                until = self._blocked_until
            if until <= served_until:   # already served this block; a further wait is
                return                  # the caller's next attempt to earn, not ours
            delay = until - time.time()
            if delay <= 0:
                return
            served_until = until
            served = _GH_MAX_BACKOFF_S if retry_at_cap else min(delay, _GH_MAX_BACKOFF_S)
            retry_at_cap = False  # any later extension uses its own remaining delay
            time.sleep(served)
            self._spend_backoff(served)

    def _invoke(self, endpoint: str, *, timeout: int,
                allow_missing: bool) -> str | None:
        """THE choke point: run `gh api -i <endpoint>` and return the response
        BODY, or None on failure. Every live gh byte this skill reads passes
        through here, so the retry / classification / loudness policy is stated
        exactly once.

        `-i` (headers + body) rather than a bare `gh api`: the failed response's
        OWN `retry-after` / `x-ratelimit-reset` is then already in hand, so the
        backoff honours the server instead of guessing — with no second request
        fired at the endpoint that just rate-limited us (which is precisely what
        GitHub's secondary-limit guidance says not to do). `_split_headers_body`
        hands back the body untouched if the header block is missing, so the body
        path cannot be corrupted by the split.

        Failure handling (see `_classify_gh_failure`):
          - rate limit (429, or any rate-limit / abuse-detection message): retried
            up to `_GH_MAX_ATTEMPTS` at the server's own `retry-after` /
            `x-ratelimit-reset` (floored at GitHub's documented one minute),
            jittered, and published to every other worker (`_record_block`).
            Logged at WARNING, NEVER debug — a silent rate-limit block is how a run
            quietly shrinks its sample and still renders a confident, WRONG report.
          - 5xx, and a TIMEOUT (the data exists; we just didn't get it — the same
            meaning as a 5xx): retried with 1s/2s/4s + jitter.
          - auth rejection (401, or an auth-shaped 403): never retried per endpoint.
            After a successful call, three consecutive auth rejections trip the
            global breaker: the token stopped working, so trying more queued
            endpoints cannot recover it. Three consecutive plain 403s from late
            run-job fetches take the same path; permission-shaped 403s elsewhere
            remain optional and never trip it.
          - Exhausting the retries on any of those is a REAL COVERAGE GAP: it
            counts toward `errors` (tripping the report's partial-coverage banner)
            EVEN on an `allow_missing` endpoint. `allow_missing` means "a 404
            here is expected", not "swallow whatever goes wrong here".
          - 404 / non-rate-limit 403 / unclassifiable: unchanged legacy
            behaviour — honour `allow_missing`, no retry.
          - gh not installed (`FileNotFoundError`): terminal, never retried.

        The attempt budget is PER CALL; the GLOBAL breaker (`gave_up`) is what bounds
        the RUN. EVERY retryable exhaustion feeds it — rate limit, 5xx, and timeout
        alike — and every backoff second (both paths) is charged to its budget. Once
        it trips, this returns None IMMEDIATELY — no sleep, no subprocess — and counts
        the gap, so the hundreds of calls still queued behind a sustained failure cost
        seconds, not hours. The timeout case is the one that most needs this: each
        attempt against a hung API costs the full `timeout`, so without the breaker a
        several-hundred-call audit is a multi-hour hang."""
        if self.gave_up:
            self._bump(error=True)
            logger.debug("gh api %s: skipped — the client gave up (rate-limit "
                         "breaker tripped); counted as a coverage gap", endpoint)
            return None
        retry_at_cap = False
        for attempt in range(1, _GH_MAX_ATTEMPTS + 1):
            self._sleep_until_unblocked(retry_at_cap=retry_at_cap)
            retry_at_cap = False
            if self.gave_up:            # the breaker can trip while we were asleep
                self._bump(error=True)
                return None
            # Pace EVERY live attempt against the token-wide REST governor — the first try
            # AND each retry. GitHub's binding secondary limit is an AGGREGATE rate, so a
            # retry storm (N workers all backing off, then all firing at once) is precisely
            # when the run must not outrun the budget. `_invoke` is the live path only —
            # replay short-circuits in `_json_live`/`_text_live` and never reaches here — so
            # the governor is acquired once per real subprocess and never in offline tests.
            self._governor.acquire(_route_key(endpoint))
            if self.gave_up:
                self._bump(error=True)
                return None
            headers: dict[str, str] = {}
            status: int | None = None
            failure_message = ""
            try:
                r = subprocess.run(
                    _gh_argv(endpoint),
                    capture_output=True, text=True, timeout=timeout,
                )
                if r.returncode != 0 and _flag_was_rejected(r.stderr or ""):
                    # This gh predates the flag — which means it predates the
                    # REFUSAL too, so the plain call works. Remember it for the
                    # rest of the process and re-issue once.
                    global _ESCAPE_FLAG_SUPPORTED
                    with _ESCAPE_FLAG_LOCK:
                        # Every in-flight worker meets the rejection at once;
                        # the memo flips once and so does the log line.
                        if _ESCAPE_FLAG_SUPPORTED:
                            _ESCAPE_FLAG_SUPPORTED = False
                            logger.debug(
                                "gh does not support %s — falling back to a "
                                "plain `gh api` for the rest of this run",
                                _ESCAPE_FLAG)
                    # The re-issue is a SECOND real HTTP call: it takes its own
                    # token from the token-wide governor and is counted. Under the
                    # prefetch pool every in-flight worker pays its rejection at
                    # once, so an unmetered re-issue would be a pool-width burst
                    # the pacing never saw and the call budget never recorded.
                    self._governor.acquire(_route_key(endpoint))
                    self._bump(query=True)
                    r = subprocess.run(
                        _gh_argv(endpoint),
                        capture_output=True, text=True, timeout=timeout,
                    )
            except FileNotFoundError as e:      # gh isn't installed — retrying can't help
                with self._lock:
                    self._consecutive_auth_failures = 0
                if not allow_missing:
                    self._bump(error=True)
                    print(f"gh error: {e}", file=sys.stderr)
                return None
            except subprocess.TimeoutExpired as e:
                kind, stderr, r = "server_error", f"timed out after {timeout}s: {e}", None
            except (OSError, UnicodeDecodeError) as e:
                with self._lock:
                    self._consecutive_auth_failures = 0
                # WAVE-SAFETY (the parallel pass runs `_invoke` on the shared pool's
                # threads): SPAWNING the subprocess is itself an OS operation that can fail
                # for reasons other than "gh isn't installed" (`FileNotFoundError`, caught
                # above) — EMFILE / ENOMEM / EAGAIN when the 8th concurrent `gh` is forked
                # under process-table pressure — and `text=True` DECODES the child's stdout,
                # so a multi-MB job log with one invalid UTF-8 byte raises `UnicodeDecodeError`
                # here. Uncaught, either escapes the pool's `map()` and discards the WHOLE
                # wave (hundreds of good responses) instead of one call. It is a fetch failure
                # like any other — NOT an expected-absent 404, whatever `allow_missing` says —
                # so it is always counted, returned as None, and the run continues with a
                # disclosed gap. Not retried: a resource/decoding failure won't clear on an
                # immediate re-run of the same call.
                self._bump(error=True)
                print(f"gh error: {e}", file=sys.stderr)
                return None
            else:
                status, headers, body = _split_headers_body(r.stdout or "")
                body = _strip_terminal_escapes(body)
                if r.returncode == 0:
                    # A success means the failure (if any) was transient — don't let two
                    # unlucky calls spread across a healthy audit trip the breaker.
                    self._clear_failure_status(endpoint)
                    self._note_success()
                    with self._lock:
                        self._had_successful_invoke = True
                        self._consecutive_auth_failures = 0
                        self._consecutive_plain_job_forbidden = 0
                        self._plain_job_forbidden_uncounted = 0
                    return body
                stderr = (r.stderr or "").strip()
                try:
                    error_doc = json.loads(body)
                    if isinstance(error_doc, dict) and isinstance(
                            error_doc.get("message"), str):
                        failure_message = error_doc["message"]
                except json.JSONDecodeError:
                    pass
                # GitHub puts auth diagnostics in the JSON response body on some
                # 403s, while gh's stderr can be only "HTTP 403". Classification
                # needs both pieces of the same failed response; logging below still
                # uses stderr so a response body is not sprayed into logs.
                kind = _classify_gh_failure("\n".join((stderr, body)), status, headers)
            # Some expired credentials yield only ``403 Forbidden`` after the
            # earlier run-list calls succeeded.  Do not globally reinterpret a
            # 403: optional branch-protection and permission probes legitimately
            # use it.  Three consecutive *plain* responses from distinct late
            # run-job fetches are the narrow evidence that the credential died.
            plain_late_job_forbidden = (
                kind == "forbidden"
                and status == 403
                and "/actions/runs/" in endpoint
                and endpoint.split("?", 1)[0].endswith("/jobs")
                and (failure_message or "").strip().lower() in ("", "forbidden")
                and not any(cue in (stderr or "").lower() for cue in (
                    "resource not accessible", "admin rights", "permission",
                ))
            )
            if plain_late_job_forbidden:
                with self._lock:
                    if self._had_successful_invoke:
                        self._consecutive_plain_job_forbidden += 1
                    else:
                        self._consecutive_plain_job_forbidden = 0
                        self._plain_job_forbidden_uncounted = 0
                    plain_forbidden = self._consecutive_plain_job_forbidden
                    if plain_forbidden >= 3:
                        # The first two were tentatively treated as ordinary
                        # 403s. Once the third proves an auth interruption,
                        # count the ones an `allow_missing` caller left out of
                        # `errors` (the paginated main-sample fetch already
                        # counted its own), and preload the existing auth
                        # breaker with the same evidence.
                        self.errors += self._plain_job_forbidden_uncounted
                        self._plain_job_forbidden_uncounted = 0
                        self._consecutive_auth_failures = max(
                            self._consecutive_auth_failures,
                            plain_forbidden - 1,
                        )
                        kind = "auth"
                    elif self._had_successful_invoke and allow_missing:
                        self._plain_job_forbidden_uncounted += 1
            else:
                with self._lock:
                    self._consecutive_plain_job_forbidden = 0
                    self._plain_job_forbidden_uncounted = 0
            if kind != "auth":
                with self._lock:
                    self._consecutive_auth_failures = 0
            if kind in ("rate_limit", "server_error"):
                if attempt < _GH_MAX_ATTEMPTS:
                    if kind == "rate_limit":
                        wait = self._rate_limit_wait(headers, attempt)
                        self._record_block(wait)    # pauses every worker, not just this one
                        retry_at_cap = wait == _GH_MAX_BACKOFF_S
                    else:
                        wait = (_GH_TRANSIENT_BASE_S * (2 ** (attempt - 1))
                                + random.uniform(0, 0.5))
                        time.sleep(wait)
                        # Charged to the SAME run-wide budget as a rate-limit wait: a
                        # budget blind to transient sleeps cannot bound a 5xx storm.
                        self._spend_backoff(wait)
                    logger.warning(
                        "gh api %s: %s (attempt %d/%d) — backing off %.0fs then "
                        "retrying: %s",
                        endpoint, kind.replace("_", " "), attempt,
                        _GH_MAX_ATTEMPTS, wait, stderr[:200])
                    continue
                self._bump(error=True)
                self._remember_failure_status(endpoint, status, failure_message)
                logger.warning(
                    "gh api %s: %s — GAVE UP after %d attempts. This is a REAL "
                    "COVERAGE GAP (the data exists; we were blocked from it), not "
                    "an empty result — the report will disclose partial coverage: %s",
                    endpoint, kind.replace("_", " "), _GH_MAX_ATTEMPTS, stderr[:200])
                # Feed the GLOBAL breaker. EVERY retryable kind — a 5xx storm and a
                # hung API are exactly as unbounded as a rate limit, and the timeout
                # case is the most expensive of the three (a full `timeout` per
                # attempt), so gating this on `rate_limit` left the worst case with no
                # terminal condition at all.
                smaller_jobs_fallback = (
                    kind == "server_error"
                    and status == 502
                    and "/actions/runs/" in endpoint
                    and endpoint.split("?", 1)[0].endswith("/jobs")
                    and "per_page=100" in endpoint
                )
                if not smaller_jobs_fallback:
                    self._note_giveup(kind)
                return None
            if kind == "auth":
                # `allow_missing` means a resource may legitimately be absent; it
                # never means a broken credential is optional. Count every planned
                # fetch, including calls short-circuited after the breaker opens, so
                # the report states the full sample gap without continuing to hit gh.
                self._bump(error=True)
                self._remember_failure_status(endpoint, status, failure_message)
                first_stop = False
                with self._lock:
                    if self._had_successful_invoke:
                        self._consecutive_auth_failures += 1
                    auth_failures = self._consecutive_auth_failures
                    if auth_failures >= 3:
                        # Decide the stop under the lock, so no queued worker slips
                        # another call in, and say why exactly once.
                        first_stop = not self._gave_up
                        self.auth_interrupted = True
                        self._gave_up = True
                if first_stop:
                    self._warn_giving_up(
                        f"{auth_failures} consecutive authentication failures after "
                        "successful GitHub API calls; the token stopped working "
                        "partway through")
                logger.warning(
                    "gh api %s: authentication failed — counted as a coverage gap: %s",
                    endpoint, stderr[:200])
                return None
            if not allow_missing:
                self._bump(error=True)
            self._remember_failure_status(endpoint, status, failure_message)
            logger.debug("gh api %s failed (rc=%s, %s): %s",
                         endpoint, r.returncode, kind, stderr[:200])
            return None
        return None                                             # pragma: no cover

    def graphql(self, query: str) -> Any:
        """One read-only GraphQL request. No retries: lifecycle has a hard call cap."""
        import hashlib
        key = "graphql/lifecycle/" + hashlib.sha256(query.encode()).hexdigest()
        self._bump(query=True)
        if self._fixtures_dir:
            return self._replay_json(key, True)
        if self.gave_up:
            return None
        self._sleep_until_unblocked()
        self._governor.acquire("graphql")
        try:
            result = subprocess.run(_gh_argv("graphql") + ["-f", "query=" + query],
                                    capture_output=True, text=True, timeout=60)
            if result.returncode:
                return None
            _, _, body = _split_headers_body(result.stdout or "")
            data = json.loads(_strip_terminal_escapes(body))
            if not isinstance(data, dict) or data.get("errors"):
                return None
            if self._record_dir:
                self._record(key, "json", json.dumps(data))
            return data
        except (OSError, UnicodeDecodeError, subprocess.TimeoutExpired, json.JSONDecodeError):
            return None

    def json(self, endpoint: str, allow_missing: bool = False) -> Any:
        """Run `gh api <endpoint>` and parse JSON. Returns None on failure.

        `allow_missing=True` is for endpoints whose absence is EXPECTED, not a
        collection error — e.g. branch-protection / rulesets return 404 when you
        lack admin on the audited repo (the normal case auditing a repo you
        don't own). A failure there is "data unavailable", so it does NOT count
        toward `errors` (which trips the report's partial-coverage banner). It
        does NOT cover a rate-limit / 5xx block — see `_invoke`.

        When `CI_SPEEDUP_GH_FIXTURES` is set, this never spawns a subprocess —
        see `_replay_json`.

        A response already parked by `prefetch_json` under the SAME `allow_missing` is
        returned straight from the buffer (it was fetched — and counted — there); anything
        else, including a parked response fetched under the OTHER flag, is fetched here
        under this call site's own accounting rule, exactly as before."""
        parked = self._take_prefetched(self._prefetched_json,
                                       (endpoint, bool(allow_missing)))
        if parked is not _NO_PREFETCH:
            return parked
        self._warn_flag_mismatch(endpoint, allow_missing)
        return self._json_live(endpoint, allow_missing)

    def _json_live(self, endpoint: str, allow_missing: bool = False) -> Any:
        """`json()` minus the prefetch-buffer lookup — the actual fetch. Called both
        by `json()` (buffer miss) and by `prefetch_json` (from the pool's threads), so
        it must stay thread-safe: it touches only `_bump`, `_record`, and locals."""
        self._bump(query=True)
        if self._fixtures_dir:
            return self._replay_json(endpoint, allow_missing)
        out = self._invoke(endpoint, timeout=60, allow_missing=allow_missing)
        if out is None:
            return None
        try:
            parsed = json.loads(out)
        except json.JSONDecodeError:
            # A non-JSON body on an ALLOW_MISSING endpoint is the same "data
            # unavailable" case as a 404 (gh can emit a non-JSON diagnostic on
            # the error paths this flag exists for) — it must NOT trip the
            # partial-coverage banner. Only count it as a collection error when
            # the endpoint was expected to return JSON.
            if not allow_missing:
                self._bump(error=True)
                logger.debug("gh api %s: non-JSON response (%d bytes)",
                             endpoint, len(out or ""))
            return None
        if self._record_dir:
            self._record(endpoint, "json", out)
        return parsed

    def text(self, endpoint: str, allow_missing: bool = False) -> str | None:
        """Run `gh api <endpoint>` and return raw stdout (for non-JSON
        endpoints like `…/jobs/{id}/logs`). Returns None on failure.

        `allow_missing` carries the same meaning as in `json()`: an EXPECTED
        absence (GitHub 404s the logs of a job that never ran) is "data
        unavailable", not a collection error, and must not trip the report's
        partial-coverage banner. A rate-limit / 5xx block still counts — see
        `_invoke`.

        When `CI_SPEEDUP_GH_FIXTURES` is set, this never spawns a subprocess —
        see `_replay_text`. A response parked by `prefetch_text` is returned from the
        buffer; anything else is fetched here.

        Consuming a parked log is also what ADVANCES the bounded prefetch window
        (`_pump_text`) — the next chunk of the plan is fetched as this one is drained, so
        the pool stays busy while peak memory stays O(`_TEXT_WINDOW`)."""
        parked = self._take_prefetched(self._prefetched_text, endpoint)
        if parked is not _NO_PREFETCH:
            self._pump_text()
            return parked
        # A miss on an endpoint still sitting in the plan means the call site is consuming
        # far out of plan order. Serve it live — and take it OFF the plan, or the window
        # would fetch it again later and bill a call nobody consumes.
        self._unqueue_text(endpoint)
        return self._text_live(endpoint, allow_missing)

    def _text_live(self, endpoint: str, allow_missing: bool = False) -> str | None:
        """`text()` minus the prefetch-buffer lookup — the actual fetch, routed through
        the single `_invoke` choke point (retry/backoff/breaker/governor apply). Called
        both by `text()` (buffer miss) and by `prefetch_text` (from the pool's threads),
        so it must stay thread-safe: it touches only `_bump`, `_invoke`, `_record`, and
        locals. See `_json_live`."""
        self._bump(query=True)
        if self._fixtures_dir:
            return self._replay_text(endpoint, allow_missing)
        out = self._invoke(endpoint, timeout=90, allow_missing=allow_missing)
        if out is None:
            return None
        if self._record_dir:
            self._record(endpoint, "txt", out)
        return out

    def available(self) -> bool:
        """Best-effort check that gh is installed and authenticated.

        Replay mode (`CI_SPEEDUP_GH_FIXTURES` set) always returns True — the
        offline chain never needs a real `gh auth status`.

        NOTE: `gh auth status` makes a live API call to verify the token, so it also
        returns non-zero when the token is fine but the API is REFUSING us (a
        secondary-rate-limit block returns 403 on the verify call). A False here is
        therefore "gh cannot talk to the API right now" — NOT necessarily "gh is
        unauthenticated". `diagnose_unavailability` tells the two apart."""
        if self._fixtures_dir:
            return True
        try:
            r = subprocess.run(
                ["gh", "auth", "status"], capture_output=True, text=True, timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            self.probe_failure = f"`gh auth status` could not run: {e}"
            return False
        if r.returncode == 0:
            return True
        # Keep the probe's own words: a sandboxed / offline shell and a logged-out gh
        # both land here, and only gh's message tells them apart.
        first = _gh_probe_error_line(f"{r.stderr or ''}\n{r.stdout or ''}")
        self.probe_failure = (f"`gh auth status` exited {r.returncode}"
                              + (f": {first}" if first else ""))
        return False

    def diagnose_unavailability(self) -> str:
        """Called only when `available()` is False, to say WHY — the two causes are
        OPPOSITE and must not be conflated:

          * ``"absent"`` — the gh binary is missing OR no token is readable (logged out,
            or a sandboxed shell with no keychain access). The gh pass cannot run; a
            static-scan-only report is the honest fallback (`gh_unavailable`) — but its
            empty spine says nothing about the repo, since nothing was measured.
          * ``"api_blocked"`` — gh IS installed and a token IS configured, but the
            `available()` probe still failed: the credential check did NOT come back
            clean. That covers a rate-limit / secondary-limit block, a transport / 5xx
            error, AND an invalid credential (an expired, revoked, or too-narrowly-scoped
            token) — the offline probes CANNOT tell these apart, because `gh auth token`
            only proves a token STRING is stored, never that the API would accept it. All
            of them are a COLLECTION FAILURE, not a missing tool: a static-only report
            here would masquerade as a complete audit of a quiet repo while the truth is
            the token was refused — so the caller stamps the LOUD `collection_failed` kind
            instead of `gh_unavailable`, and its remediation names BOTH "wait out a rate
            limit" and "re-authenticate", since we can't say which applies.

        Both probes are OFFLINE (`gh --version`, `gh auth token` — neither hits the API),
        so the diagnosis itself can never be the thing that is rate-limited."""
        # Defensive parity with `available()`: unreachable via `collect()` today (replay
        # mode makes `available()` return True, so this method is never called then), but
        # kept so a direct caller in replay mode can't misread fixtures as `api_blocked`.
        if self._fixtures_dir:
            return "absent"
        try:
            binary = subprocess.run(
                ["gh", "--version"], capture_output=True, text=True, timeout=10,
            ).returncode == 0
            token = subprocess.run(
                ["gh", "auth", "token"], capture_output=True, text=True, timeout=10,
            ).returncode == 0
        except FileNotFoundError:
            # The gh binary is genuinely not on PATH — the honest `absent` fallback.
            return "absent"
        except (OSError, subprocess.TimeoutExpired):
            # gh IS present (`available()` already spawned it to get its False), but a
            # probe hung or errored. That is NOT absence — and this PR's whole thesis is
            # that an AMBIGUOUS gh failure must default to the LOUD side rather than ship
            # a silent static-only report. Route it to `api_blocked`, not `absent`.
            return "api_blocked"
        return "api_blocked" if (binary and token) else "absent"


_GH_HOST_LINE = re.compile(r"^[A-Za-z0-9.-]+(:\d+)?$")


def _gh_probe_error_line(text: str) -> str:
    """The line of `gh auth status` output that carries its error. gh prints each host
    on a bare line (`github.com`) ABOVE an indented, status-glyph-marked error, so the
    first non-blank line is usually just the host name: skip host lines and drop the
    leading `X` / `✗` / `!` glyph. Prefer a marked failure over a successful
    account listed earlier when gh checks multiple hosts or accounts."""
    lines = [ln.strip() for ln in text.splitlines()]
    # A failure glyph first, then a warning: gh prints `!` notes (e.g. missing token
    # scopes) under accounts that logged in fine, which may be listed before the failure.
    for marks in ("X✗×", "!"):
        for s in lines:
            if re.match(rf"^[{marks}]\s+", s):
                return re.sub(rf"^[{marks}]\s+", "", s)
    for s in lines:
        if not s or _GH_HOST_LINE.match(s) or s.startswith(("✓", "-")):
            continue
        return s
    return ""
