"""ci-speedup contracts that exercise the published examples or source checkout."""
import json
import re
from collections import Counter
from pathlib import Path

import blocking_path as bp
import scan

REPO = Path(__file__).resolve().parents[2]
CATALOG = REPO / "skills/ci-optimiser/ci-speedup/references/patterns"


def test_every_finding_on_the_repository_has_a_stable_nonempty_subject():
    before = scan.scan(REPO, CATALOG, "main")["findings"]
    assert before
    assert all(isinstance(f.get("subject"), str) and f["subject"] for f in before)

    # Adding an unrelated clean job cannot re-key any existing occurrence.
    ci = REPO / ".github" / "workflows" / "ci.yml"
    original = ci.read_text(encoding="utf-8")
    doc = scan.yaml.safe_load(original)
    original_hits = {p: [h.match_text for h in fn(doc, original)]
                     for p, fn in scan._DETECTORS.items()}
    doc["jobs"]["guard-subject-control"] = {
        "runs-on": "ubuntu-latest", "steps": [{"run": "echo control"}]}
    changed = scan.yaml.safe_dump(doc, sort_keys=False)
    # Exercise the detector layer directly without mutating the checkout.
    changed_hits = {p: [h.match_text for h in fn(doc, changed)]
                    for p, fn in scan._DETECTORS.items()}
    assert all(all(subject for subject in subjects) for subjects in changed_hits.values())
    for pattern, subjects in original_hits.items():
        assert not (Counter(subjects) - Counter(changed_hits[pattern]))


def test_zero_budget_on_the_shipped_e2e_example_only_drops_the_budget_lines():
    # End-to-end proof on a real findings document: with nothing admitted, the
    # strict render must equal the default render minus exactly the budget
    # marker and its one-line statement (byte for byte otherwise).
    path = REPO / "examples" / "microsoft-playwright" / "findings.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    default = bp.render(json.loads(json.dumps(doc)))
    strict = bp.render(json.loads(json.dumps(doc)), minute_budget=0)
    marker = re.search(r"\n<!-- ci-speedup:minute-budget [^\n]* admitted=0 -->", default)
    summary_line = re.search(r"\n\nRunner-minute budget: [^\n]*measured runner-min/mo\)\.", default)
    assert marker and summary_line
    stripped = default.replace(marker.group(0), "", 1).replace(summary_line.group(0), "", 1)
    assert strict == stripped


def test_is_maintainer_source_true_in_this_checkout():
    # These tests run from the tracked monorepo source, so the 4c maintainer probe
    # must report True (it's what lets the gap signal tell a maintainer to draft a
    # detector). A symlinked install resolves into the same git tree.
    assert bp._is_maintainer_source() is True
