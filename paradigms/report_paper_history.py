"""Keep paper provenance when an existing mechanism acquires a formal report."""

from .evidence_association import countable_evidence, distinct_origins, mechanism_digest, support_revision
from .models import EvidenceType, ORIGIN_EVIDENCE_TYPES, _evidence_datetime, primary_material_url


def mixed_report_route(candidate):
    # An arXiv technical report can be typed as a paper itself. It cannot
    # become a mixed route by matching itself (or a mirror of the same work).
    origins = [item for item in candidate.input_evidence if item.evidence_type in ORIGIN_EVIDENCE_TYPES]
    reports = [item for item in origins if item.raw.get("origin_kind") == "technical_report"]
    return any(len(distinct_origins([item, report])) == 2
               for item in origins if item.evidence_type == EvidenceType.PRIMARY_PAPER
               for report in reports if item.fingerprint != report.fingerprint)


def carry_paper_support(candidate, *snapshots, blocked=()):
    """Transport prior receipts, not authority for a new mechanism or revision."""
    if not mixed_report_route(candidate):
        return
    active = {item.fingerprint: item for item in candidate.evidence
              if item.evidence_type == EvidenceType.PRIMARY_PAPER and primary_material_url(item)}
    papers = {
        fingerprint: receipt for fingerprint, receipt in candidate.prior_paper_support.get("papers", {}).items()
        if candidate.prior_paper_support.get("route_key") == candidate.key
        and fingerprint in active and fingerprint not in blocked
        and receipt["revision"] == support_revision(active[fingerprint])
    }
    for snapshot in snapshots:
        if snapshot.key != candidate.key:
            continue
        for item in snapshot.evidence:
            target = active.get(item.fingerprint)
            if target is None or item.fingerprint in blocked or support_revision(target) != support_revision(item):
                continue
            if snapshot.mechanism_origin_support and countable_evidence(snapshot, item):
                papers.setdefault(item.fingerprint, {
                    "revision": support_revision(item), "mechanism_digest": mechanism_digest(snapshot),
                })
    for snapshot in snapshots:
        if snapshot.prior_paper_support.get("route_key") != candidate.key:
            continue
        for fingerprint, receipt in snapshot.prior_paper_support["papers"].items():
            if (fingerprint in active and fingerprint not in blocked
                    and receipt["revision"] == support_revision(active[fingerprint])):
                papers.setdefault(fingerprint, receipt)
    candidate.prior_paper_support = {"route_key": candidate.key, "papers": papers} if papers else {}


def prior_paper_indices(candidate):
    """Only papers in the current (e.g. author-admitted) synthesis view."""
    if (candidate.prior_paper_support.get("route_key") != candidate.key
            or not mixed_report_route(candidate)):
        return {}
    papers = candidate.prior_paper_support["papers"]
    return {
        index: papers[item.fingerprint]["mechanism_digest"]
        for index, item in enumerate(candidate.evidence)
        if item.evidence_type == EvidenceType.PRIMARY_PAPER and item.fingerprint in papers
        and support_revision(item) == papers[item.fingerprint]["revision"]
        and item.raw.get("association_status") != "unverified"
    }


def adds_weekly_event(candidate, delivered):
    """A supporting document or a prose rewrite alone is not a weekly update."""
    current = candidate.freshness_assessment
    previous = [item for snapshot in delivered for item in snapshot.evidence
                if item.evidence_type in ORIGIN_EVIDENCE_TYPES
                and primary_material_url(item) and countable_evidence(snapshot, item)]
    previous_urls = {primary_material_url(item) for item in previous}
    known = len(distinct_origins(previous))
    recent_urls = set(current.get("recent_primary_urls", ()))
    for item in candidate.evidence:
        if item.evidence_type not in ORIGIN_EVIDENCE_TYPES:
            continue
        url = primary_material_url(item)
        if (url in recent_urls and url not in previous_urls and countable_evidence(candidate, item)
            and len(distinct_origins([*previous, item])) > known):
            return True
    old_urls, old_metric_events = set(), set()
    for snapshot in delivered:
        events = snapshot.freshness_assessment.get("current_uptake_evidence", ())
        urls = {event.get("url") for event in events}
        old_urls.update(urls)
        old_metric_events.update((event["url"], event["material_metric_observed_at"])
                                 for event in events if event.get("url")
                                 and event.get("material_metric_observed_at"))
        # For pre-upgrade delivery history, the persisted evidence can identify
        # the already reported measurement without rejudging its freshness.
        old_metric_events.update(
            (item.url, observed.isoformat()) for item in snapshot.evidence
            if item.url in urls and (observed := _evidence_datetime(item.raw.get("metric_delta_observed_at")))
        )
    for event in current.get("current_uptake_evidence", ()):
        if event["url"] not in old_urls:
            return True
        measured_at = event.get("material_metric_observed_at")
        if measured_at and (event["url"], measured_at) not in old_metric_events:
            return True  # Same post, genuinely new threshold-qualified observation.
    return False


def paper_already_delivered(candidate, delivered):
    """Match the same cited paper, not a shared title/topic or publisher."""
    previous = [item for snapshot in delivered for item in snapshot.evidence
                if item.evidence_type == EvidenceType.PRIMARY_PAPER and countable_evidence(snapshot, item)]
    previous_urls = {primary_material_url(item) for item in previous} - {""}
    known = len(distinct_origins(previous))
    return any(item.evidence_type == EvidenceType.PRIMARY_PAPER and countable_evidence(candidate, item)
               and (primary_material_url(item) in previous_urls or len(distinct_origins([*previous, item])) <= known)
               for item in candidate.evidence)
