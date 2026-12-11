"""Verify GitHub REST rate limits, route grouping, and fetch pool sizing."""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(_SCRIPTS))
import collect_runs as cr  # noqa: E402
import speedup_gh_transport as gh_transport  # noqa: E402


# =============================================================================
# Route keying + the token-bucket governor
# =============================================================================

def test_route_key_collapses_ids_and_drops_the_query_string():
    # Two different runs' job listings are the SAME REST route. Query params never make a
    # new route, and neither does the owner/repo — GitHub templates those as parameters.
    a = gh_transport._route_key("repos/o/r/actions/runs/123/jobs?per_page=100&filter=all")
    b = gh_transport._route_key("repos/o/r/actions/runs/456/jobs?per_page=100")
    assert a == b == "repos/*/*/actions/runs/*/jobs"


def test_route_key_separates_genuinely_different_routes():
    keys = {
        gh_transport._route_key("repos/o/r/actions/runs/1/jobs?per_page=100"),
        gh_transport._route_key("repos/o/r/actions/workflows/7/runs?per_page=20"),
        gh_transport._route_key("repos/o/r/actions/jobs/9/logs"),
        gh_transport._route_key("repos/o/r/commits/abc/check-runs?per_page=100"),
    }
    assert len(keys) == 4


def test_route_key_collapses_non_numeric_params_too():
    """R2. `_route_key` used to collapse only NUMERIC segments, which left two whole
    families keyed per-VALUE — a fresh bucket per commit SHA and a fresh bucket per
    workflow FILE. Under the old per-route governor that meant those families were paced by
    nothing at all (every call arrived at a cold bucket with a full burst).

    A route is the TEMPLATE, not the literal path: two SHAs are one route, two workflow
    files are one route, and two repos are one route."""
    # Per-SHA: `GET /repos/{owner}/{repo}/commits/{ref}/check-runs` is ONE route.
    assert (gh_transport._route_key("repos/o/r/commits/a1b2c3d4/check-runs?per_page=100")
            == gh_transport._route_key("repos/o/r/commits/deadbeef/check-runs?per_page=100")
            == "repos/*/*/commits/*/check-runs")
    # Per-FILE: `GET /repos/{owner}/{repo}/contents/{path}` is ONE route — and `{path}`
    # contains slashes, so it must collapse whole, not segment by segment.
    assert (gh_transport._route_key("repos/o/r/contents/.github/workflows/ci.yml")
            == gh_transport._route_key("repos/o/r/contents/.github/workflows/release.yml")
            == "repos/*/*/contents/*")
    # Per-REPO: a process auditing N repos is hitting ONE route, not N.
    assert (gh_transport._route_key("repos/octo/hello/actions/runs/1/jobs")
            == gh_transport._route_key("repos/other/world/actions/runs/2/jobs"))


class _FakeClock:
    """Monotonic fake clock; `sleep` advances it. Lets the governor's pacing be
    asserted exactly, with no real waiting.

    `max_sleeps` turns a governor LIVE-LOCK into a test failure instead of a hang: the
    bucket's "is a whole token available?" test is a float comparison, and `wait` is
    computed as exactly the time for the missing fraction to accrue — which can re-round to
    a hair under 1.0 and loop forever, sleeping ever-smaller slivers. A hung suite tells you
    nothing; an assertion does."""

    def __init__(self, max_sleeps: int = 100_000) -> None:
        self.t = 0.0
        self.slept: list[float] = []
        self._max_sleeps = max_sleeps

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds
        if len(self.slept) > self._max_sleeps:
            raise AssertionError(
                f"the rate governor slept {len(self.slept)} times — it is live-locking "
                f"(sleeping slivers of {seconds!r}s and never admitting a token)")


#: What GitHub's docs actually say (verbatim, "Rate limits for the REST API" →
#: "Secondary rate limits"): "No more than 900 points per minute are allowed for REST API
#: endpoints, and no more than 2,000 points per minute are allowed for the GraphQL API
#: endpoint." The 900 is an AGGREGATE budget for the token across the whole REST API — the
#: parallel GraphQL clause scores 2,000 against a SINGLE endpoint, and no per-route
#: allowance appears anywhere in GitHub's rate-limit documentation. Every call this module
#: makes is a GET = 1 point, so points == requests.
_GITHUB_REST_POINTS_PER_MIN = 900


def test_the_governor_never_admits_more_than_the_documented_budget_in_any_60s():
    """THE governor invariant — restated against the limit GitHub actually scores.

    An earlier version of this test offered infinite load on ONE route and asserted ≤ 900.
    That proved a property of one BUCKET and said nothing about the number GitHub scores:
    the budget is the TOKEN's, across the whole REST API, so a per-route bucket admitted
    `N_routes × 850`. The load here is spread across MANY routes precisely because that is
    the case the old keying got wrong.

    Offer INFINITE load across every route the pass touches, for 60 fake seconds, and
    demand the TOTAL admitted stays inside GitHub's documented 900/min."""
    routes = [
        "repos/*/*/actions/workflows/*/runs",
        "repos/*/*/actions/runs/*/jobs",
        "repos/*/*/actions/jobs/*/logs",
        "repos/*/*/commits/*/check-runs",
        "repos/*/*/contents/*",
    ]
    clock = _FakeClock()
    gov = gh_transport._RestRateLimiter(now=clock.now, sleep=clock.sleep)   # the SHIPPED constants
    admitted = 0
    while clock.t < 60.0:
        gov.acquire(routes[admitted % len(routes)])
        admitted += 1
    assert admitted <= _GITHUB_REST_POINTS_PER_MIN, (
        f"{admitted} requests admitted across {len(routes)} routes in the first 60s — over "
        f"GitHub's documented {_GITHUB_REST_POINTS_PER_MIN} points/min AGGREGATE secondary "
        "limit for the token; a 403 there burns retry budget and, exhausted, sample data")
    # And the arithmetic that guarantees it, stated directly.
    assert gh_transport._REST_BURST + gh_transport._REST_RATE_PER_MIN <= _GITHUB_REST_POINTS_PER_MIN


def test_the_budget_is_shared_across_routes_because_github_scores_the_token():
    """R2/R7 — the corrected keying, as a behaviour.

    A per-route bucket is not "more conservative": more buckets means MORE admissions. Burn
    the budget on one route and the NEXT route must be paced too, because there is one
    budget, and it belongs to the token."""
    clock = _FakeClock()
    gov = gh_transport._RestRateLimiter(per_min=60, burst=10, now=clock.now, sleep=clock.sleep)
    for _ in range(10):
        gov.acquire("repos/*/*/actions/runs/*/jobs")     # burn the whole burst
    assert clock.slept == []
    gov.acquire("repos/*/*/commits/*/check-runs")        # a DIFFERENT route — still paced
    assert clock.slept == [pytest.approx(1.0)], (
        "a fresh route got a fresh full bucket — the governor is keyed per route, but "
        "GitHub scores the 900/min against the TOKEN across the whole REST API")


def test_the_check_run_and_contents_waves_are_paced_like_everything_else():
    """R2, at the endpoints that were completely unpaced.

    `_route_key` used to collapse only NUMERIC segments, so `commits/{sha}/check-runs` and
    `contents/{file}` each got a brand-new bucket — with a brand-new full burst — on EVERY
    call. Measured against the shipped constants, 60 check-run fetches took 0.0s of pacing.
    This PR also makes the `contents` reads an 8-wide wave (they were serial), so "the
    governor covers them" is load-bearing, not cosmetic."""
    clock = _FakeClock()
    gov = gh_transport._RestRateLimiter(per_min=60, burst=10, now=clock.now, sleep=clock.sleep)
    for i in range(60):                        # 60 DISTINCT SHAs
        gov.acquire(gh_transport._route_key(f"repos/o/r/commits/{i:08x}/check-runs?per_page=100"))
    assert clock.t >= 49.0, (
        f"60 check-run fetches on 60 distinct SHAs were paced for {clock.t}s — a per-SHA "
        "bucket means no pacing at all")

    clock2 = _FakeClock()
    gov2 = gh_transport._RestRateLimiter(per_min=60, burst=10, now=clock2.now, sleep=clock2.sleep)
    for i in range(60):                        # 60 DISTINCT workflow files
        gov2.acquire(gh_transport._route_key(f"repos/o/r/contents/.github/workflows/w{i}.yml"))
    assert clock2.t >= 49.0, (
        f"60 workflow `contents` reads were paced for {clock2.t}s — a per-FILE bucket "
        "means the newly-concurrent contents wave fires at full width, ungoverned")


def test_governor_lets_a_cold_start_burst_up_to_the_burst_allowance():
    # A cold start still bursts — just by `_REST_BURST` (a wave or so), not by a whole
    # minute's budget. So a small repo never notices the governor...
    clock = _FakeClock()
    gov = gh_transport._RestRateLimiter(per_min=60, burst=10, now=clock.now, sleep=clock.sleep)
    for _ in range(10):
        gov.acquire("route/a")
    assert clock.slept == []          # 10 free tokens, zero pauses
    # ...and the 11th is paced, because the burst is the CAPACITY, not the budget.
    gov.acquire("route/a")
    assert clock.slept == [pytest.approx(1.0)]


def test_governor_paces_once_the_bucket_is_dry():
    # per_min=60 => 1 token/sec. Burn the burst, then each further call must wait
    # exactly the refill time for one token.
    clock = _FakeClock()
    gov = gh_transport._RestRateLimiter(per_min=60, burst=10, now=clock.now, sleep=clock.sleep)
    for _ in range(10):
        gov.acquire("route/a")
    gov.acquire("route/a")
    assert clock.slept == [pytest.approx(1.0)]
    gov.acquire("route/a")
    assert clock.slept == [pytest.approx(1.0), pytest.approx(1.0)]


def test_governor_sustains_the_configured_rate_not_the_pool_width():
    # The whole point on a LARGE repo: burst bounds the cold start, the refill rate bounds
    # the sustained pace. Issue 3x the per-minute budget: after the burst, every further
    # call is paced, so the elapsed fake time must be at least the ~170 calls at 1/s.
    clock = _FakeClock()
    gov = gh_transport._RestRateLimiter(per_min=60, burst=10, now=clock.now, sleep=clock.sleep)
    for _ in range(180):
        gov.acquire("route/a")
    assert clock.t >= 169.0


def test_governor_paces_the_aggregate_across_threads():
    # The bucket is shared by the pool's threads, so N threads are paced together, not
    # N-times-over. 8 threads x 20 calls = 160 calls at 60/min with a 10-call burst:
    # 10 free, 150 paced => the fake clock must have advanced ~150s.
    clock = _FakeClock()
    lock = threading.Lock()

    def sleep(seconds: float) -> None:
        with lock:
            clock.sleep(seconds)

    def now() -> float:
        with lock:
            return clock.t

    gov = gh_transport._RestRateLimiter(per_min=60, burst=10, now=now, sleep=sleep)

    def worker() -> None:
        for _ in range(20):
            gov.acquire("route/a")

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert clock.t >= 145.0    # ~150 paced calls at 1/s (small float slack)


def test_default_width_is_the_measured_safe_12_and_env_overridable():
    """Width is a tunable module constant. The rate-limit detection / backoff the earlier
    "<= 8" ceiling was waiting on HAS landed (the governor below plus `_invoke`'s
    Retry-After retry and the global breaker), so the cap is lifted and the default is now
    the MEASURED-safe 12 — with the before/after the old ceiling asked for.

    12 was chosen against the WORST case in the dogfood set — gravitational/teleport, 541
    sampled runs: 8 -> 151s, 12 -> 120s (-21%), 16 -> 110s (-27%), all with ZERO rate-limit
    blocks and identical findings. Width 20 on that same repo tripped GitHub's secondary
    limit (2x slower, half the findings dropped), so 12 clears the worst case with margin.

    The knob is env-overridable (`CI_SPEEDUP_FETCH_CONCURRENCY`) for operators on a
    dedicated token; the shipped default (no override) must be 12, and must stay well
    inside GitHub's 100-concurrent secondary limit."""
    assert isinstance(cr._FETCH_CONCURRENCY, int)
    # "No more than 100 concurrent requests" (GitHub's other secondary limit).
    assert 1 <= cr._FETCH_CONCURRENCY <= 100
    # The shipped DEFAULT is the measured-safe 12 — proved in a FRESH interpreter with the
    # override explicitly REMOVED, so an ambient `CI_SPEEDUP_FETCH_CONCURRENCY` in the test
    # env can never silently skip (or flip) this assertion the way an in-process `if not
    # os.environ.get(...)` guard would.
    out = _resolve_width_in_subprocess(value=None)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "12", out.stdout
    # The override must be WIRED (env-derived), not a bare literal a future edit could freeze.
    src = (_SCRIPTS / "speedup_gh_transport.py").read_text(encoding="utf-8")
    assert 'os.environ.get("CI_SPEEDUP_FETCH_CONCURRENCY"' in src, (
        "the width must stay env-overridable so an operator on a dedicated token can tune "
        "it without a code change")


def _resolve_width_in_subprocess(value):
    """Resolve `_FETCH_CONCURRENCY` in a FRESH interpreter under a given override value.

    `value=None` removes the var from the child env entirely (proving the true default);
    any string sets it. Import-time resolution is the whole point, so a subprocess is the
    only faithful way to exercise it."""
    import subprocess as _sp
    env = {k: v for k, v in os.environ.items() if k != "CI_SPEEDUP_FETCH_CONCURRENCY"}
    env["PYTHONPATH"] = str(_SCRIPTS)
    if value is not None:
        env["CI_SPEEDUP_FETCH_CONCURRENCY"] = value
    return _sp.run([sys.executable, "-c",
                    "import collect_runs; print(collect_runs._FETCH_CONCURRENCY)"],
                   capture_output=True, text=True, env=env)


def test_env_override_actually_changes_the_width():
    """The override is resolved at import time, so prove it in a FRESH interpreter: setting
    `CI_SPEEDUP_FETCH_CONCURRENCY` must change the resolved constant end-to-end. A bare
    literal (or a value read once and cached wrong) would ignore it and fail this."""
    out = _resolve_width_in_subprocess(value="17")
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "17", out.stdout


def test_bad_and_out_of_range_overrides_degrade_safely_never_crash():
    """The override is operator-supplied, so a typo or an over-eager value must NEVER crash
    the pass (a non-int would otherwise raise at module import; a value < 1 would blow up at
    `ThreadPoolExecutor(max_workers=...)` mid-run). Bad input falls back to the default 12;
    out-of-range input clamps to [1, 100]. Each case is checked in a fresh interpreter."""
    # Empty / non-integer / whitespace -> safe default, import does NOT crash. `""` exercises
    # the `if not raw` empty branch; the rest the `int()` ValueError branch.
    for bad in ("", "abc", "12.5", "  ", "8x"):
        out = _resolve_width_in_subprocess(value=bad)
        assert out.returncode == 0, f"{bad!r} crashed import: {out.stderr}"
        assert out.stdout.strip() == "12", f"{bad!r} -> {out.stdout!r}"
    # Below-1 clamps up to 1 (never 0/-N, which would break the ThreadPoolExecutor).
    for low in ("0", "-5"):
        out = _resolve_width_in_subprocess(value=low)
        assert out.returncode == 0, out.stderr
        assert out.stdout.strip() == "1", f"{low!r} -> {out.stdout!r}"
    # Above GitHub's 100-concurrent ceiling clamps down to 100.
    out = _resolve_width_in_subprocess(value="500")
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "100", out.stdout
    # The governor must keep its worst-case 60s window inside the documented budget...
    assert 0 < gh_transport._REST_RATE_PER_MIN < _GITHUB_REST_POINTS_PER_MIN
    assert 0 < gh_transport._REST_BURST
    assert gh_transport._REST_BURST + gh_transport._REST_RATE_PER_MIN <= _GITHUB_REST_POINTS_PER_MIN
    # ...with REAL headroom, not a hair under the ceiling. The budget is the TOKEN's (the
    # user's shell and editor are on it too), GitHub says some endpoints cost more points
    # than a GET and does not publish which, and a 403 here still costs — backoff/retry
    # budget, and lost data if that budget is exhausted. A governor tuned to 94% of the
    # ceiling is not a safety margin.
    assert gh_transport._REST_BURST + gh_transport._REST_RATE_PER_MIN <= 0.8 * _GITHUB_REST_POINTS_PER_MIN, (
        "the governor's worst-case 60s window leaves <20% of GitHub's documented budget "
        "for everything else on the token")


def test_prefetch_window_stays_coupled_to_the_fetch_width():
    """The raw-log prefetch buffer is DERIVED from the pool width — `_TEXT_WINDOW = 2 ×
    width`, `_TEXT_LOW_WATER = width`. A future edit that froze either at a literal would
    silently decouple the buffer from the width (a raised override would no longer scale its
    peak-memory ceiling, or a lowered one would over-allocate). Pin the relationship."""
    assert cr._TEXT_WINDOW == 2 * cr._FETCH_CONCURRENCY
    assert gh_transport._TEXT_LOW_WATER == cr._FETCH_CONCURRENCY
