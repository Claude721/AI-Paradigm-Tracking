"""Independent, batch-bound labels for the offline SUB input benchmark only."""
from collections import Counter, defaultdict
import hashlib
import json


def observation_revision(item):
    from database.origin_state import source_signature
    fields = [item.source, source_signature(item), item.source_revision, item.raw.get("arxiv_id")]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def blind_sample(origins, reference_time, per_source):
    """Sample distinct works before consulting any identity or selection state."""
    from paradigms.research_agenda import work_key
    works = {}
    for item in sorted(origins, key=lambda i: (i.fingerprint, observation_revision(i))):
        works.setdefault(work_key(item), item)
    counts, cases = Counter(), []
    for work in sorted(works, key=lambda w: hashlib.sha256(w.encode()).digest()):
        item = works[work]
        if counts[item.source] >= per_source:
            continue
        counts[item.source] += 1
        cases.append(dict(work_id=work, revision=observation_revision(item), title=item.title,
                          summary=item.summary[:2400], label=None, reason=""))
    return {"reference_time": reference_time, "cases": cases}


def validate(panel):
    if not isinstance(panel, dict) or not isinstance(panel.get("reference_time"), str):
        raise ValueError("benchmark requires a frozen reference_time")
    cases = panel.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError("benchmark requires a nonempty case list")
    seen = set()
    for case in cases:
        if (not isinstance(case, dict) or case.get("label") not in ("read", "skip", "uncertain")
                or any(not isinstance(case.get(k), str) or not case[k].strip()
                       for k in ("work_id", "revision", "reason")) or case["work_id"] in seen):
            raise ValueError("each distinct work needs a revision, label and reason")
        seen.add(case["work_id"])
    return panel


def evaluate(panel, observations):
    """Join only *after* the complete replay. Never transfer a label to another version."""
    index = defaultdict(list)
    for observation in observations:
        index[observation["work_id"]].append(observation)
    rows, stages, counts = [], defaultdict(Counter), Counter()
    for case in validate(panel)["cases"]:
        work, label = case["work_id"], case["label"]
        versions = index[work]
        exact = [r for r in versions if r["revision"] == case["revision"]]
        if len(exact) == 1:
            row = dict(exact[0])
        else:
            stage = "ambiguous" if exact else "version_changed" if versions else "absent"
            row = {"work_id": work, "stage": stage}
        stage = row["stage"]
        stages[label][stage] += 1
        rows.append(dict(row, label=label))
        if label == "uncertain" or stage in {"ambiguous", "version_changed", "absent", "alias"}:
            counts["excluded"] += 1
            continue
        rendered = stage in {"positive_prompt", "comparison_probe"}
        counts["read" if label == "read" else "skip"] += 1
        if rendered:
            counts["read_prompt" if label == "read" else "skip_prompt"] += 1
    hits = counts["read_prompt"]
    prompts = hits + counts["skip_prompt"]
    return {"scope": "exact_snapshot_SUB_input_only", "cases": rows, "by_label": dict(stages),
            "counts": counts, "prompt_recall": hits / counts["read"] if counts["read"] else None,
            "prompt_precision": hits / prompts if prompts else None}
