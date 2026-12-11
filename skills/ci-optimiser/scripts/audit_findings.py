"""Normalize engine evidence without treating a configuration lead as measured savings."""
from collections import defaultdict
import hashlib
import json

FAMILIES = {
    "OPT28": "checkout.depth",
    "ci.checkout.shallow-clone": "checkout.depth",
    "P5.1": "action.mutable-reference",
    "ci.security.pinned-action-shas": "action.mutable-reference",
}
CLASSES = ("measured", "statically_verified", "provider_documented", "inferred", "experimental_hypothesis")


def observation(source, pattern, path, evidence, *, job="", step="", workflow=None,
                dimension=None, evidence_class="statically_verified", root_cause=None,
                provider="github_actions", attention=0, priority=2):
    family = FAMILIES.get(pattern, pattern)
    key = (provider, path, workflow or path, job, step, family, root_cause or family)
    if evidence_class not in CLASSES:
        raise ValueError("unknown evidence class")
    return key, {"source": source, "pattern": pattern, "dimension": dimension or source,
                 "class": evidence_class, "evidence": evidence, "attention": attention,
                 "priority": priority}


def engine_rows(engine, doc):
    if engine == "ci-score":
        for check in doc["ci_score"]["checks"]:
            if check["state"] == "fail":
                for path in check.get("files") or [""]:
                    yield observation(engine, check["check_id"], path, check["evidence"],
                                      dimension="hygiene")
        return
    occurrences = defaultdict(int)
    for finding in doc["findings"]:
        if engine == "ci-speedup" and finding.get("advisory"):
            continue
        pattern = finding["pattern"]
        evidence = {k: finding[k] for k in ("title", "evidence", "measured_signal", "measured_evidence",
                        "derived_note", "evidence_kind", "fix_strategy", "fix_recipe_anchor", "line", "severity")
                    if k in finding}
        category = "statically_verified"
        if finding.get("evidence_kind") == "derived" or finding.get("pattern_class") == "data-driven":
            category = "inferred"
        if finding.get("measured_evidence"):
            category = "measured"
        for job in finding.get("affected_jobs") or [""]:
            path = finding.get("workflow_file") or ""
            index = path, job, pattern
            occurrences[index] += 1
            subject = finding.get("subject")
            step = subject if isinstance(subject, str) and subject else f"{pattern}#{occurrences[index]}"
            yield observation(engine, pattern, finding.get("workflow_file") or "", evidence,
                              job=job, step=step, evidence_class=category,
                              dimension="security" if engine == "ci-secure" else "latency",
                              priority=0 if str(finding.get("severity")).lower() in ("critical", "high") else 2)


def merge(rows, locations=None):
    buckets = {}
    for key, evidence in rows:
        detail = evidence["evidence"]
        line = detail.get("line") if isinstance(detail, dict) else None
        if type(line) is int and locations:
            matches = [(job, step) for start, end, job, step in locations.get(key[1], ())
                       if start <= line <= end and (not key[3] or job == key[3])]
            if len(matches) == 1:
                key = (*key[:3], *matches[0], *key[5:])
        buckets.setdefault(key, []).append(evidence)
    # An aggregate check may corroborate one located cause. With several
    # possible locations retain the aggregate at its actual precision.
    for key in list(buckets):
        if key[3:5] != ("", "") or not all(e["source"] == "ci-score" for e in buckets[key]):
            continue
        matches = [other for other in buckets if other[:3] == key[:3] and other[5:] == key[5:]
                   and other[3:5] != ("", "")]
        if len(matches) == 1:
            buckets[matches[0]].extend(buckets.pop(key))
    result = []
    for key, evidence in sorted(buckets.items()):
        encoded = json.dumps(key, ensure_ascii=True, separators=(",", ":")).encode()
        unique = {json.dumps(row, sort_keys=True): row for row in evidence}
        result.append({"id": hashlib.sha256(encoded).hexdigest()[:24],
                       **dict(zip(("provider", "file", "workflow", "job", "step", "pattern_family",
                                   "root_cause"), key)),
                       "dimensions": sorted({e["dimension"] for e in evidence}),
                       "evidence": [unique[k] for k in sorted(unique)],
                       "evidence_class": min((e["class"] for e in evidence), key=CLASSES.index),
                       "attention_cost": max(e["attention"] for e in evidence),
                       "priority": min(e["priority"] for e in evidence)})
    return sorted(result, key=lambda r: (r["priority"], CLASSES.index(r["evidence_class"]),
                                         -r["attention_cost"], r["id"]))
