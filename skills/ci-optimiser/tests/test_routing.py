"""SKILL.md routes every request to the part of the bundle that answers it."""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGETS = {
    "references/22-github-agent-ci.md": "github-agent-ci",
    "#audit-before-editing": "audit",
    "ci-speedup/GUIDE.md": "ci-speedup",
    "ci-speedup/GUIDE.md#phases": "ci-speedup-verify",
    "ci-score/GUIDE.md": "ci-score",
    "ci-secure/GUIDE.md": "ci-secure",
    "ci-secure/references/ci-gate.md": "ci-secure-gate",
    "ci-speedup/scripts/guard.py": "ci-speedup-guard",
    "references/20-maintainer-routes.md": "maintainer",
}


def table_routes(skill: str) -> dict[str, tuple[str, str]]:
    """Each quoted request phrase in the routing table, mapped to its target."""
    section = skill.split("## Route the request\n", 1)[1].split("\n## ", 1)[0]
    routes = {}
    for request, load, mode in re.findall(
        r"^\| (.+?) \| (.+?) \| `([A-Z]+)` \|$", section, re.M
    ):
        link = re.search(r"\]\(([^)]+)\)", load)
        target = TARGETS[link[1]]
        for phrase in re.findall(r'"([^"]+)"', request):
            routes[phrase.casefold()] = (target, mode)
    return routes


class RoutingTest(unittest.TestCase):
    def setUp(self):
        self.skill = (ROOT / "SKILL.md").read_text()
        self.contract = json.loads((ROOT / "evals/routing.json").read_text())["routes"]

    def test_every_capability_is_routed_in_the_expected_mode(self):
        actual = set(table_routes(self.skill).values())
        edits = {"ci-secure-gate", "ci-speedup-guard"}
        self.assertEqual(actual, {
            (target, "IMPLEMENT" if target in edits else "OBSERVE")
            for target in TARGETS.values()
        })

    def test_table_phrases_agree_with_the_contract(self):
        expected = {route["prompt"].casefold(): route["expected"] for route in self.contract}
        self.assertEqual(len(expected), len(self.contract))
        self.assertLessEqual(set(expected.values()), set(TARGETS.values()))
        for phrase, (target, _) in table_routes(self.skill).items():
            with self.subTest(phrase=phrase):
                self.assertEqual(expected.get(phrase), target)

    def test_stitch_examples_leave_fix_and_reverification_to_the_operator(self):
        guide = (ROOT / "references/22-github-agent-ci.md").read_text()
        runs = re.findall(r"^.*stitch-agent@\S+ run (.+)$", guide, re.M)
        self.assertTrue(runs)
        for run in runs:
            if "--dry-run" not in run.split():
                self.assertIn("--no-push", run.split())
                self.assertRegex(run, r"--max-attempts 1(?: |$)")

    def test_engine_guides_are_not_entrypoints(self):
        for guide in ("ci-speedup", "ci-score", "ci-secure"):
            with self.subTest(guide=guide):
                text = (ROOT / guide / "GUIDE.md").read_text()
                self.assertFalse(text.startswith("---"))
                self.assertIn("](../SKILL.md#route-the-request)", text)


if __name__ == "__main__":
    unittest.main()
