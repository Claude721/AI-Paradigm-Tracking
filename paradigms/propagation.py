"""Public attention is not independent technical validation or eligibility.

Index snippets can wake research, but cannot certify that a public post was
read. Direct API posts get a small source/route/version-bound receipt which
survives removal of temporary community text. No network or model calls here.
"""
from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from runtime_clock import research_now
from .models import (ORIGIN_EVIDENCE_TYPES, EvidenceType, _evidence_datetime, _material_uptake_delta,
                     safe_public_contact_target, material_metric_signature)
from .evidence_association import countable_evidence, mechanism_digest, support_revision


DISCUSSION_TYPES = {EvidenceType.COMMUNITY_DISCUSSION, EvidenceType.SECONDARY_INTERPRETATION}


def work_reference(candidate, evidence):
    from sources.social_web_search_source import work_reference_reason
    if evidence.source == "hackernews" and evidence.raw.get("relationship") == "native_paper_share":
        from .paper_author_gate import _work_keys
        from sources.hn_paper_source import paper_link_id
        work = paper_link_id(evidence.raw.get("referenced_url"))
        if work and any(item.evidence_type == EvidenceType.PRIMARY_PAPER
                        and _work_keys(item).get("arxiv") == work for item in candidate.evidence):
            return "stable_work_id"
        return ""
    if evidence.source == "read-web-article":
        # Do not broadcast an already bound story to other papers by a
        # prolific author through the looser search-snippet heuristics.
        for key in ("secondary_read_receipt", "diffusion_receipt"):
            receipt = evidence.raw.get(key)
            origins = receipt.get("origins") if isinstance(receipt, dict) else None
            if isinstance(origins, dict) and any(o.fingerprint in origins
                    and origins[o.fingerprint] == support_revision(o)
                    for o in candidate.evidence if o.evidence_type in ORIGIN_EVIDENCE_TYPES):
                return "read_article_lead"
        return ""
    return work_reference_reason(candidate, " ".join((evidence.title, evidence.summary, evidence.url,
                                str(evidence.raw.get("referenced_url", "")))))


def _origin_versions(candidate):
    return {x.fingerprint: support_revision(x) for x in candidate.evidence
            if x.evidence_type in ORIGIN_EVIDENCE_TYPES and countable_evidence(candidate, x)}


def _binding_digest(candidate, origins, *, legacy=False):
    binding = {"route_key": candidate.key, "origins": sorted(origins.items())}
    if legacy:
        binding["mechanism"] = mechanism_digest(candidate)
    return hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()


def _direct_post(item):
    if item.raw.get("indexed_discovery_only") or not safe_public_contact_target("source", item.url):
        return False
    parsed = urlsplit(item.url)
    host = (parsed.hostname or "").casefold().removeprefix("www.")
    if item.source == "publisher-news-feed":
        from sources.direction_signal_source import REGISTRY
        return (item.raw.get("relationship") == "published_headline"
                and any(feed["url"] == item.raw.get("feed_url") and item.authors == [feed["name"]]
                    and urlsplit(feed["url"]).hostname == parsed.hostname
                    for feed in json.loads(REGISTRY.read_text(encoding="utf-8"))["media_feeds"]))
    if item.source == "hackernews":
        return host == "news.ycombinator.com" and parsed.path == "/item" and str(parse_qs(parsed.query).get("id", [""])[0]).isdigit()
    if item.source == "reddit":
        return (host == "reddit.com" or host.endswith(".reddit.com")) and "/comments/" in parsed.path
    if item.source == "x-title-search":
        return host in {"x.com", "twitter.com"} and "/status/" in parsed.path
    return False


def _article_digest(item):
    return hashlib.sha256(json.dumps([item.title, item.authors, item.summary],
                                     ensure_ascii=False).encode()).hexdigest()


def _article_matches(candidate, item):
    """Require a real, attributed, separately published report, not an index.

    Binding the story to a work never certifies independent validation.
    """
    from .evidence_validation import _same_actor_as_origin
    from .work_identity import article_binding
    from .models import _canonical_material_url
    read = item.raw.get("secondary_read_receipt")
    if (item.source != "read-web-article" or item.raw.get("indexed_discovery_only")
            or not isinstance(read, dict) or read.get("version") != 1
            or read.get("article_verified") is not True or read.get("route_key") != candidate.key
            or not isinstance(read.get("origins"), dict)
            or not item.url.startswith("https://") or not _canonical_material_url(item.url)
            or read.get("url") != item.url or item.raw.get("document_source_url") != item.url
            or read.get("published_at") != item.published_at
            or not item.authors or read.get("byline") != item.authors
            or not item.title or read.get("title") != item.title
            or len(item.summary) < 200
            or read.get("body_sha256") != hashlib.sha256(item.summary.encode()).hexdigest()
            or _same_actor_as_origin(candidate, item)):
        return {}, ""
    host = urlsplit(item.url).hostname.removeprefix("www.")
    matches, reason = {}, ""
    for origin in candidate.evidence:
        if origin.evidence_type not in ORIGIN_EVIDENCE_TYPES or not countable_evidence(candidate, origin):
            continue
        if host == (urlsplit(origin.url).hostname or "").removeprefix("www."):
            return {}, ""
        revision = support_revision(origin)
        if read["origins"].get(origin.fingerprint) != revision:
            continue
        association = article_binding(origin, item.title, item.summary)
        if association:
            matches[origin.fingerprint] = revision
            reason = association
    return matches, reason


def verified_diffusion(candidate, item):
    """A source-verified same-work post, not a claim of independent adoption."""
    if item.evidence_type not in DISCUSSION_TYPES or not countable_evidence(candidate, item):
        return False
    receipt = item.raw.get("diffusion_receipt", {})
    if (not isinstance(receipt, dict) or receipt.get("fingerprint") != item.fingerprint
            or receipt.get("url") != item.url or receipt.get("published_at") != item.published_at
            or not _evidence_datetime(item.published_at)):
        return False
    if item.source == "read-web-article":
        digest = receipt.get("article_sha256")
        if (receipt.get("version") != 2 or item.raw.get("indexed_discovery_only")
                or not isinstance(digest, str) or len(digest) != 64):
            return False
        if item.raw.get("content_scrubbed"):
            if item.summary or item.authors:
                return False
        elif digest != _article_digest(item):
            return False
    elif not _direct_post(item) or "article_sha256" in receipt:
        return False
    current = _origin_versions(candidate)
    if receipt.get("version") == 1:
        # Old receipts remain valid only under their original, stricter binding.
        # An already-invalid hash cannot establish a new work association.
        return bool(current) and receipt.get("binding") == _binding_digest(candidate, current, legacy=True)
    origins = receipt.get("origins")
    return (receipt.get("version") == 2 and isinstance(origins, dict) and bool(origins)
            and all(isinstance(key, str) and isinstance(revision, str) and revision
                    and current.get(key) == revision for key, revision in origins.items())
            and receipt.get("binding") == _binding_digest(candidate, origins))


def certify_diffusion(candidate):
    """Check work identity while text is available; never infer fame/quality."""
    for item in candidate.evidence:
        if item.evidence_type not in DISCUSSION_TYPES or not countable_evidence(candidate, item):
            continue
        valid = verified_diffusion(candidate, item)
        if valid and item.raw["diffusion_receipt"]["version"] == 2:
            continue
        if not _evidence_datetime(item.published_at):
            continue
        if item.source == "read-web-article":
            matches, reason = _article_matches(candidate, item)
            if matches:
                item.raw["diffusion_receipt"] = {"version": 2, "origins": matches,
                    "binding": _binding_digest(candidate, matches), "article_sha256": _article_digest(item),
                    "fingerprint": item.fingerprint, "url": item.url, "published_at": item.published_at,
                    "association": reason, "meaning": "public_attention_not_technical_validation"}
                item.raw["secondary_read_status"] = "verified_work_visibility"
            continue
        if not _direct_post(item):
            continue
        matches = {}
        reason = ""
        for origin in candidate.evidence:
            if origin.evidence_type not in ORIGIN_EVIDENCE_TYPES or not countable_evidence(candidate, origin):
                continue
            match = work_reference(SimpleNamespace(evidence=[origin]), item)
            if match in {"exact_work_title", "canonical_work_url", "stable_work_id", "declared_project_url"}:
                matches[origin.fingerprint] = support_revision(origin)
                reason = match
        if not matches and valid:
            # A valid v1 audit may have intentionally discarded the post body.
            # Keep all its original work dependencies when upgrading, not a
            # guessed subset. Do this before MAIN can paraphrase the mechanism.
            matches = _origin_versions(candidate)
            reason = item.raw["diffusion_receipt"].get("association", "legacy_work_audit")
        if not matches:
            continue
        item.raw["diffusion_receipt"] = {"version": 2, "origins": matches,
            "binding": _binding_digest(candidate, matches),
            "fingerprint": item.fingerprint, "url": item.url, "published_at": item.published_at,
            "association": reason, "meaning": "public_attention_not_technical_validation"}


def transfer_work_visibility(source, target, item):
    """Rebind only verified same-work attention, never technical endorsement.

    Useful after private post text was scrubbed. No receipt is invented from a
    topic match, missing body, source revision change or an excluded origin.
    """
    if not verified_diffusion(source, item):
        return False
    receipt = item.raw["diffusion_receipt"]
    origins = receipt.get("origins", _origin_versions(source))
    current = _origin_versions(target)
    rebound = {}
    for key, revision in origins.items():
        if current.get(key) == revision:
            rebound[key] = revision
            continue
        # A not-yet-observed discovery object has no database revision. Permit
        # only an exact source-content match, never replace a real store version.
        from database.origin_state import source_signature
        old = next((x for x in source.evidence if x.fingerprint == key), None)
        new = next((x for x in target.evidence if x.fingerprint == key
                    and countable_evidence(target, x)), None)
        if (old is None or new is None or new.source_revision
                or source_signature(old) != source_signature(new)):
            return False
        rebound[key] = support_revision(new)
    if not rebound:
        return False
    item.raw["diffusion_receipt"] = {**receipt, "version": 2,
        "origins": rebound, "binding": _binding_digest(target, rebound)}
    return True


def diffusion_items(candidate):
    return [item for item in candidate.evidence if verified_diffusion(candidate, item)]


def propagation_summary(candidate):
    attention = diffusion_items(candidate)
    return {"role": "advisory_not_eligibility", "verified_public_post_count": len(attention),
        "indexed_lead_count": sum(bool(x.raw.get("indexed_discovery_only")) for x in candidate.evidence),
        "meaning": "工作层面被看见，不等于每个子机制被讨论、独立复现或技术结论获验证",
        "public_posts": [{"url": x.url, "source": x.source, "published_at": x.published_at,
                          "metrics": x.metrics, "publisher_self_release": x.raw.get("relationship") == "author_self_release"}
                         for x in attention]}


def event_signature(item):
    parts = [item.fingerprint, item.published_at, material_metric_signature(item.metrics)]
    # A dated observation can move inside a single metric bucket. Preserve
    # legacy signatures for ordinary posts and sub-threshold counter noise.
    from .models import _material_metric_delta_amount
    measured = _evidence_datetime(item.raw.get("metric_delta_observed_at"))
    if measured and _material_metric_delta_amount(item):
        parts.append(measured.isoformat())
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def current_event_lead(item, *, reference_time, window_days):
    """The date of the measured change can differ from the post's date."""
    published = _evidence_datetime(item.published_at)
    if published and published > reference_time:
        return False
    if published and published >= reference_time - timedelta(days=max(window_days, 1)):
        return True
    return (not item.raw.get("indexed_discovery_only") and
            _material_uptake_delta(item, reference_time=reference_time, window_days=window_days))


def recent_related_events(candidate, supporting, *, reference_time=None, window_days=7):
    from .work_identity import alias_reason
    now = research_now(reference_time)
    existing = {event_signature(x) for x in candidate.evidence}
    return [x for x in supporting if x.evidence_type not in ORIGIN_EVIDENCE_TYPES
            and current_event_lead(x, reference_time=now, window_days=window_days)
            and safe_public_contact_target("source", x.url) and event_signature(x) not in existing
            and (work_reference(candidate, x) or x.source != "read-web-article" and any(
                alias_reason(o, x.title) == "project_name_lead" for o in candidate.evidence
                if o.evidence_type in ORIGIN_EVIDENCE_TYPES))]


def history_recall_plan(candidates, supporting, *, limit, reference_time=None, window_days=7,
                        verified_event_keys=()):
    """New events bypass the background polling count, never the Rubric.

    Input candidates arrive in durable least-recently-checked order. Pending
    research and initial observations remain eligible for bounded background
    retries. Technical rejects are revisited only on a new related event.
    """
    events, background = [], []
    for item in candidates:
        if item.key in verified_event_keys or recent_related_events(
                item, supporting, reference_time=reference_time, window_days=window_days):
            events.append(item)
        elif item.status != "rejected":
            background.append(item)
    return events + background[:max(limit, 0)], {"event_recalled_routes": len(events),
        "background_selected": min(len(background), max(limit, 0)),
        "background_unselected": max(len(background) - max(limit, 0), 0)}


