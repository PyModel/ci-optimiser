#!/usr/bin/env python3
"""Run every bundled test and the repository-only tests (pytest.ini testpaths).

Extra arguments go to pytest, e.g. `-n 4 --shard 1/16` as CI runs one part.
"""
from pathlib import Path
import sys

import pytest


def main(argv: list[str]) -> int:
    root = Path(__file__).resolve().parent.parent
    return int(pytest.main(["-c", str(root / "pytest.ini"), "--rootdir", str(root), *argv]))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
