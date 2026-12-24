# GitHub CI and PR setup for agents

- [x] Route setup requests to the bundled guide in OBSERVE mode. The missing route failed the initial test.
- [x] Check CLI options, permissions, monitoring fallbacks and queue isolation against primary sources.
- [x] Validate the guide and template. Repository tests passed with 41 skips and 5 expected failures. Actionlint and offline zizmor passed. Both rejected faulty copies.
- [x] Review the publication diff. Keep integrations and branch rules opt-in.
- [x] Run 51585613995 passed all 32 test jobs but six waited 96–118 seconds against the 90-second budget. The aggregate job waited 17 seconds against its 10-second budget. Use eight balanced shards per Python, preserve all limits and check release inventory and README consistency.
- [x] Run 51587324711 still exceeded the wait budget. Reduce to four balanced shards per Python and keep the timing gates intact.
- [x] Use the scanner lock shipped by the action. Keep Stitch report-only, protect raw logs and document subscription ownership.
- [x] Run 51588521968 hit 120 seconds on Python 3.x shard 1/4. Six shards separate the two largest measured golden cases and reduce planned per-shard load from 150.7 to 100.5 weight units.
- [x] Run 51589756682 timed out on Python 3.10 shard 5/6. Compact transient replay JSON. Fixed-clock Python 3.10 preparation fell from 6.84 to 3.57 seconds with all 13,407 names and decoded payloads preserved.

## PR 52 runner wait

Run 51591299172 passed the full matrix. The aggregate check waited 19 seconds before checkout against a strict 10-second limit.

- Use the GitHub-hosted slim pool for the short aggregate job. Keep the test and lint environments, required dependencies, read-only permissions and every timing limit.
- Check the workflow contract, full suite, lint and first-attempt hosted results. Confirm the queue result and merged tree.
