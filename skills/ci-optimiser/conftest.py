"""Test isolation and import paths for every suite in this skill bundle.

Git exports repo-addressing variables to hooks as absolute paths. A test that
runs `git init/add/commit` in its tmp_path would then rewrite the real
checkout (2026-07-30 incident: a linked-worktree pre-commit run turned the
developer repository bare). Removing them at import time, before any test
runs, confines every git subprocess to the directory it names.
"""
from pathlib import Path
import os
import sys

for _variable in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                  "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                  "GIT_NAMESPACE", "GIT_CONFIG_PARAMETERS"):
    os.environ.pop(_variable, None)

BUNDLE = Path(__file__).resolve().parent

# Engine module names overlap (e.g. `scan.py` and `run.py`). A bare import
# prefers the earlier directory; tests of a later engine load by path.
for _scripts in reversed(("shared", "ci-speedup/scripts", "ci-score/scripts", "ci-secure/scripts")):
    _path = str(BUNDLE / _scripts)
    if _path not in sys.path:
        sys.path.insert(0, _path)
