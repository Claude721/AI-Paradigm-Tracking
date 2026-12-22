"""Full metadata census; quotas apply to network/model work, never to visibility."""
from __future__ import annotations

from collections import Counter, deque
import json
import hashlib
from datetime import timedelta
import re

from database.origin_state import source_signature
from .delivery_policy import bounded_origins
from .models import EvidenceType, _evidence_datetime
from .paper_author_gate import (BYLINE_PROVIDERS, IDENTITY_BASE, _known_institutions,
                                _work_keys, openalex_authorship, team_proofs)
from .research_focus import comparison_lead, receipt_current, trial_lead
from .publication import report_preview, mark_report_title_page
from .work_identity import declared, alias_reason


# Work-level evidence, not a hit on a topic, raw platform rank, or a mention
# of an institution in prose. These names are produced by research_focus.
WORK_SIGNALS = frozenset({
    "external_action", "measured_attention", "multiple_public_posts", "work_bound_news",
    "original_implementation_interest", "repository_interest", "paper_platform_attention",
    "author_reported_measured_comparison", "author_reported_trial_lead", "author_reported_repository_trial",
})
OBSERVED_SIGNALS = frozenset(k for k in WORK_SIGNALS if not k.startswith("author_reported_"))


def visit_key(item):
    """Scheduling only. Changed input, publication edition or counters get a new turn."""
    signature = source_signature(item)
    payload = [item.fingerprint, item.source, signature, item.source_revision or signature, item.raw.get("arxiv_id"),
               item.raw.get("hf_featured_at"), item.metrics]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def query_visit(item, clock, days):
    """Only a complete work-level pass counts as served. Never reuse its verdict."""
    from sources.work_evidence_cache import PROVIDERS, CHECKPOINT
    from sources.repository_trial_source import project
    from sources.secondary_page_source import page_audit_complete
    focus = item.raw.get("research_focus")
    checkpoint = item.raw.get(CHECKPOINT)
    if not isinstance(focus, dict) or not isinstance(checkpoint, dict):
        return None
    receipts = checkpoint.get("receipts")
    if (focus.get("reference_time") != clock.isoformat() or focus.get("window_days") != days
            or focus.get("source_revision") != source_signature(item) or not isinstance(receipts, dict)
            or not receipts or not checkpoint.get("signature")):
        return None
    statuses = {k: r.get("status") for k, r in receipts.items() if isinstance(r, dict)}
    preflight = focus.get("preflight_status") or {}
    if not isinstance(preflight, dict):
        return None
    # A search receipt does not cover pages it returned or other applicable
    # acquisition steps. Older snapshots may predate those steps entirely.
    pages = {row.get("url") for row in checkpoint.get("evidence", ()) if isinstance(row, dict)
             and row.get("source") == "tavily-web" and isinstance(row.get("url"), str)}
    trial_status = preflight.get("repository_trial")
    complete = (set(PROVIDERS) <= statuses.keys() and any(statuses[k] == "completed" for k in PROVIDERS)
                and all(status in ("disabled", "completed") for status in statuses.values())
                and all(receipts[k].get("input_signature") for k in PROVIDERS)
                and preflight.get("community_preflight") in (None, "completed")
                and page_audit_complete(checkpoint.get("page_audit", {}), len(pages))
                and (trial_status in ("measured", "no_bound_comparison")
                     or (trial_status is None and not project(item))))
    # A positive result may rely on window-bound evidence. Keep its next
    # check; only a completed watch observation can yield a discretionary turn.
    return {"key": visit_key(item), "complete": complete,
            "rotatable": complete and focus.get("decision") == "watch" and not focus.get("basis")}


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
    if proof.get("provider") in BYLINE_PROVIDERS:
        from .researcher_identity import normalized_person_name
        pair = sorted(set(normalized_person_name(name) for name in item.authors[:2] if name))
        if len(pair) == 2 and normalized_person_name(proof["author"]) in pair:
            return "byline:" + hashlib.sha256(json.dumps(
                [pair, sorted(proof["institutions"])], ensure_ascii=False).encode()).hexdigest()
    return ""


def collaboration_keys(item, proof):
    """Look up a repeated roster without inferring that names are person IDs."""
    if item.evidence_type != EvidenceType.PRIMARY_PAPER or not proof.get("author"):
        return []
    from .researcher_identity import normalized_person_name as norm
    from .authorship import individual_name
    people = [norm(n) for n in item.authors[:3] if individual_name(n)]
    owner = norm(proof["author"])
    institutions = sorted({norm(n) for n in proof.get("institutions", []) if norm(n)})
    if not owner or not institutions or owner not in people:
        return []
    # Include the verified name itself, not just an unordered roster and
    # organization that could move from one co-author to another.
    return sorted({"pair-v1:" + hashlib.sha256(json.dumps(
        [owner, peer, institutions], ensure_ascii=False).encode()).hexdigest()
        for peer in people if peer and peer != owner})


def roster_hints(item, owner=None):
    """Weak repeat-byline locator for *investigation* only, not continuity proof."""
    if item.evidence_type != EvidenceType.PRIMARY_PAPER or len(item.authors) < 2:
        return []
    from .researcher_identity import normalized_person_name
    from .authorship import individual_name
    from itertools import combinations
    names = [normalized_person_name(n) for n in item.authors[:3] if individual_name(n)]
    return ["investigate-only:" + hashlib.sha256(json.dumps(sorted(pair)).encode()).hexdigest()
            for pair in combinations(names, 2) if all(pair) and pair[0] != pair[1]
            and (owner is None or normalized_person_name(owner) in pair)]


def work_domains(item, registry):
    from sources.direction_signal_source import specific_topics
    narrow = ["direction:" + t["id"] for t in specific_topics(item, registry)]
    domains = item.raw.get("frontier_domains")
    broad = [t for t in domains if isinstance(t, str) and t and not t.startswith(("direction:", "term:"))] if isinstance(domains, list) else []
    return list(dict.fromkeys([*narrow, *broad]))[:12]


def work_key(item):
    keys = _work_keys(item)
    for kind in ("arxiv", "doi", "openalex"):
        if keys.get(kind):
            return kind + ":" + keys[kind]
    if item.identifiers.get("openreview"):
        return "openreview:" + str(item.identifiers["openreview"])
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


_EVALUATION_GROUP = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:\\?%|％)\s+(?:on|for|across|under|with)\s+([\w-]+(?: [\w-]+){0,3})", re.I)


def _identity_leads(item):
    """Reasons to spend a free identity visit only. No gain, event or peer-review receipt."""
    text = item.summary[:2400]
    groups = {s.casefold() for s in _EVALUATION_GROUP.findall(text)}
    if (len(groups) >= 2 and re.search(r"\b(?:unseen|held[- ]out|out[- ]of[- ]distribution|"
                                     r"zero[- ]shot|unfamiliar|novel)\b", text, re.I)
            and re.search(r"\b(?:accuracy|precision|recall|success rates?|error rates?|F1)\b", text, re.I)):
        yield "evaluation_conditions"
    if item.source == "arxiv":
        comment = str(item.raw.get("arxiv_comment") or "")[:1000]
        if (re.search(r"\b(?:oral|spotlight|invited talk|keynote|plenary|best paper|paper award)\b", comment, re.I)
                and not re.search(r"\b(?:not|submitted|submission|withdrawn|rejected|pending)\b", comment, re.I)):
            yield "presentation_claim"


class Agenda:
    def __init__(self, origins, *, options, store=None, supporting=()):
        now = options["reference_time"]
        cutoff = now - timedelta(days=options["ordinary_days"])
        self.rows = {}
        completed = (store.completed_origin_revisions(origins)
                     if hasattr(store, "completed_origin_revisions") else {})
        self.visited, self.history = store.work_memory(now) if hasattr(store, "work_memory") else ({}, {})
        self.order = bounded_origins(origins, limit=len(origins), **options)
        keys = {i.fingerprint for i in self.order}
        for item in sorted(origins, key=lambda i: i.fingerprint):
            if item.fingerprint not in keys:
                self.order.append(item)
                keys.add(item.fingerprint)
        self.ordinal = {i.fingerprint: n for n, i in enumerate(self.order)}
        self.budget = {}
        self._paper_links = set()
        self._clock, self._cutoff = now, cutoff
        self._days = options["ordinary_days"]
        self._recent_queries = getattr(store, "recent_queries", None)
        signals, headlines, references = set(), [], []
        from sources.direction_signal_source import REGISTRY
        registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
        from .paper_history import investigate, watch_peers
        past = store.paper_history(now, registry) if hasattr(store, "paper_history") else {}
        leads = watch_peers(self.order, past, now, registry)
        terms, self.graph_history, self.cohorts = investigate(self.order, past, now, options["ordinary_days"], registry)
        self.past = past
        from .propagation import current_event_lead
        for signal in supporting:
            if current_event_lead(signal, reference_time=now, window_days=options["ordinary_days"]):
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
            domains = work_domains(item, registry)
            if any(d.startswith("direction:") for d in domains):
                reasons.append("tracked_direction")
            observed = terms.get(work) if item.evidence_type == EvidenceType.PRIMARY_PAPER else None
            if observed:
                reasons.append("recurring_term")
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
            if trial_lead(item):
                reasons.append("trial_lead")
            date = _evidence_datetime(item.published_at)
            if date and cutoff <= date <= now:
                reasons.append("current_publication")
            self.rows[item.fingerprint] = dict(revision=item.source_revision or source_signature(item),
                work_id=work, alias=alias, reasons=reasons, author_id="", domains=domains,
                outcome="identity_wait")
            row = self.rows[item.fingerprint]
            # Preserve the census and semantic context, but reserve scarce
            # byline, lookup and reading turns for actionable inputs.
            if (item.fingerprint in completed and not item.raw.get("event_recall_key")
                    and not item.raw.get("explicit_seed")
                    and completed[item.fingerprint] == source_signature(item)):
                row.update(outcome="already_screened", identity="not_checked_unchanged")
            if observed:
                row["observed_terms"] = observed
            if item.evidence_type == EvidenceType.PRIMARY_PAPER:
                lead = leads.get(item.fingerprint, {})
                if lead.get("prior") or lead.get("recalled_by"):
                    reasons.append("prior_technical_work")
                basis = [reason for reason in reasons if reason in ("trial_lead", "prior_technical_work")]
                if lead and ("comparison_lead" in reasons or "tracked_direction" in reasons or observed):
                    basis.append("specific_proposal")
                if basis or lead:
                    # Keep single proposals searchable even before any peer appears.
                    row["technical_watch"] = dict(**lead, basis=basis, revision=row["revision"])
            if any(self._prior(row, item, hint, domain)
                   for hint in roster_hints(item) for domain in self._tags(row)):
                reasons.append("prior_roster_lead")
        self._group_snapshots()

    @staticmethod
    def _tags(row):
        return [*row["domains"], *("term:" + term for term in row.get("observed_terms", ()))]

    def _prior(self, row, item, key, tag):
        # Different platform identifiers with an identical title are unsafe
        # evidence for a second work. Do not merge their identity receipts.
        works = self.history.get((key, tag), set()) | self.graph_history.get((key, tag), set())
        if not works:
            return set()
        title = hashlib.sha256(" ".join(item.title.casefold().split()).encode()).hexdigest()
        return {work for work in works if work != row["work_id"]
                and (self.past.get(work) or {}).get("title") != title}

    def _group_snapshots(self):
        """Share a scheduling slot only. No borrowed identity or mutable CAS state."""
        groups = {}
        for item in self.order:
            row = self.rows[item.fingerprint]
            if (row["outcome"] == "already_screened"
                    or item.evidence_type != EvidenceType.PRIMARY_PAPER or not item.authors
                    or row["work_id"] == item.fingerprint or item.raw.get("required_report_document")):
                continue
            key = (row["work_id"], item.title.strip(), item.summary.strip(), item.published_at,
                   str(item.raw.get("updated_at", "")), item.raw.get("origin_kind", "research_paper"))
            groups.setdefault(key, []).append(item)
        for items in groups.values():
            if len(items) < 2:
                continue
            longest = max((i.authors for i in items), key=len)
            if any(i.authors != longest[:len(i.authors)] for i in items):
                continue
            if len({keys["doi"] for i in items if (keys := _work_keys(i)).get("doi")}) > 1:
                continue
            def priority(i):
                try:
                    bound = bool(openalex_authorship(i))
                except (TypeError, AttributeError, ValueError):
                    bound = False
                return (not bound, bool(i.raw.get("rotation_revision")), -len(i.authors), i.fingerprint)
            representative = min(items, key=priority)
            target = self.rows[representative.fingerprint]
            for item in items:
                if item is representative:
                    continue
                row = self.rows[item.fingerprint]
                row.update(outcome="work_alias", identity="not_checked_alias",
                           representative=representative.fingerprint)
                target["reasons"] = sorted(set(target["reasons"]) | set(row["reasons"]))

    def _last(self, item):
        return self.visited.get((item.fingerprint, self.rows[item.fingerprint]["revision"]), "")

    def rank(self, items, *, verified=False):
        # Callers may pass a filtered, shuffled or concurrently assembled
        # subset. Recover our own source/domain/freshness tie-breaker.
        items = sorted((i for i in items if "representative" not in self.rows[i.fingerprint]
                        and self.rows[i.fingerprint]["outcome"] != "already_screened"),
                       key=lambda i: self.ordinal[i.fingerprint])
        def priority(item):
            row = self.rows[item.fingerprint]
            why = row["reasons"]
            history = row.get("prior_evidence", {})
            return ("current_event" not in why, "trial_lead" not in why, "primary_report" not in why,
                    "comparison_lead" not in why,
                    "specific_team_history" not in why, "team_continuity" not in why,
                    history.get("same_pair_works", 0) < 2, history.get("same_author_works", 0) < 2,
                    "known_institution" not in why,
                    "researcher_lead" not in why, "declared_project" not in why,
                    "current_publication" not in why, self._last(item))
        if verified:
            items = [i for i in items if self.rows[i.fingerprint]["outcome"] == "opportunity_wait"]
        waiting = sorted(items, key=lambda i: (self._last(i), not i.raw.get("rotation_revision", False)))
        # A popular channel must not exhaust identity requests. Each lane
        # nominates its next distinct work; signals are not technical votes.
        lanes = []
        for tag in ("current_event", "prior_technical_work", "specific_team_history", "team_continuity", "prior_roster_lead",
                    "tracked_direction", "named_project", "known_institution", "primary_report", "trial_lead",
                    "comparison_lead", "researcher_lead", "recurring_term"):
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
        concrete = why & {"comparison_lead", "trial_lead", "declared_project", "primary_report"}
        if "trial_lead" in concrete:
            concrete.discard("comparison_lead")  # one experiment, not two signals
        if ("current_event" in why or "trial_lead" in why or
                (concrete and why & {"team_continuity", "tracked_direction", "prior_roster_lead"}) or
                len(concrete) >= 2):
            return 0
        if ("primary_report" in why or "prior_roster_lead" in why or "prior_technical_work" in why or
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

    async def prepare_paper_links(self, stories, deadline):
        """An index lead can compete within the existing byline rotation only."""
        if stories is None or not any(i.evidence_type == EvidenceType.PRIMARY_PAPER for i in self.order):
            return
        try:
            works = await stories.index_works(deadline)
        except (ValueError, TypeError, RuntimeError, TimeoutError) as exc:
            self.budget["paper_link_error"] = type(exc).__name__
            return
        self._paper_links = {i.fingerprint for i in self.order
                             if i.evidence_type == EvidenceType.PRIMARY_PAPER
                             and _work_keys(i).get("arxiv") in works}
        self.budget["paper_link_leads"] = len(self._paper_links)

    def identity_plan(self, pending):
        # Rank once; do not count elastic overflow AGAIN against the
        # investigation reserve. A busy tier zero previously starved tier one.
        base = IDENTITY_BASE
        plan = list(pending[:base])
        reserve = 0
        for item in pending[base:]:
            tier = self.investigation_tier(item)
            if tier == 0 or report_preview(item):
                plan.append(item)
            elif tier == 1 and reserve < base:
                plan.append(item)
                reserve += 1
        # The pre-cache ranking includes graph hits and unsupported URLs.
        # Reserve a real quarter-turn *after* those have left the queue.
        # An item already guaranteed service must not fill a rotation turn.
        ordinary = [i for i in pending if self.investigation_tier(i) == 2 and not report_preview(i)]
        slots = min(len(ordinary), base // 4)
        if slots:
            ordinary_ids = {i.fingerprint for i in ordinary}
            protected = [i for i in plan if i.fingerprint not in ordinary_ids]
            existing = len(plan) - len(protected)
            turns = max(slots, existing)
            rotation = self._identity_rotation(ordinary, turns)
            # Mix early enough to survive a shortened clock/explicit cap.
            plan = list(_rotate([*protected, *rotation], rotation))
            self.budget.update(identity_rotation=len(rotation), identity_rotation_extra=turns - existing)
        self.budget.update(identity_base=base, identity_planned=len(plan), network_misses=len(pending),
                           identity_reserved_investigations=reserve,
                           identity_elastic=max(0, len(plan) - base - reserve))
        for item in plan:
            self.rows[item.fingerprint]["identity_planned"] = True
        return plan

    def _identity_rotation(self, ordinary, turns):
        """Rotate misses by publication cohort. Preserve an unfiltered turn in each."""
        pools = {key: [] for key in ("current", "revision", "backfill")}
        for item in ordinary:
            published = _evidence_datetime(item.published_at)
            updated = _evidence_datetime(item.raw.get("updated_at"))
            cohort = ("current" if published and self._cutoff <= published <= self._clock else
                      "revision" if item.source == "arxiv" and published and updated
                      and published < self._cutoff <= updated <= self._clock else "backfill")
            pools[cohort].append(item)
        order = {}
        for cohort, group in pools.items():
            waiting = sorted(group, key=lambda i: (self._last(i), not i.raw.get("rotation_revision", False),
                                                    self.ordinal[i.fingerprint]))
            # Give verified-looking link locators one turn beside the other
            # hints. An index alone never changes a query tier or admission.
            leads = {"paper_link": deque(i for i in waiting if i.fingerprint in self._paper_links)}
            for item in waiting:
                for lead in _identity_leads(item):
                    leads.setdefault(lead, deque()).append(item)
            # No quota for a title, venue or field. Alternate lead types
            # and keep ordinary papers eligible even without a textual cue.
            priority, seen = [], set()
            while any(leads.values()):
                for lane in leads.values():
                    if lane and (item := lane.popleft()).fingerprint not in seen:
                        seen.add(item.fingerprint)
                        priority.append(item)
            tail = [i for i in waiting if i.fingerprint not in seen]
            order[cohort] = deque(_rotate([*priority, *tail], tail))
        rotation = []
        while len(rotation) < turns and any(order.values()):
            for cohort, lane in order.items():
                if lane and len(rotation) < turns:
                    item = lane.popleft()
                    row = self.rows[item.fingerprint]
                    row.update(identity_rotation=cohort, identity_hints=list(_identity_leads(item)))
                    if item.fingerprint in self._paper_links:
                        row["identity_hints"].append("paper_link")
                    rotation.append(item)
        return rotation

    def supplement_plan(self, unresolved):
        """Use a small rotating base, with elastic service for corroborated leads."""
        def strong(item):
            why = set(self.rows[item.fingerprint]["reasons"])
            return bool(report_preview(item) or "trial_lead" in why or
                        (why & {"current_event", "tracked_direction", "prior_roster_lead"} and
                         why & {"declared_project", "comparison_lead", "primary_report"}))
        ranked = sorted((i for i in unresolved if i.authors and (
                            self.investigate(i) or self.rows[i.fingerprint].get("identity_hints"))),
                        key=lambda i: (not strong(i), self._last(i),
                                       self.rows[i.fingerprint].get("identity_rank", self.ordinal[i.fingerprint])))
        # Always serve high-priority work. Reserve a rotating lane even in a
        # busy week so eligible older claims are not permanently starved.
        ordinary = [i for i in ranked if not strong(i) and self.rows[i.fingerprint].get("identity_rotation")]
        reserve = [i for i in ranked if not strong(i) and not self.rows[i.fingerprint].get("identity_rotation")]
        plan = [i for i in ranked if strong(i)] + list(_rotate([*reserve, *ordinary], ordinary))[:IDENTITY_BASE // 3]
        self.budget.update(supplement_eligible=len(ranked), supplement_planned=len(plan),
                           supplement_priority=sum(map(strong, ranked)))
        for rank, item in enumerate(plan, 1):
            self.rows[item.fingerprint]["supplement_rank"] = rank
        return plan

    def opportunities(self, ranked, base):
        checked = self._network_plan(ranked, base, local_events=True)
        if self._recent_queries and len(checked) < len(ranked):
            recent = self._recent_queries(self._clock, self._days)
            if recent:
                checked = self._rotate_queries(ranked, checked, recent)
        for item in checked:
            self.rows[item.fingerprint]["query_planned"] = True
        self.budget.update(base=base, verified=len(ranked), preflight=len(checked))
        return checked

    def _rotate_queries(self, ranked, checked, recent):
        """Exchange like-for-like discretionary turns, preserving rank and every tier's quota."""
        planned = {i.fingerprint for i in checked}
        waiting = {1: deque(), 2: deque()}
        repeats = set()
        for item in ranked:
            tier = self.investigation_tier(item)
            if not tier:
                continue  # Current events and highest-priority investigations are protected.
            if visit_key(item) in recent:
                repeats.add(item.fingerprint)
            elif item.fingerprint not in planned:
                waiting[tier].append(item)
        displaced = set()
        for item in checked:
            if item.fingerprint not in repeats:
                continue
            lane = waiting[self.investigation_tier(item)]
            if lane:
                replacement = lane.popleft()
                displaced.add(item.fingerprint)
                self.rows[item.fingerprint]["query_rotation"] = "recently_completed"
                self.rows[replacement.fingerprint]["query_rotation"] = "new_or_incomplete"
                planned.add(replacement.fingerprint)
        self.budget.update(query_rotated=len(displaced), recent_discretionary=len(repeats & planned))
        return [i for i in ranked if i.fingerprint in planned and i.fingerprint not in displaced]

    def signals(self, item):
        if not receipt_current(item):
            return set()
        return {value["kind"] for value in item.raw["research_focus"]["basis"]}

    def research_order(self, items, decisions=None):
        """Share early reading turns. A large channel cannot own the whole prefix."""
        groups = {}
        for item in items:
            row = self.rows[item.fingerprint]
            kinds = self.signals(item)
            direct = kinds & WORK_SIGNALS
            # A lead suffices only for cheap qualification. An overflow
            # research visit requires positive evidence and technical interest.
            confirmed = decisions is not None and (
                decisions.get(item.fingerprint, ("",))[0] == "full_review"
                or report_preview(item))
            high = bool(row["outcome"] == "opportunity_wait" and confirmed
                        and (direct or "direction_resource_activity" in kinds))
            if decisions is not None:
                row["priority_research"] = high
            # A work with several signals gets exactly one turn. A cheap
            # comparison probe still needs a validated benefit before allocation.
            if "external_action" in kinds:
                lane = "external_action"
            elif direct - OBSERVED_SIGNALS:
                lane = "comparison"
            elif "direction_resource_activity" in kinds:
                lane = "direction"
            elif direct:
                lane = "attention"
            else:
                lane = "lead" if kinds else "probe"
            row["research_lane" if decisions is not None else "qualification_lane"] = lane
            lanes = groups.setdefault((not high, not confirmed), {})
            lanes.setdefault(lane, []).append((not bool(kinds & OBSERVED_SIGNALS),
                                               row["opportunity_rank"], item.fingerprint, item))
        result = []
        for tier in sorted(groups):
            lanes = groups[tier]
            queues = [deque(entry[-1] for entry in sorted(lanes[name], key=lambda e: e[:-1]))
                      for name in ("external_action", "comparison", "direction", "attention", "lead", "probe")
                      if name in lanes]
            while any(queues):
                result.extend(queue.popleft() for queue in queues if queue)
        return result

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

    def record_report_header(self, item, proof):
        # Only classify at selection. A later identity refresh must not
        # reinterpret a historic single-mechanism decision as a report.
        if (proof.get("provider") == "arxiv_byline" and proof.get("report_title_page") is True
                and (work := _work_keys(item).get("arxiv"))):
            from .paper_author_gate import _matches_html_url
            if _matches_html_url(item, work, proof.get("source_url", "")):
                mark_report_title_page(item)
                reasons = self.rows[item.fingerprint]["reasons"]
                if "primary_report" not in reasons:
                    reasons.append("primary_report")

    def record_identities(self, gate):
        from .paper_history import byline_index, investigation_topics
        for item in self.order:
            row = self.rows[item.fingerprint]
            if "representative" in row or row["outcome"] == "already_screened":
                continue
            proof = gate.result(item)
            attempts = getattr(gate, "supplements", {}).get(item.fingerprint)
            if attempts:
                row["identity_attempts"] = dict(attempts)
            row["identity"] = proof.get("basis") or proof.get("reason") or proof["status"]
            if proof["status"] != "verified":
                if proof["status"] != "not_executed":
                    row["outcome"] = "identity_retry"
                continue
            row["outcome"] = "opportunity_wait"
            self.record_report_header(item, proof)
            row["author_id"] = team_key(item, proof)
            row["identity_source"] = proof.get("source_url", "").split("?", 1)[0]
            members = list(team_proofs(item, proof))
            if roster := byline_index(item, members):
                row["byline_index"] = roster
            affiliations = list(dict.fromkeys(v for p in members for v in p.get("institutions", [])))
            row["institution_count"] = len(affiliations)
            row["bound_author_count"] = sum(bool(p.get("author")) for p in members)
            row["team_author_ids"] = sorted({p["author_id"] for p in members if p.get("author_id")})
            row["provider"] = proof.get("provider", "")
            if proof.get("binding") == "same_work_graph":
                row["identity_binding"] = proof["binding"]
            known = _known_institutions(affiliations)
            if known:
                row["reasons"].append("known_institution")
            # Group signatures are weaker than a stable graph ID: use them
            # only to allocate investigation, never to claim a person's history.
            row["collaboration_keys"] = sorted({k for p in members for k in collaboration_keys(item, p)})
            if row["collaboration_keys"]:
                row["roster_hints"] = sorted({h for p in members if p.get("author")
                                              for h in roster_hints(item, p["author"])})
            row["institutions"] = list(dict.fromkeys([*known, *affiliations]))[:4]
            keys = {row["author_id"], *row["team_author_ids"], *row["collaboration_keys"]} - {""}
            by_key = {key: set() for key in keys}
            matches = {}
            for tag in self._tags(row):
                matches[tag] = set()
                for key in keys:
                    earlier = self._prior(row, item, key, tag)
                    by_key[key].update(earlier)
                    matches[tag].update(earlier)
            prior = set().union(*matches.values())
            row["prior_direction_counts"] = {tag: len(works) for tag, works in matches.items()
                                             if works and tag.startswith("direction:")}
            row["prior_term_counts"] = {tag[5:]: len(works) for tag, works in matches.items()
                                         if works and tag.startswith("term:")}
            specific = bool(row["prior_direction_counts"] or row["prior_term_counts"])
            row["prior_work_count"] = len(prior)
            if prior:
                row["reasons"].append("team_continuity")
                if specific:
                    row["reasons"].append("specific_team_history")
                dates = {w: self.past[w]["date"] for w in prior if self.past.get(w)}
                row["prior_works"] = sorted(prior, key=lambda w: (dates.get(w, ""), w), reverse=True)[:3]
                row["prior_evidence"] = {
                    "dated_works": len(dates),
                    "first_publication": min(dates.values(), default=None),
                    "last_publication": max(dates.values(), default=None),
                    # Counts across different people or pairs cannot be added
                    # to imply one long-running collaboration.
                    "same_author_works": max((len(by_key[k]) for k in row["team_author_ids"]), default=0),
                    "same_pair_works": max((len(by_key[k]) for k in row["collaboration_keys"]), default=0)}
            row["team_basis"] = (
                "same_direction_prior_works" if row["prior_direction_counts"] else
                "same_term_prior_works" if row["prior_term_counts"] else
                "same_domain_prior_works" if prior else
                "registered_institution_on_work" if "known_institution" in row["reasons"] else
                "verified_byline_no_track_record")
        self.cohorts["investigation_topics"] = investigation_topics(self.rows.values())
        waiting = [i for i in self.order if self.rows[i.fingerprint]["outcome"] == "identity_wait"]
        attempts = [r["identity_attempts"] for r in self.rows.values() if r.get("identity_attempts")]
        self.budget.update(supplement_recovered=sum("verified" in a.values() for a in attempts),
                           supplement_results=dict(Counter(provider + ":" + status for a in attempts
                               for provider, status in a.items() if provider != "html")))
        self.budget.update(identity_priority_wait=sum(self.investigate(i) for i in waiting),
                           graph_reused=sum(r.get("identity_binding") == "same_work_graph" for r in self.rows.values()),
                           identity_top_wait=sum(self.investigation_tier(i) == 0 for i in waiting))

    def finish(self, checked, decisions, selected, stats):
        chosen = {item.fingerprint for item in selected}
        queries = Counter()
        for item in checked:
            row = self.rows[item.fingerprint]
            decision = decisions.get(item.fingerprint, ("", ""))[0]
            receipt = item.raw["research_focus"] if receipt_current(item) else {}
            row["qualification"] = decision
            row["local_assessment"] = receipt.get("decision", "pending")
            row["signals"] = [basis["kind"] for basis in receipt.get("basis", [])]
            row["opportunity_sources"] = {
                "work_observation": bool(set(row["signals"]) & OBSERVED_SIGNALS),
                "author_comparison": any(k.startswith("author_reported_") for k in row["signals"]),
                "direction": "direction_resource_activity" in row["signals"],
            }
            row["preflight_status"] = receipt.get("preflight_status", {})
            if row.get("query_planned"):
                queries["planned"] += 1
                if receipt and (visit := query_visit(item, self._clock, self._days)):
                    row["query_visit"] = visit
                    queries["completed" if visit["complete"] else "incomplete"] += 1
                    checkpoint = item.raw["work_search_checkpoint"]
                    if visit["complete"] or row["preflight_status"].get("community_preflight") is None:
                        row["secondary_reads"] = checkpoint.get("page_audit", {})
                        search = checkpoint["receipts"].get("tavily_social_web")
                        if isinstance(search, dict) and search.get("status") == "completed":
                            queries["web_completed"] += 1
                            if search.get("result_count"):
                                queries["web_with_leads"] += 1
                            if row["secondary_reads"].get("verified_work_visibility"):
                                queries["web_with_verified_visibility"] += 1
                else:
                    queries["unconfirmed"] += 1
            if receipt.get("read_event_leads"):
                row["read_event_leads"] = receipt["read_event_leads"]
            # Historical selection ledger, never a source for technical
            # assertions, report URLs or weekly publication eligibility.
            from .momentum import METRICS
            row["attention_at_selection"] = [
                {"kind": basis["kind"], "metrics": {
                    key: value for key, value in basis.get("metrics", {}).items()
                    if key in METRICS and type(value) in (int, float) and value >= 0}}
                for basis in receipt.get("basis", []) if basis["kind"] in {
                    "measured_attention", "paper_platform_attention", "repository_interest"}]
            row.setdefault("secondary_reads", {})
            row["research_basis"] = {"team": row.get("team_basis"), "opportunity": row["signals"],
                                     "technical_screen": decision or "unknown"}
            if item.fingerprint in chosen:
                row["outcome"] = "selected"
            elif decision == "screen_out" and not report_preview(item):
                row["outcome"] = "screen_out"
            elif (receipt.get("decision") == "watch" and
                  (decision or (row.get("query_planned") and "comparison_lead" not in row["reasons"]))):
                row["outcome"] = "watch"
            else:
                # A local miss cannot consume a future external lookup turn.
                row["outcome"] = "opportunity_wait"
        trials = [r for r in self.rows.values() if "trial_lead" in r["reasons"] and "representative" not in r]
        stats["work_census"] = {
            "technical_watch_pending_identity": sum(bool(row.get("technical_watch", {}).get("basis"))
                and row["outcome"] in {"identity_wait", "identity_retry"} for row in self.rows.values()),
            "sampled_paper_terms": self.cohorts,
            "trial_funnel": {"total": len(trials), "verified": sum(bool(r.get("team_basis")) for r in trials),
                "observed_attention": sum(r.get("opportunity_sources", {}).get("work_observation", False)
                                          for r in trials),
                "comparison_only": sum(bool(r.get("signals")) and all(k.startswith("author_reported_")
                                       for k in r["signals"]) for r in trials),
                "answered": sum(bool(r.get("qualification")) for r in trials),
                "outcomes": dict(Counter(r["outcome"] for r in trials))},
            "allocation": self.budget,
            "work_queries": dict(queries),
            "total": len(self.rows), "distinct_work_ids": len({r["work_id"] for r in self.rows.values()}),
            "secondary_reads": dict(sum((Counter(row.get("secondary_reads", {}))
                                         for row in self.rows.values()), Counter())),
            "team_basis": dict(Counter(r["team_basis"] for r in self.rows.values() if r.get("team_basis"))),
            "multiple_bound_authors": sum(r.get("bound_author_count", 0) > 1 for r in self.rows.values()),
            "outcomes": dict(Counter(r["outcome"] for r in self.rows.values())),
            "signals": dict(Counter(s for r in self.rows.values() for s in r.get("signals", ()))),
            "priority_reasons": dict(Counter(s for r in self.rows.values() for s in r["reasons"])),
        }
