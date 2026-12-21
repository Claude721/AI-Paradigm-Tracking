"""Compare interventions for investigation. Only MAIN can confirm shared support."""
from __future__ import annotations

import hashlib
import re

from .evidence_association import countable_evidence, support_revision
from .models import ORIGIN_EVIDENCE_TYPES, ParadigmExtraction

AXES = ("object", "operation", "signal")


def mechanism_axes(value):
    """Short descriptive phrases, never an ID assigned by a model."""
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in AXES:
        phrase = value.get(key)
        if not isinstance(phrase, str) or len(phrase) > 96:
            return {}
        words = re.split(r"[\s_-]+", phrase.strip().casefold())
        if (not 2 <= len(words) <= 7 or not all(re.fullmatch(r"[a-z][a-z0-9]*", w) for w in words)
                or len(set(words)) < 2 or {"unknown", "unspecified", "unclear"} & set(words)):
            return {}
        result[key] = " ".join(words)
    return result if len(set(result.values())) == len(AXES) else {}


def _canonical(axes):
    """Normalize surface variation without sorting words or dropping argument roles."""
    result = []
    for key in AXES:
        words = axes[key].split()
        if key == "operation":
            # "at inference gate writes" and "gate writes during inference".
            if len(words) > 2 and words[-2] in ("at", "during") and words[-1] in ("inference", "training"):
                words = [words[-1], *words[:-2]]
            elif len(words) > 2 and words[0] in ("at", "during") and words[1] in ("inference", "training"):
                words = words[1:]
        # Regular plural heads only. Do not stem identifiers or verbs.
        if (key != "operation" and re.fullmatch("[a-z]{4,}s", words[-1])
                and not words[-1].endswith(("is", "us", "ss", "as", "ics", "ous", "ies"))):
            words[-1] = words[-1][:-1]
        result.append(" ".join(words))
    return tuple(result)


def axis_forms(hint):
    """Permit one complete, phase-preserving paraphrase. Never mix roles from two views."""
    axes = mechanism_axes(hint.get("axes"))
    if not axes:
        return ()
    primary = _canonical(axes)
    alternate = mechanism_axes(hint.get("functional_axes"))
    if alternate:
        other = _canonical(alternate)
        # These distinctions reverse the intervention or its information flow.
        guarded = {"training", "inference", "before", "after", "future", "past",
                   "without", "not", "no", "never", "negative", "positive",
                   "read", "write", "increase", "decrease", "freeze", "unfreeze",
                   "add", "remove", "enable", "disable", "maximize", "minimize"}
        if (primary != other and all((set(a.split()) & guarded) == (set(b.split()) & guarded)
                                     for a, b in zip(primary, other))):
            return primary, other
    return (primary,)


def extraction_hints(items):
    result = {}
    for item in items:
        if axes := mechanism_axes(item.mechanism_axes):
            hint = {"revision": support_revision(item.evidence), "axes": axes}
            if alternate := mechanism_axes(item.functional_axes):
                hint["functional_axes"] = alternate
            result[item.evidence.fingerprint] = hint
    return result


def active_hints(value):
    """A rejected, excluded or superseded source cannot link future work."""
    if not value.mechanism_hints or value.status == "rejected":
        return {}
    result = {}
    for source in value.evidence:
        if source.evidence_type not in ORIGIN_EVIDENCE_TYPES:
            continue
        hint = value.mechanism_hints.get(source.fingerprint)
        if (isinstance(hint, dict) and hint.get("revision") == support_revision(source)
                and countable_evidence(value, source)):
            result[source.fingerprint] = hint
    return result


def active_axes(value):
    rows = ([value.mechanism_axes] if isinstance(value, ParadigmExtraction)
            else [hint.get("axes") for hint in active_hints(value).values()])
    return {tuple(axes[k] for k in AXES) for row in rows if (axes := mechanism_axes(row))}


def shared_forms(value):
    """Every active source must share a whole view; aliases are not transitive."""
    hints = extraction_hints([value]) if isinstance(value, ParadigmExtraction) else active_hints(value)
    forms = [set(axis_forms(hint)) for hint in hints.values()]
    return set.intersection(*forms) if forms else set()


def _words(text):
    # Keep local order. Arbitrary fixed-width splitting of a Chinese sentence
    # loses every shared term as soon as an introductory clause shifts.
    parts = re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", text.casefold())
    return [gram for part in parts for gram in (
        [part] if part.isascii() else [part[i:i+3] for i in range(len(part)-2)])]


def _pairs(text):
    words = _words(text)
    return set(zip(words, words[1:]))


def shared_context(left, right):
    def terms(value):
        return {s.strip().casefold() for s in value.keywords if isinstance(s, str) and s.strip()}
    a, b = terms(left), terms(right)
    if a and b:
        return bool(a & b)
    return len(_pairs(left.problem_shift) & _pairs(right.problem_shift)) >= 2


def index_tokens(candidate):
    # Index separate dimensions so differently named routes are retrievable
    # through the existing two-posting intersection.
    return ({f"axis:{key}:{value}" for axes in shared_forms(candidate)
             for key, value in zip(AXES, axes)}
            | {f"pair:{a}:{b}" for a, b in _pairs(candidate.mechanism)})


def mechanism_match(left, right):
    """Provisional match only. Shared problem, name or domain never suffices."""
    a, b = active_axes(left), active_axes(right)
    if a and b:
        # Do not chain across an ambiguous historical cluster.
        return "axes" if shared_forms(left) & shared_forms(right) else ""
    one, two = left.mechanism.strip(), right.mechanism.strip()
    if not one or not two:
        return ""
    if one.casefold() == two.casefold():
        words = set(_words(one))
        if len(words) >= 6 or (len(words) >= 3 and shared_context(left, right)):
            return "exact"
        return ""
    # Legacy text needs matching, ordered phrases, not just a bag of topic
    # words. A shared statement about the problem is not an intervention.
    x, y = _pairs(one), _pairs(two)
    common = x & y
    same_problem = left.problem_shift.strip() and left.problem_shift.strip() == right.problem_shift.strip()
    if (len(common) >= 2 and (same_problem or len(common) >= 0.5 * max(len(x), len(y)))
            and shared_context(left, right)):
        return "phrase"
    if len(common) >= 2:
        return "partial"
    return ""


def legacy_labels_agree(item, other):
    """Short labels require both reusable compound terms and a common parent."""
    def phrases(value):
        return {tuple(words) for word in value.keywords
                if isinstance(word, str) and len(words := _words(word)) >= 2}
    return (bool(item.lineage_parent.strip())
            and item.lineage_parent.strip().casefold() == other.lineage_parent.strip().casefold()
            and not _pairs(item.mechanism) and not _pairs(other.mechanism)
            and len(phrases(item) & phrases(other)) >= 3)


def split_key(key, fingerprint):
    """A provisional name collision must not overwrite the original route."""
    suffix = hashlib.sha256(f"{key}\n{fingerprint}".encode()).hexdigest()[:20]
    return f"{key[:96]}-{suffix}"
