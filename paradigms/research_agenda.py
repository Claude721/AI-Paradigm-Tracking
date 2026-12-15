"""Full metadata census; quotas apply to network/model work, never to visibility."""
from __future__ import annotations

from collections import Counter, deque
import json
import hashlib
from datetime import timedelta
import re

from database.origin_state import source_signature
from .delivery_policy import bounded_origins
from .models import _evidence_datetime
from .paper_author_gate import IDENTITY_BASE, _known_institutions
from .research_focus import comparison_lead, receipt_current
from .work_identity import declared, alias_reason


# Work-level evidence, not a hit on a topic, raw platform rank, or a mention
# of an institution in prose. These names are produced by research_focus.
WORK_SIGNALS = frozenset({
    "external_action", "measured_attention", "multiple_public_posts", "work_bound_news",
    "original_implementation_interest", "repository_interest", "paper_platform_attention",
    "author_reported_measured_comparison",
})


def stretch(ranked, base, priority, *, extra=None):
    """Protect the ordinary allocation, then admit only qualifying overflow."""
    selected = ranked[:base]
    for item in ranked[base:]:
        if extra is not None and len(selected) >= base + extra:
            break
        if priority(item):
            selected.append(item)
    return selected


def team_key(item, proof):
    """For scheduling only. Never construct or merge a person's biography."""
    if proof.get("author_id"):
        return proof["author_id"]
    if proof.get("basis") == "verified_collective":
        return "collective:" + proof["team"].casefold()
    if proof.get("basis") == "official_publisher":
        return "publisher:" + proof["team"].casefold()
    if proof.get("provider") == "arxiv_byline":
        from .researcher_identity import normalized_person_name
        pair = sorted(set(normalized_person_name(name) for name in item.authors[:2] if name))
        if len(pair) == 2 and normalized_person_name(proof["author"]) in pair:
            return "byline:" + hashlib.sha256(json.dumps(
                [pair, sorted(proof["institutions"])], ensure_ascii=False).encode()).hexdigest()
    return ""


def work_key(item):
    for kind in ("arxiv", "doi", "openreview"):
        value = str(item.identifiers.get(kind) or "").casefold()
        if kind == "doi" and value.startswith("10.48550/arxiv."):
            kind, value = "arxiv", value.split("arxiv.", 1)[1]
        if value:
            return kind + ":" + (re.sub(r"v\d+$", "", value) if kind == "arxiv" else value)
    return item.fingerprint


def _rotate(priority, waiting, ratio=4):
    """Reserve actual service for the oldest unvisited, not just a queue label."""
    seen = set()
    oldest = iter(waiting)
    for item in priority:
        if item.fingerprint in seen:
            continue
        seen.add(item.fingerprint)
        yield item
        if len(seen) % ratio == ratio - 1:
            other = next((x for x in oldest if x.fingerprint not in seen), None)
            if other is not None:
                seen.add(other.fingerprint)
                yield other


class Agenda:
    def __init__(self, origins, *, options, store=None, supporting=()):
        now = options["reference_time"]
        cutoff = now - timedelta(days=options["ordinary_days"])
        self.rows = {}
        self.visited, self.history = store.work_memory(now) if hasattr(store, "work_memory") else ({}, {})
        self.order = bounded_origins(origins, limit=len(origins), **options)
        keys = {i.fingerprint for i in self.order}
        for item in sorted(origins, key=lambda i: i.fingerprint):
            if item.fingerprint not in keys:
                self.order.append(item)
                keys.add(item.fingerprint)
        self.ordinal = {i.fingerprint: n for n, i in enumerate(self.order)}
        self.budget = {}
        signals, headlines, references = set(), [], []
        from sources.direction_signal_source import REGISTRY, _matches
        subjects = json.loads(REGISTRY.read_text(encoding="utf-8"))["specialized_topics"]
        for signal in supporting:
            when = _evidence_datetime(signal.published_at)
            if when and cutoff <= when <= now:
                signals.add(work_key(signal))
                references.append(" ".join((signal.title, signal.summary, signal.url,
                                           str(signal.raw.get("referenced_url", "")))))
                if signal.source == "publisher-news-feed":
                    headlines.append(signal.title)
        # Cheap inverted lookup for scheduling only. Factual association is
        # independently rechecked on each individual post in research_focus.
        text = "\n".join(references)
        signals.update("arxiv:" + value for value in re.findall(
            r"(?<!\d)(\d{4}\.\d{4,5})(?:v\d+)?(?!\d)", text))
        links = set(re.findall(r'https?://[^\s?#<>()\[\]{}"\'，。；、]+', text))
        links = {url.rstrip("/.,;") for url in links}
        for item in self.order:
            project, alias = declared(item)
            work = work_key(item)
            reasons = []
            if any(_matches(item.title + " " + item.summary[:600], topic["media_terms"]) for topic in subjects):
                reasons.append("tracked_direction")
            if alias:
                reasons.append("named_project")
            if item.raw.get("event_recall_key") or work in signals or item.url.rstrip("/") in links or (
                    any(page.rstrip("/") in links for page in project)) or (
                    alias and any(alias_reason(item, title) for title in headlines)):
                reasons.append("current_event")
            if item.raw.get("required_report_document") or item.raw.get("origin_kind") == "technical_report":
                reasons.append("primary_report")
            if item.raw.get("priority_researcher_match"):
                reasons.append("researcher_lead")
            if project:
                reasons.append("declared_project")
            if comparison_lead(item.summary[:2400]):
                reasons.append("comparison_lead")
            date = _evidence_datetime(item.published_at)
            if date and cutoff <= date <= now:
                reasons.append("current_publication")
            domains = item.raw.get("frontier_domains")
            self.rows[item.fingerprint] = dict(revision=item.source_revision or source_signature(item),
                work_id=work, alias=alias, reasons=reasons, author_id="", domains=[
                    tag for tag in (domains if isinstance(domains, list) else []) if isinstance(tag, str) and tag][:12],
                outcome="identity_wait")

    def _last(self, item):
        return self.visited.get((item.fingerprint, self.rows[item.fingerprint]["revision"]), "")

    def rank(self, items, *, verified=False):
        # Callers may pass a filtered, shuffled or concurrently assembled
        # subset. Recover our own source/domain/freshness tie-breaker.
        items = sorted(items, key=lambda i: self.ordinal[i.fingerprint])
        def priority(item):
            why = self.rows[item.fingerprint]["reasons"]
            return ("current_event" not in why, "primary_report" not in why,
                    "team_continuity" not in why, "known_institution" not in why,
                    "researcher_lead" not in why, "declared_project" not in why,
                    "comparison_lead" not in why, "current_publication" not in why, self._last(item))
        if verified:
            items = [i for i in items if self.rows[i.fingerprint]["outcome"] == "opportunity_wait"]
        waiting = sorted(items, key=lambda i: (self._last(i), not i.raw.get("rotation_revision", False)))
        # A popular channel must not exhaust identity requests. Each lane
        # nominates its next distinct work; signals are not technical votes.
        lanes = []
        for tag in ("current_event", "team_continuity", "tracked_direction", "named_project",
                    "known_institution", "primary_report", "comparison_lead", "researcher_lead"):
            group = [i for i in items if tag in self.rows[i.fingerprint]["reasons"]]
            if group:
                lanes.append(deque(sorted(group, key=lambda i: (self._last(i), priority(i)))))
        ranked, seen = [], set()
        while any(lanes):
            for group in lanes:
                while group:
                    item = group.popleft()
                    if item.fingerprint not in seen:
                        ranked.append(item)
                        seen.add(item.fingerprint)
                        break
        order = [*ranked, *(i for i in items if i.fingerprint not in seen)]
        order.sort(key=self.investigation_tier)
        result = list(_rotate(order, waiting))
        for n, item in enumerate(result, 1):
            self.rows[item.fingerprint]["opportunity_rank" if verified else "identity_rank"] = n
        return result

    def investigation_tier(self, item):
        """Signals corroborated on this work outrank name/abstract matches."""
        why = set(self.rows[item.fingerprint]["reasons"])
        concrete = why & {"comparison_lead", "declared_project", "primary_report"}
        if ("current_event" in why or
                (concrete and why & {"team_continuity", "tracked_direction"}) or
                len(concrete) >= 2):
            return 0
        if ("primary_report" in why or
                (concrete and why & {"known_institution", "researcher_lead"})):
            return 1
        return 2

    def investigate(self, item):
        """Investigation leads can buy verification, never model admission."""
        return self.investigation_tier(item) < 2

    def _network_plan(self, ranked, base, *, local_events=False):
        plan = []
        for item in ranked:
            tier = self.investigation_tier(item)
            local = local_events and "current_event" in self.rows[item.fingerprint]["reasons"]
            if (len(plan) < base or (tier < 2 and len(plan) < 2 * base)
                    or (tier == 0 and not local)):
                plan.append(item)
        return plan

    def identity_plan(self, pending):
        # Only actual network misses consume the base. Preserve room for
        # downstream dependencies, and never expand for mere corpus size.
        base = IDENTITY_BASE
        plan = self._network_plan(pending, base)
        self.budget.update(identity_base=base, identity_planned=len(plan), network_misses=len(pending))
        for item in plan:
            self.rows[item.fingerprint]["identity_planned"] = True
        return plan

    def opportunities(self, ranked, base):
        checked = self._network_plan(ranked, base, local_events=True)
        for item in checked:
            self.rows[item.fingerprint]["query_planned"] = True
        self.budget.update(base=base, verified=len(ranked), preflight=len(checked))
        return checked

    def signals(self, item):
        if not receipt_current(item):
            return set()
        return {value["kind"] for value in item.raw["research_focus"]["basis"]}

    def research_order(self, items, decisions=None):
        def priority(item):
            row = self.rows[item.fingerprint]
            kinds = self.signals(item)
            why = set(row["reasons"])
            direct = kinds & WORK_SIGNALS
            team = why & {"team_continuity", "known_institution"}
            # A lead suffices only for cheap qualification. An overflow
            # research visit requires positive evidence and technical interest.
            confirmed = decisions is not None and (
                decisions.get(item.fingerprint, ("",))[0] == "full_review"
                or item.raw.get("required_report_document"))
            high = bool(row["outcome"] == "opportunity_wait" and confirmed
                        and (direct or (team and "direction_resource_activity" in kinds)))
            if decisions is not None:
                row["priority_research"] = high
            return (not high, not confirmed, not (team and direct), "external_action" not in kinds,
                    not direct, self.investigation_tier(item), row["opportunity_rank"])
        return sorted(items, key=priority)

    def allocate(self, items, decisions, base):
        ranked = self.research_order(items, decisions)
        def high(item):
            return self.rows[item.fingerprint]["priority_research"]
        chosen = stretch(ranked, base, high)
        for n, item in enumerate(ranked, 1):
            self.rows[item.fingerprint]["research_rank"] = n
        self.budget.update(priority=sum(map(high, ranked)), eligible=len(ranked),
                           selected=len(chosen), overflow=max(0, len(chosen) - base))
        return chosen

    def record_identities(self, gate):
        for item in self.order:
            row = self.rows[item.fingerprint]
            proof = gate.result(item)
            row["identity"] = proof.get("basis") or proof.get("reason") or proof["status"]
            if proof["status"] != "verified":
                if proof["status"] != "not_executed":
                    row["outcome"] = "identity_retry"
                continue
            row["outcome"] = "opportunity_wait"
            row["author_id"] = team_key(item, proof)
            row["identity_source"] = proof.get("source_url", "").split("?", 1)[0]
            row["institution_count"] = len(proof.get("institutions", []))
            row["provider"] = proof.get("provider", "")
            if _known_institutions(proof.get("institutions", [])):
                row["reasons"].append("known_institution")
            # Group signatures are weaker than a stable graph ID: use them
            # only to allocate investigation, never to claim a person's history.
            prior = {work for tag in row["domains"]
                     for work in self.history.get((row["author_id"], tag), ()) if work != row["work_id"]}
            if prior:
                row["reasons"].append("team_continuity")
                row["prior_works"] = sorted(prior)[:3]
            row["team_basis"] = (
                "same_direction_prior_works" if prior else
                "registered_institution_on_work" if "known_institution" in row["reasons"] else
                "verified_byline_no_track_record")
        waiting = [i for i in self.order if self.rows[i.fingerprint]["outcome"] == "identity_wait"]
        self.budget.update(identity_priority_wait=sum(self.investigate(i) for i in waiting),
                           identity_top_wait=sum(self.investigation_tier(i) == 0 for i in waiting))

    def finish(self, checked, decisions, selected, stats):
        chosen = {item.fingerprint for item in selected}
        for item in checked:
            row = self.rows[item.fingerprint]
            decision = decisions.get(item.fingerprint, ("", ""))[0]
            receipt = item.raw["research_focus"] if receipt_current(item) else {}
            row["qualification"] = decision
            row["signals"] = [basis["kind"] for basis in receipt.get("basis", [])]
            if item.fingerprint in chosen:
                row["outcome"] = "selected"
            elif decision == "screen_out" and not item.raw.get("required_report_document"):
                row["outcome"] = "screen_out"
            elif receipt.get("decision") == "watch" and (decision or "comparison_lead" not in row["reasons"]):
                row["outcome"] = "watch"
            else:
                row["outcome"] = "opportunity_wait"
        stats["work_census"] = {
            "allocation": self.budget,
            "total": len(self.rows), "outcomes": dict(Counter(r["outcome"] for r in self.rows.values())),
            "signals": dict(Counter(s for r in self.rows.values() for s in r.get("signals", ()))),
            "priority_reasons": dict(Counter(s for r in self.rows.values() for s in r["reasons"])),
        }
