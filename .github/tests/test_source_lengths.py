"""Keep new or edited source files within the repository's line budget."""
from pathlib import Path
import hashlib
import json
import subprocess

ROOT = Path(__file__).resolve().parents[2]


def test_source_line_budget():
    baseline = json.loads((ROOT / ".github/legacy-large-sources.json").read_text())
    names = subprocess.check_output(["git", "ls-files", "-z", "--", "*.py", "*.js", "*.mjs", "*.sh"],
                                    cwd=ROOT).decode().split("\0")
    failures = []
    for name in filter(None, names):
        path = ROOT / name
        if not path.is_file():
            continue
        content = path.read_bytes()
        if len(content.splitlines()) > 1000 and hashlib.sha256(content).hexdigest() != baseline.get(name):
            failures.append(name)
    assert not failures, f"Split oversized source files: {failures}"
