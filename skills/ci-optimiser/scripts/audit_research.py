"""Reuse dated primary-source facts per category. The host performs authorized lookups."""
from datetime import datetime, timedelta, timezone
import json
import re
from pathlib import Path
import subprocess
import tempfile
from urllib.parse import urlsplit

MANIFEST = Path(__file__).resolve().parents[1] / "references" / "research-freshness.json"


def valid(record, policy, now):
    if not isinstance(record, dict) or not isinstance(record.get("fact"), str) or not record["fact"].strip():
        return False
    try:
        url = urlsplit(record["url"])
        checked = datetime.fromisoformat(record["checked_at"].replace("Z", "+00:00"))
        age = now - checked
        port = url.port
    except (KeyError, ValueError, TypeError, AttributeError):
        return False
    return (url.scheme == "https" and url.hostname in policy["sources"] and not url.username
            and not url.query and not port and ".." not in url.path and "%" not in url.path
            and any(re.fullmatch(pattern, url.path) for pattern in policy["sources"][url.hostname])
            and timedelta(0) <= age < timedelta(hours=policy["max_age_hours"]))


def research(categories, cache=None, fetch=None, *, force=False, now=None):
    clock = lambda: now or datetime.now(timezone.utc)
    policies = json.loads(MANIFEST.read_text())
    result = {}
    for key in sorted(set(categories)):
        policy = policies[key]
        path = cache / (key + ".json") if cache else None
        record = None
        if path and path.exists() and not force:
            try:
                record = json.loads(path.read_text())
            except (ValueError, UnicodeError):
                record = None
        if valid(record, policy, clock()):
            result[key] = {"status": "cached", "class": "provider_documented", "record": record}
            continue
        if fetch is None:
            result[key] = {"status": "refresh_required"}
            continue
        try:
            record = fetch(key)
            if not valid(record, policy, clock()):
                raise ValueError("invalid source or freshness")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            result[key] = {"status": "refresh_failed", "reason": type(exc).__name__}
            continue
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
                json.dump(record, tmp)
            Path(tmp.name).replace(path)
        result[key] = {"status": "refreshed", "class": "provider_documented", "record": record}
    return result
