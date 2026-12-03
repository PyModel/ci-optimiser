"""Engines depend on `shared/`, never on each other, and `shared/` on no engine.

Logic two engines need lives once in `shared/`; an engine importing a sibling
engine's module would tie two engines that change for different reasons.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINES = ("ci-speedup", "ci-score", "ci-secure")
SIBLING_REFERENCE = re.compile(r"ci[-_](speedup|score|secure)")


def code_lines(path: Path):
    """Import statements and sys.path edits, the two ways a module reaches another."""
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith(("import ", "from ")) or "sys.path" in stripped:
            yield number, stripped


def offenders(directory: Path, allowed: str | None) -> list[str]:
    found = []
    for path in sorted(directory.rglob("*.py")):
        if {"tests", "__pycache__", "fixtures"} & set(path.relative_to(directory).parts):
            continue
        for number, line in code_lines(path):
            for match in SIBLING_REFERENCE.finditer(line):
                if match.group(0).replace("_", "-") != allowed:
                    found.append(f"{path.relative_to(directory)}:{number}: {line}")
    return found


class EngineBoundaryTest(unittest.TestCase):
    def test_engines_reach_no_sibling_engine(self):
        for engine in ENGINES:
            with self.subTest(engine=engine):
                self.assertEqual(offenders(ROOT / engine, engine), [])

    def test_shared_modules_reach_no_engine(self):
        self.assertEqual(offenders(ROOT / "shared", None), [])

    def test_the_check_can_fail(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            module = Path(tmp) / "x.py"
            module.write_text("sys.path.insert(0, str(BUNDLE / 'ci-speedup' / 'scripts'))\n")
            self.assertRegex(offenders(module.parent, "ci-score")[0], r"x\.py:1: sys\.path")


if __name__ == "__main__":
    unittest.main()
