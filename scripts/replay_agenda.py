"""Offline counterfactual: frozen batches + as-of identity cache, no provider calls."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def delivery_changes(db, delivery_key):
    """Recheck actual delivered snapshots; a changed signature is not an event."""
    from paradigms.models import candidate_from_dict
    from paradigms.report_paper_history import adds_weekly_event
    changes = {}
    for key, payload, delivered_at in db.execute(
            "SELECT paradigm_key,payload_json,delivered_at FROM report_deliveries WHERE delivery_key=?",
            (delivery_key,)):
        history = [candidate_from_dict(json.loads(row[0])) for row in db.execute(
            "SELECT payload_json FROM report_deliveries WHERE paradigm_key=? AND delivered_at<?",
            (key, delivered_at))]
        value = candidate_from_dict(json.loads(payload))
        changes[key] = ("first_delivery" if not history else "new_event" if adds_weekly_event(value, history)
                        else "no_new_event")
    return changes


def check_selection(scope, reviews, rows, issues, stages):
    if set(rows) != set(reviews):
        issues["review_census_mismatch"] += 1
    if scope != {k for k, r in reviews.items() if r["outcome"] == "selected"}:
        issues["review_scope_mismatch"] += 1
    for key in scope:
        review = reviews.get(key, {})
        if not review.get("team_basis") or not review.get("signals"):
            issues["missing_selection_basis"] += 1
        if key in rows and review.get("revision") != rows[key]["revision"]:
            stages["post_date_link" if review.get("post_date_revision") == rows[key]["revision"]
                   else "unlinked_revision"] += 1


def historical_contract(db, campaign, delivery_key, past, reviews, rows):
    """Reconcile actual queues and replay the current gate on historical deliveries.

    A private in-memory store sees only strictly earlier deliveries, never
    today's last_reported_signature. A legacy duplicate is a historical finding;
    letting it through *again* is a regression.
    """
    from contextlib import closing, nullcontext
    from types import SimpleNamespace
    from database.paradigm_store import ParadigmStore
    from paradigms.models import assess_candidate_freshness, candidate_from_dict
    from runtime_clock import research_now, research_days
    issues, stages, decisions = Counter(), Counter(), Counter()
    scope = set(past.get("origin_scope", ()))
    origins, completed = set(), set()
    attempts = {(kind, key, version): result for kind, key, version, result in db.execute(
        "SELECT kind,object_key,input_revision,outcome FROM research_attempts "
        "WHERE campaign_id=? ORDER BY attempt_id", (campaign,))}
    pending, holds = Counter(), Counter()
    reasons = past.get("research_service", {}).get("deep_deferrals", {})
    for kind, key, status, version in db.execute(
            "SELECT kind, object_key, status, input_revision FROM campaign_work WHERE campaign_id=?", (campaign,)):
        stages[kind + "_" + status] += 1
        if status == "pending":
            pending[kind + ":" + attempts.get((kind, key, version), "no_matching_attempt")] += 1
            if kind == "deep":
                holds[reasons.get(key, "not_recorded")] += 1
        if kind == "origin":
            origins.add(key)
        elif status == "completed" and kind in {"deep", "refresh"}:
            completed.add(key)
    if "origin_scope" in past and origins != scope.union(past.get("origin_dependency_scope", ())):
        issues["scope_queue_mismatch"] += 1
    if reviews or past.get("work_census"):
        check_selection(scope, reviews, rows, issues, stages)
    novelty = delivery_changes(db, delivery_key)
    if past.get("published_route_count", len(novelty)) != len(novelty):
        issues["delivery_count_mismatch"] += 1
    with closing(sqlite3.connect(":memory:")) as scratch:
        scratch.execute("CREATE TABLE paradigms (paradigm_key TEXT PRIMARY KEY,last_reported_signature TEXT)")
        scratch.execute("CREATE TABLE radar_meta (key TEXT PRIMARY KEY,value TEXT)")
        scratch.execute("CREATE TABLE report_deliveries (paradigm_key TEXT,payload_json TEXT)")
        view = SimpleNamespace(_connect=lambda: nullcontext(scratch))
        for key, raw, stamp in db.execute(
                "SELECT paradigm_key,payload_json,delivered_at FROM report_deliveries WHERE delivery_key=?",
                (delivery_key,)):
            value = candidate_from_dict(json.loads(raw))
            if value.key != key or key not in completed:
                issues["delivery_without_completed_route"] += 1
            fresh = assess_candidate_freshness(value, reference_time=research_now(), window_days=research_days())
            decisions[fresh["classification"]] += 1
            if fresh["decision"] != "include":
                issues["historical_freshness_gap"] += 1
            value.freshness_assessment = fresh
            for signature, payload in db.execute(
                    "SELECT report_signature,payload_json FROM report_deliveries WHERE paradigm_key=? "
                    "AND delivered_at<? ORDER BY delivered_at,id", (key, stamp)):
                scratch.execute("INSERT OR REPLACE INTO paradigms VALUES (?,?)", (key, signature))
                scratch.execute("INSERT INTO report_deliveries VALUES (?,?)", (key, payload))
            admitted = bool(ParadigmStore.prepare_report(view, [value]))
            decisions[novelty[key] + ("_allowed" if admitted else "_blocked")] += 1
            if (novelty[key] == "no_new_event" and admitted) or (novelty[key] == "first_delivery" and not admitted):
                issues["novelty_mismatch"] += 1
            scratch.execute("INSERT OR REPLACE INTO paradigms VALUES (?,?)", (key, value.report_signature))
            scratch.execute("INSERT INTO report_deliveries VALUES (?,?)", (key, raw))
            if ParadigmStore.prepare_report(view, [value]):
                issues["duplicate_on_retry"] += 1
    saved = db.execute("SELECT report_content FROM report_outbox WHERE delivery_key=? AND status='delivered'",
                       (delivery_key,)).fetchone()
    body = (saved[0] or "").encode("utf-8") if saved else b""
    return {"review_rows": len(reviews), "queues": stages, "pending": pending, "deep_deferrals": holds,
            "report_bytes": len(body), "report_sha256": hashlib.sha256(body).hexdigest() if body else None,
            "delivery_checks": decisions, "issues": issues}


def _matches_text(query, texts):
    if not query or not query.strip():
        return False
    import re
    def normalize(text):
        return re.sub(r"[-_/\s]+", " ", text.casefold()).strip()
    needle = normalize(query)
    return bool(needle and any(needle in normalize(text) for text in texts if isinstance(text, str)))


def matches_investigation(item, row, query):
    """Look up a technical question first, independently of team prestige or selection."""
    return _matches_text(query, (item.url, item.title, item.summary, *row.get("domains", ()),
                                 *row.get("observed_terms", ())))


def observed_trial_review(item, row, receipt):
    """Keep this campaign's actual identity decision fixed, not a future cache hit."""
    from paradigms.models import assess_candidate_freshness
    from paradigms.research_focus import assess, probe
    from runtime_clock import research_now, research_days
    if (not receipt or not receipt.get("team_basis") or receipt.get("revision") != row["revision"]
            or receipt.get("work_id") != row["work_id"] or "representative" in row):
        return None
    if "trial_lead" not in row["reasons"]:
        return None
    snapshot = probe(item)
    focus = assess(snapshot)
    freshness = assess_candidate_freshness(snapshot, reference_time=research_now(), window_days=research_days())
    return {"basis": "observed_identity_same_revision", "local_focus": focus["decision"],
            "primary_only_freshness": freshness["decision"], "model_outcome": "not_simulated"}


def review_funnel(agenda, receipts):
    """A new rule's cohort vs. what was actually checked on those same revisions."""
    cohort = [(key, row) for key, row in agenda.rows.items() if "trial_lead" in row["reasons"]
              and "representative" not in row]
    history = [r for key, row in cohort if (r := receipts.get(key))
               and row["revision"] == r.get("revision") and row["work_id"] == r.get("work_id")]
    return {"total": len(cohort), "missing_or_changed": len(cohort) - len(history),
            "observed_verified": sum(bool(r.get("team_basis")) for r in history),
            "observed_answered": sum(bool(r.get("qualification")) for r in history),
            "observed_outcomes": dict(Counter(r["outcome"] for r in history)),
            "simulated_first_visit_planned": sum(bool(r.get("identity_planned")) for _, r in cohort),
            "simulated_verified": sum(bool(r.get("team_basis")) for _, r in cohort)}


def graph_handoff(item, gate):
    """Synthetic URL transitions on copies only; neither fetch nor pretend to read a document."""
    from paradigms.paper_author_gate import presentation_proof
    from paradigms.research_focus import probe
    version = item.raw["arxiv_id"]
    work, edition = version.rsplit("v", 1)
    for kind in ("html", "pdf"):
        candidate = probe(item)
        view = candidate.evidence[0]
        view.raw["document_source_url"] = f"https://arxiv.org/{kind}/{version}"
        if gate.result(view, prefetched={}).get("binding") != "same_work_graph":
            return False
        gate.project(candidate)
        if not gate.route_ready(candidate) or not presentation_proof(view):
            return False
        view.raw["document_source_url"] = f"https://arxiv.org/{kind}/{work}v{int(edition)+1}"
        if presentation_proof(view) or gate.result(view, prefetched={}).get("binding") == "same_work_graph":
            return False
    return True


def selection_contract(origins, reviews, rendered, gate, stats, *, observations=None):
    """Check ALL snapshots, not just named works or the trial-lead subset."""
    from paradigms.analyzer import _origin_page_issue
    from paradigms.research_focus import receipt_current
    issues, counts, by_source, unresolved, trace = Counter(), Counter(), {}, Counter(), []
    linked = Counter()
    keys = {item.fingerprint for item in origins}
    if len(keys) != len(origins) or keys != set(reviews):
        issues["census_mismatch"] += 1
    if not set(rendered) <= keys:
        issues["foreign_prompt"] += 1
    for item in origins:
        key = item.fingerprint
        row = reviews.get(key, {})
        alias = row.get("representative")
        if alias:
            owner = reviews.get(alias, {})
            if (not owner or owner.get("representative") or owner.get("work_id") != row.get("work_id")):
                issues["invalid_alias"] += 1
        reused = row.get("outcome") == "already_screened"
        verified = not reused and not alias and gate.result(item)["status"] == "verified"
        if reused and (row.get("query_planned") or key in rendered):
            issues["repeated_completed_input"] += 1
        checked = row.get("local_assessment") in {"research", "watch"} and receipt_current(item)
        positive = bool(checked and row.get("signals"))
        if verified and (not row.get("team_basis") or not checked):
            issues["missing_team_or_local_review"] += 1
        if key in rendered and (not verified or not checked or
                                not (positive or "comparison_lead" in row["reasons"])):
            issues["unqualified_prompt"] += 1
        if positive and key not in rendered and not _origin_page_issue(item):
            issues["missing_positive_prompt"] += 1
        if row.get("outcome") == "selected" and not (verified and positive):
            issues["unqualified_selection"] += 1
        stage = ("already_screened" if reused else "alias" if alias else "identity_unresolved" if not verified else
                 "local_pending" if not checked else
                 "positive_prompt" if positive and key in rendered else
                 "positive_not_rendered" if positive else
                 "comparison_probe" if key in rendered else "no_local_signal")
        counts[stage] += 1
        if observations is not None:
            observations.append(dict(work_id=row.get("work_id"), fingerprint=key,
                source=item.source, stage=stage, identity=("header_not_archived" if row.get("identity") == "LookupError"
                                                        else row.get("identity")),
                query_planned=bool(row.get("query_planned")), signals=sorted(row.get("signals", []))))
        if row.get("identity_binding") == "same_work_graph":
            linked[stage] += 1
            if not graph_handoff(item, gate):
                issues["graph_document_binding"] += 1
        if stage == "identity_unresolved":
            reason = row.get("identity", "unknown")
            unresolved["header_not_archived" if reason == "LookupError" else reason] += 1
        by_source.setdefault(item.source, Counter())[stage] += 1
        trace.append((key, alias, row.get("identity_rank"), row.get("team_basis"),
                      row.get("opportunity_rank"), bool(row.get("query_planned")),
                      sorted(row.get("signals", [])), stage, rendered.get(key),
                      row.get("observed_terms"), row.get("prior_term_counts"), row.get("prior_evidence")))
    if stats["research_focus"]["input_count"] != len(keys) - counts["alias"] - counts["already_screened"] - counts["identity_unresolved"]:
        issues["local_input_mismatch"] += 1
    return {"stages": counts, "by_source": by_source, "identity_gaps": unresolved, "issues": issues,
            "graph_reuse_outcomes": linked,
            "sampled_paper_terms": stats["work_census"]["sampled_paper_terms"],
            "team_basis": stats["work_census"]["team_basis"],
            "priority_reasons": stats["work_census"]["priority_reasons"],
            "history_checks": {
                "repeat_author": sum(r.get("prior_evidence", {}).get("same_author_works", 0) >= 2
                                     for r in reviews.values()),
                "repeat_pair": sum(r.get("prior_evidence", {}).get("same_pair_works", 0) >= 2
                                   for r in reviews.values()),
                "planned_for_team": sum(bool(r.get("query_planned")) and "team_continuity" in r["reasons"]
                                        for r in reviews.values())},
            "positive_signals": Counter(kind for row in reviews.values() for kind in set(row.get("signals", []))),
            "allocation": stats["work_census"]["allocation"],
            "trace_sha256": hashlib.sha256(json.dumps(sorted(trace), sort_keys=True).encode()).hexdigest()}


def archived_trials(directory, counters):
    """Replay only exact as-of requests. A missing page is never a live fallback."""
    import httpx
    from sources.repository_trial_source import LIMIT, RepositoryTrialReader, checked

    def respond(request):
        suffix = ".json" if request.url.host == "api.github.com" else ".md"
        path = directory / (hashlib.sha256(str(request.url).encode()).hexdigest() + suffix)
        if not path.is_file() or path.is_symlink():
            raise LookupError("repository_page_not_archived")
        with path.open("rb") as stream:
            return httpx.Response(200, content=stream.read(LIMIT + 1))

    reader = RepositoryTrialReader(httpx.MockTransport(respond))

    async def prepare(candidate, deadline):
        origin = candidate.evidence[0]
        await reader.attach(origin, deadline)
        if result := checked(origin):
            counters[result["status"]] += 1

    return prepare


def archived_stories(directory):
    """Responses only. Never fall through to a live provider on a missing file."""
    import httpx
    from sources.hn_paper_source import PaperStories

    def respond(request):
        path = directory / (hashlib.sha256(str(request.url).encode()).hexdigest() + ".json")
        if path.is_symlink() or not path.is_file():
            return httpx.Response(404)
        with path.open("rb") as stream:
            return httpx.Response(200, content=stream.read(10_000_001))

    return PaperStories(transport=httpx.MockTransport(respond))


def archived_github(origin):
    """Only a completed same-window, same-version response with its original IDs."""
    import config
    from unittest.mock import patch
    from database.origin_state import source_signature
    from paradigms.models import technical_evidence_from_dict, EvidenceType
    from paradigms.search_receipts import search_signature
    from runtime_clock import research_now, research_days
    from sources.work_evidence_cache import CHECKPOINT, work_probe
    checkpoint = origin.raw.get(CHECKPOINT, {})
    focus = origin.raw.get("research_focus", {})
    receipt = checkpoint.get("receipts", {}).get("github", {})
    if (checkpoint.get("version") != 1 or receipt.get("status") != "completed"
            or focus.get("reference_time") != research_now().isoformat()
            or focus.get("window_days") != research_days()
            or focus.get("source_revision") != source_signature(origin)):
        return None
    # The offline environment has no secrets. Only the original enabled
    # boolean participates in the provider signature. No client is created.
    with patch.object(config, "GITHUB_TOKEN", True):
        expected = search_signature(work_probe(origin), "github")
    if receipt.get("input_signature") != expected:
        return None
    rows = [technical_evidence_from_dict(raw) for raw in checkpoint.get("evidence", [])
            if raw.get("source") == "github"]
    ids = {item.fingerprint for item in rows}
    if (len(ids) != len(rows) or len(rows) != receipt.get("result_count")
            or sorted(ids) != sorted(receipt.get("evidence_fingerprints", []))
            or any(item.evidence_type != EvidenceType.IMPLEMENTATION for item in rows)):
        return None
    return rows


async def replay_reading(batch, gate, options, store, *, verify=False, observations=None, repository_pages=None,
                         paper_stories=None, use_github=False):
    """Re-run production selection on frozen evidence; stop before the SUB client.

    Do not simulate a verdict, trust a later model cache or fetch missing evidence.
    A rendered request is not proof of a response, full-text work or publication.
    """
    import copy
    from types import SimpleNamespace
    from unittest.mock import patch
    import config
    from agents.paradigm_orchestrator import ParadigmOrchestrator
    from paradigms.analyzer import ParadigmAnalyzer
    from paradigms.enrichment import EvidenceEnricher
    from paradigms.models import assess_candidate_freshness
    from paradigms.research_focus import probe
    from runtime_clock import research_now, research_days

    rendered = {}

    class Preview(ParadigmAnalyzer):
        def _get_client(self):
            raise AssertionError("offline replay cannot create clients")

        async def _screen_uncached_origin_batch(self, evidence, **kwargs):
            if evidence:
                prompt = self.eligibility_prompt(evidence)
                for item in evidence:
                    marker = json.dumps(item.fingerprint, ensure_ascii=False)
                    if marker not in prompt or item.fingerprint in rendered:
                        raise AssertionError("missing or duplicate identity in SUB preview")
                    rendered[item.fingerprint] = len(rendered) + 1
            return {}

    async def frozen(*args, **kwargs):
        pass

    # No acquisition capabilities: only the immutable identity results and
    # the previously downloaded supporting evidence enter the assessment.
    readonly = SimpleNamespace(check=frozen, admits=gate.admits, result=gate.result,
        requests=gate.requests, request_limit=gate.request_limit, supplements=gate.supplements)
    process = ParadigmOrchestrator.__new__(ParadigmOrchestrator)
    process.store = store
    process.high_signal_discovery_lookback_days = options["days"]
    process.ordinary_discovery_lookback_days = options["ordinary_days"]
    process.paper_author_gate = readonly
    process.enricher = SimpleNamespace(_attach_support=EvidenceEnricher._attach_support)
    trials = Counter()
    if paper_stories is not None:
        process.enricher.paper_stories = archived_stories(paper_stories)
    github = Counter()
    if repository_pages is not None or use_github:
        trial = archived_trials(repository_pages, trials) if repository_pages is not None else None
        async def prepare(candidate, deadline):
            if use_github:
                rows = archived_github(candidate.evidence[0])
                if rows is not None:
                    github["matched"] += 1
                    github["repositories"] += len(rows)
                    existing = {item.fingerprint for item in candidate.evidence}
                    candidate.evidence.extend(item for item in rows if item.fingerprint not in existing)
                else:
                    github["unavailable"] += 1
            if trial:
                await trial(candidate, deadline)
        process.enricher.preflight_community = prepare
    process.analyzer = Preview(enable_batch_prefilter=True, paper_author_gate=readonly)
    stats = {}
    origins = copy.deepcopy(batch.origins)
    with patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", True), patch.object(
            config, "PARADIGM_DIRECTION_SIGNALS_ENABLED", False):
        await process._select_origin_scope(origins, time.monotonic()+120, stats, supporting=batch.supporting)
    rows = []
    for item in origins:
        key = item.fingerprint
        row = process._review_rows[key]
        if "trial_lead" not in row["reasons"] or "representative" in row:
            continue
        freshness = assess_candidate_freshness(probe(item), reference_time=research_now(),
                                               window_days=research_days())
        signals = row.get("signals", [])
        rows.append({"fingerprint": key, "title": item.title[:160], "identity": row.get("identity"),
                     "signals": signals, "non_trial_signals": [k for k in signals if not k.startswith("author_reported_")],
                     "reading_position": rendered.get(key), "primary_only_freshness": freshness["decision"],
                     "blocked_at": None if key in rendered else (
                         "already_screened" if row["outcome"] == "already_screened" else
                         "identity" if not gate.admits(item) else "opportunity" if not signals else "screen_input")})
    result = {"scope": "frozen_support_no_live_search_no_verdict_no_cache", "entries": rows,
            "rendered": sum(bool(r["reading_position"]) for r in rows),
            "all_rendered": len(rendered), "model_calls": 0}
    if verify:
        result["contract"] = selection_contract(origins, process._review_rows, rendered, gate, stats,
                                                observations=observations)
        if repository_pages is not None:
            result["contract"]["repository_trials"] = trials
        if paper_stories is not None:
            result["contract"]["hn_paper_links"] = stats.get("hn_paper_links", {})
        if use_github:
            result["contract"]["archived_github"] = github
        if use_github or paper_stories is not None:
            result["contract"]["native_signals"] = sorted(
                (item.fingerprint, basis["kind"]) for item in origins
                if process._review_rows[item.fingerprint].get("signals")
                for basis in item.raw.get("research_focus", {}).get("basis", ())
                if basis.get("association") == "reciprocal_code_reference"
                or basis.get("kind") == "multiple_public_posts")
    return result


def outcomes(db, campaign, delivery_key, past, term):
    """Historical evidence, NOT predictions of alternate model outputs."""
    from paradigms.models import candidate_from_dict, ORIGIN_EVIDENCE_TYPES, primary_material_url
    from paradigms.evidence_association import countable_evidence, supported_origins
    from paradigms.mechanism_links import active_axes, shared_forms, AXES
    from paradigms.mechanism_evolution import comparison_for_editor
    from paradigms.mechanism_history import changed_answers, records
    if not term:
        return {}
    reviewed_keys = {r.get("route_key") for r in observed_direction_reviews(db, campaign, term)}
    snapshots, status_by_key = {}, {}
    for key, kind, status, payload in db.execute(
            "SELECT object_key,kind,status,payload_json FROM campaign_work WHERE campaign_id=? "
            "AND kind IN ('deep','refresh') AND reason!='superseded_by_completed_deep' "
            "ORDER BY CASE WHEN kind='refresh' THEN 0 ELSE 1 END", (campaign,)):
        if not payload:
            continue
        snapshots[key] = candidate_from_dict(json.loads(payload))
        status_by_key[key] = {"stage":kind, "status":status,
            "editor_excluded":key in (past.get("publication_excluded") or {}), "delivered":False}
    for key, payload in db.execute(
            "SELECT paradigm_key,payload_json FROM report_deliveries WHERE delivery_key=?", (delivery_key,)):
        if delivery_key:
            snapshots[key] = candidate_from_dict(json.loads(payload))
            status_by_key.setdefault(key, {})["delivered"] = True
    routes = {}
    reviews = {row["key"]: row for row in records(db, campaign=campaign) if row["kind"] != "origin"}
    prior = {}
    if reviews:
        before = datetime.fromisoformat(next(iter(reviews.values()))["reference_time"])
        prior = {row["key"]: row for row in records(db, before=before)
                 if row["kind"] != "origin" and row["key"] in reviews}
    hints = {key: active_axes(value) for key, value in snapshots.items()}
    forms = {key: shared_forms(value) for key, value in snapshots.items()}
    for key, value in snapshots.items():
        sources = [i for i in value.evidence if i.evidence_type in ORIGIN_EVIDENCE_TYPES
                   and countable_evidence(value, i)]
        links = [link for link in value.mechanism_questions if isinstance(link, dict)
                 and any(i.fingerprint == link.get("fingerprint") and i.source_revision == link.get("revision")
                         for i in sources)]
        if key not in reviewed_keys and not _matches_text(term, (key, value.name, value.route_family, value.problem_shift, value.mechanism,
                                    *(link.get("prior_url") for link in links),
                                    *(part for axes in hints[key] | forms[key] for part in axes),
                                    *(part for i in sources for part in (i.title, i.url, i.summary)))):
            continue
        # A frozen pending research task is not the final model judgment.
        confirmed = supported_origins(value) if value.mechanism_origin_support else []
        urls = [url for item in confirmed if (url := primary_material_url(item))]
        adjacent = []
        if forms[key]:
            for other, terms in sorted(forms.items()):
                if other == key or forms[key] & terms:
                    continue
                differences = {k for axes in forms[key] for peer in terms if axes[0] == peer[0]
                               for k, a, b in zip(AXES, axes, peer) if a != b}
                if len(differences) == 1:
                    adjacent.append({"key": other, "name": snapshots[other].name,
                                     "check_difference": next(iter(differences))})
        routes[key] = {**status_by_key[key], "name": value.name,
                       "snapshot": "delivery" if status_by_key[key]["delivered"] else "research_input",
                       "prior_questions": links,
                       "technical_review": reviews.get(key, {}).get("decision"),
                       "changed_answers": changed_answers(prior.get(key), reviews[key]) if key in reviews else {},
                       "supported_materials": urls,
                       "comparison": comparison_for_editor(value, set(urls)),
                       "other_branches_to_check": adjacent}
    return routes


def observed_hypotheses(db, campaign, term):
    """Screened observation only, including a campaign with no deep research."""
    if not term:
        return []
    from paradigms.mechanism_history import follow_up_questions, records
    result = []
    for row in records(db, campaign=campaign):
        if row["kind"] != "origin" or row["decision"] != "observe":
            continue
        for source in row["sources"]:
            links = [link for link in row.get("prior_questions", []) if isinstance(link, dict)
                     and link.get("fingerprint") == source["fingerprint"]
                     and link.get("revision") == source["revision"] and link.get("axes") == source["axes"]]
            if not source["axes"] or not _matches_text(term, (
                    source["url"], source["work"], *source["axes"].values(),
                    *source.get("functional_axes", {}).values(),
                    *(link.get("prior_url") for link in links))):
                continue
            result.append(dict(source=source["url"], axes=source["axes"], child=row["child"],
                               functional_axes=source.get("functional_axes", {}),
                               stage="screening", decision=row["decision"], prior_questions=links,
                               unresolved=sorted(k for k, v in row["answers"].items() if v in ("unknown", "partial")),
                               questions=follow_up_questions(row["answers"])))
    return result


def observed_direction_reviews(db, campaign, term):
    """Return only frozen pair decisions, including checks that yielded no route."""
    if not term:
        return []
    from paradigms.direction_review import replay_reviews
    entries = list(replay_reviews(db, campaign))
    if not entries:
        return []
    # A title phrase used for early triage may differ from SUB's mechanism
    # wording. Link only prior watch records for the exact material version.
    terms = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_reviews'").fetchone():
        for fp, revision, raw in db.execute("""SELECT w.fingerprint,w.revision,w.receipt
                FROM work_reviews w JOIN research_campaigns c ON c.campaign_id=w.campaign
                JOIN research_campaigns target ON target.campaign_id=?
                WHERE (c.campaign_id=target.campaign_id OR (c.status='delivered'
                  AND julianday(c.updated_at)<julianday(target.reference_time)))
                  AND json_extract(w.receipt,'$.technical_watch.revision')=w.revision""", (campaign,)):
            terms[fp,revision] = json.loads(raw)["technical_watch"].get("terms", [])
    return [entry for entry in entries
            if _matches_text(term, (entry["object"], entry["operation"], entry.get("route_key"),
                *(text for source in entry["sources"] for text in (
                    source["url"], source["work"], *source["axes"].values(),
                    *terms.get((source["fingerprint"], source["revision"]), ()),
                    *source.get("functional_axes", {}).values()))))]


def momentum_audit(batch, agenda, ranked, queries, base, versions):
    """Separate sealed query observations from today's counterfactual read plan.

    Scrubbed index metadata can measure routing efficiency only. It cannot
    tell us what was on a page or what a different search would have returned.
    """
    from database.origin_state import source_signature
    from paradigms.models import technical_evidence_from_dict
    from paradigms.research_focus import probe
    from runtime_clock import research_now, research_days
    from sources.secondary_page_source import SECONDARY_READ_LIMIT, SecondaryPageReader
    from sources.work_evidence_cache import CHECKPOINT

    prior = agenda._network_plan(ranked, base, local_events=True)
    tier = agenda.investigation_tier
    old = {i.fingerprint for i in prior}
    new = {i.fingerprint for i in queries}
    if (len(new) != len(queries) or Counter(map(tier, prior)) != Counter(map(tier, queries))
            or any(not tier(i) and i.fingerprint not in new for i in prior)):
        raise AssertionError("work query budget or protected set changed")
    for key, group in (("without_rotation", prior), ("with_rotation", queries)):
        versions[key].update((item.fingerprint, source_signature(item)) for item in group)
    counts, skips, providers, seen = Counter(), Counter(), Counter(), set()
    for item in batch.origins:
        checkpoint = item.raw.get(CHECKPOINT)
        receipt = item.raw.get("research_focus")
        if not isinstance(checkpoint, dict) or not isinstance(receipt, dict):
            continue
        if (receipt.get("reference_time") != research_now().isoformat()
                or receipt.get("window_days") != research_days()):
            counts["other_clock"] += 1
            continue
        key = checkpoint.get("signature")
        if not isinstance(key, str) or not key or key in seen:
            counts["missing_or_duplicate"] += 1
            continue
        seen.add(key)
        counts["observed"] += 1
        if receipt.get("source_revision") != source_signature(item):
            counts["revision_unconfirmed"] += 1
        for name, row in checkpoint.get("receipts", {}).items():
            providers[name + "." + row.get("status", "unknown")] += 1
            if name == "tavily_social_web" and row.get("status") == "completed":
                for field in ("raw_result_count", "result_count", "confirmed_credits"):
                    if type(row.get(field)) is int:
                        counts[field] += row[field]
                counts["search_with_leads"] += int(bool(row.get("result_count")))
        candidate = probe(item)
        for raw in checkpoint.get("evidence", []):
            if raw.get("source") == "tavily-web":
                candidate.evidence.append(technical_evidence_from_dict(raw))
        skipped = []
        targets = SecondaryPageReader._ranked_targets(candidate, skipped=skipped)
        skips.update(reason for _, reason in skipped)
        counts["web_leads"] += len(candidate.evidence) - 1
        counts["eligible_pages"] += len(targets)
        counts["read_slots"] += min(SECONDARY_READ_LIMIT, len(targets))
        counts["works_with_target"] += int(bool(targets))
    return {"observed_checkpoints": counts, "provider_receipts": providers, "skipped_pages": skips,
            "distinct_versions_across_replayed_batches": {k: len(v) for k, v in versions.items()},
            "planned_work_queries": len(new), "rotated": len(new - old),
            "protected": sum(tier(i) == 0 for i in queries)}


def check_rendered(files, record):
    """Match publication to this attempt's research, independently of SMTP."""
    from paradigms.models import candidate_from_dict
    from reports.paradigm_generator import _editorial_violations

    if not record:
        return {"status": "absent"}
    payload = record["payload"]
    keys = payload["ordered_keys"]
    routes = payload["delivery_scope"]["routes"]
    signatures = {row["key"]: row["signature"] for row in routes}
    if (set(keys) != signatures.keys() or len(keys) != len(signatures)
            or len(routes) != len(keys) or not payload["content"].strip()):
        return {"status": "invalid_scope"}
    if not keys:
        return {"status": "receipt_only", "routes": 0}
    completed = {row["key"] for row in payload["delivery_scope"]["execution_receipts"]
                 if row["kind"] in {"deep", "refresh"} and row["outcome"] == "completed"}
    if not set(keys) <= completed:
        return {"status": "research_not_completed"}
    matched = {}
    seen = set()
    for name, row in files.items():
        if (not name.startswith("judgments/") or row["run_id"] != record["run_id"]
                or row["stage"] != "candidate_final" or row["candidate_key"] not in signatures):
            continue
        key = row["candidate_key"]
        seen.add(key)
        item = candidate_from_dict(row["result"]["candidate_snapshot"])
        if item.key == key and item.report_signature == signatures[key]:
            matched[key] = item
    result = {"routes": len(keys), "matched": len(matched)}
    if seen - matched.keys():
        return dict(result, status="signature_mismatch")
    if len(matched) != len(keys):
        return dict(result, status="missing_snapshots")
    issues = _editorial_violations(payload["content"], [matched[key] for key in keys], weekly=True)
    return dict(result, status="editorial_violations" if issues else "verified", violations=len(issues))


def review_input(path, stage=None):
    """Load one attempt, never synthesize delivered rows or trust live feedback as a verdict."""
    from research_archive import read_bundle, read_mail_attachment
    return review_records(read_bundle(read_mail_attachment(path)), stage)


def review_records(files, stage=None):
    """Validate the frozen discovery window for both recovery and replay."""
    records = [v for name, v in files.items() if name.startswith("replay/")]
    if not records:
        raise ValueError("附件没有发现快照，不能从进入模型的样本推断完整取材池")
    if len({(row["run_id"], row["campaign_id"]) for row in records}) != 1:
        raise ValueError("请使用单次运行的原始邮件附件，不能跨运行拼接")
    stages = {row["stage"]: row for row in records}
    if len(stages) != len(records):
        raise ValueError("同一阶段有多份快照，无法唯一定位")
    stage = stage or ("intake" if "intake" in stages else "selection")
    if stage not in stages:
        raise ValueError("缺少指定阶段的发现快照")
    record = stages[stage]
    payload = record["payload"]
    selection = stages.get("selection", {}).get("payload", {})
    fields = ("reference_time", "ordinary_days", "high_signal_days", "attempt")
    if any(tuple(row["payload"][k] for k in fields) != tuple(payload[k] for k in fields)
           for row in records if row["stage"] in ("intake", "selection")):
        raise ValueError("发现与取材的时间窗口或尝试序号不一致")
    if (datetime.fromisoformat(payload["reference_time"]).tzinfo is None or
            not all(type(payload[k]) is int and payload[k] > 0 for k in ("ordinary_days", "high_signal_days"))):
        raise ValueError("发现快照窗口无效")
    scope = selection.get("origin_scope")
    reviews = selection.get("reviews", {})
    if selection and (not isinstance(scope, list) or len(set(scope)) != len(scope)
                      or not isinstance(reviews, dict)):
        raise ValueError("取材回执结构无效")
    status = files.get("capture-status.json", {}).get("runs", {}).get(record["run_id"])
    from runtime_clock import research_window
    with research_window(datetime.fromisoformat(payload["reference_time"]), lookback_days=payload["ordinary_days"]):
        rendered = check_rendered(files, stages.get("rendered"))
    summary = dict(stage=stage, stages=sorted(stages), run_id=record["run_id"], rendered=rendered,
                   campaign_id=record["campaign_id"], resumed=payload["resumed"],
                   redacted=any(row["redacted"] for row in records),
                   capture_errors=len(status["errors"]) if status else None,
                   review_count=len(reviews), scope_known=scope is not None,
                   supporting_count=len(payload["discovery"]["supporting"]))
    return record["campaign_id"], payload, reviews, scope, summary


async def replay(db, args):
    import httpx
    from database.research_campaign import _batch_from_payload
    from database.paradigm_store import ParadigmStore
    from paradigms.paper_author_gate import PaperAuthorGate, ROSTER_LIMIT
    from paradigms.research_agenda import Agenda
    from sources.paper_byline_source import PAGE_LIMIT, PDF_LIMIT
    from runtime_clock import research_window

    graph_memo = {}
    versions = {"without_rotation": set(), "with_rotation": set()}

    class HistoricalCache:
        def completed_origin_revisions(self, origins):
            # Use only the decision known at intake. The current database
            # includes judgments that were still in the future at this point.
            return {fp: row["revision"] for fp, row in receipts.items()
                    if row.get("outcome") == "already_screened"}

        def recent_queries(self, before, days):
            from database.research_campaign import recent_queries
            return recent_queries(db, before, days, memo=graph_memo)

        def paper_history(self, before, registry):
            from database.research_campaign import paper_history
            return paper_history(db, before, registry, memo=graph_memo)

        def paper_work_links(self, before):
            from database.research_campaign import paper_work_links
            return paper_work_links(db, before, memo=graph_memo)

        def work_memory(self, before):
            return ParadigmStore.read_work_memory(db, before)

        def cache_get_many(self, stage, signatures):
            keys = set(signatures)
            return {key: json.loads(value) for key, value in db.execute(
                "SELECT input_signature,result_json FROM research_stage_cache WHERE stage=? AND created_at<?",
                (stage, stamp)) if key in keys}

        def cache_save(self, *_):
            pass

    failures = batches = 0
    verify = getattr(args, "verify", False)
    from scripts.selection_benchmark import blind_sample, evaluate, validate
    from paradigms.paper_history import observed_byline
    panel = (validate(json.loads(args.benchmark.read_text(encoding="utf-8")))
             if getattr(args, "benchmark", None) else None)
    matched = 0
    private = getattr(args, "reviews", None)
    if private:
        campaign, frozen, captured, scope, summary = review_input(private, getattr(args, "snapshot", None))
        summary["prior_state_supplied"] = args.state is not None
        batches_to_read = [(frozen["reference_time"], frozen["ordinary_days"], frozen["high_signal_days"],
                            frozen["discovery"], {"origin_scope": scope or []}, campaign, None)]
    else:
        batches_to_read = db.execute(
            "SELECT reference_time,ordinary_days,high_signal_days,discovery_json,stats_json,campaign_id,delivery_key "
            "FROM research_campaigns WHERE status='delivered' ORDER BY reference_time DESC LIMIT ?", (args.batches,))
    for stamp, days, backfill, payload, original, campaign, delivery_key in batches_to_read:
        batches += 1
        now = datetime.fromisoformat(stamp)
        batch = _batch_from_payload(payload if private else json.loads(payload))
        if getattr(args, "blind_sample", None):
            print(json.dumps(blind_sample(batch.origins, stamp, args.blind_sample), ensure_ascii=False, indent=2))
            return 0
        if panel and panel["reference_time"] == stamp:
            from scripts.selection_benchmark import observation_revision
            revisions = {i.fingerprint: observation_revision(i) for i in batch.origins}
        past = original if private else json.loads(original)
        with research_window(now, lookback_days=days):
            calls = []
            def respond(request):
                calls.append(request.url.path)
                if args.headers:
                    import re
                    match = re.fullmatch(r"/(html|pdf)/(\d{4}\.\d{4,5}(?:v\d+)?)", request.url.path)
                    if request.url.host == "arxiv.org" and match:
                        path = args.headers / (match[2] + "." + match[1])
                        limit = PDF_LIMIT if match[1] == "pdf" else ROSTER_LIMIT
                    elif request.url.host.endswith(".github.io"):
                        path = args.headers / (hashlib.sha256(str(request.url).encode()).hexdigest() + ".html")
                        limit = PAGE_LIMIT
                    else:
                        raise LookupError("unsupported_offline_source")
                    if path.is_file() and not path.is_symlink():
                        with path.open("rb") as stream:
                            return httpx.Response(200, content=stream.read(limit + 1))
                raise LookupError("header_not_archived")  # No provider request took place.
            options = dict(reference_time=now, days=backfill, ordinary_days=days,
                           include_recent_arxiv_revisions=True)
            receipts = {}
            if private:
                receipts = captured
            elif db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_reviews'").fetchone():
                receipts = {fp: json.loads(raw) for fp, raw in db.execute(
                    "SELECT fingerprint, receipt FROM work_reviews WHERE campaign=?", (campaign,))}
            agenda = Agenda(batch.origins, options=options, supporting=batch.supporting, store=HistoricalCache())
            if stories_dir := getattr(args, "paper_stories", None):
                await agenda.prepare_paper_links(archived_stories(stories_dir), time.monotonic()+10)
            gate = PaperAuthorGate(HistoricalCache(), transport=httpx.MockTransport(respond))
            await gate.check(agenda.rank(agenda.order), time.monotonic()+90, identity_plan=agenda.identity_plan,
                             supplement_plan=agenda.supplement_plan)
            agenda.record_identities(gate)
            order = agenda.rank(agenda.order, verified=True)
            import config
            queries = agenda.opportunities(order, config.PARADIGM_RESEARCH_ORIGIN_LIMIT)
            query_keys = {item.fingerprint for item in queries}
            positions = {item.fingerprint:n for n,item in enumerate(order,1)}
            trials = {i.fingerprint: result for i in agenda.order if (result := observed_trial_review(
                i, agenda.rows[i.fingerprint], receipts.get(i.fingerprint)))}
            extra = {"private_replay": summary} if private else {}
            if verify or getattr(args, "reading", False):
                observations = [] if panel and panel["reference_time"] == stamp else None
                directory = getattr(args, "repository_pages", None)
                native = dict(paper_stories=getattr(args, "paper_stories", None),
                              use_github=getattr(args, "archived_github", False))
                reading = await replay_reading(batch, gate, options, HistoricalCache(), verify=verify,
                                               observations=observations, repository_pages=directory, **native)
                if verify:
                    import copy
                    extra["momentum"] = momentum_audit(batch, agenda, order, queries,
                                                       config.PARADIGM_RESEARCH_ORIGIN_LIMIT, versions)
                    reverse = copy.copy(batch)
                    reverse.origins = list(reversed(batch.origins))
                    reverse.supporting = list(reversed(batch.supporting))
                    again = await replay_reading(reverse, gate, options, HistoricalCache(), verify=True,
                                                 repository_pages=directory, **native)
                    contract = reading["contract"]
                    if contract != again["contract"]:
                        contract["issues"]["order_dependent"] += 1
                    extra["selection"] = contract
                    if observations is not None:
                        matched += 1
                        for row in observations:
                            row["revision"] = revisions[row.pop("fingerprint")]
                        extra["benchmark"] = evaluate(panel, observations)
                    if private:
                        issues, revisions = Counter(), Counter()
                        if receipts:
                            check_selection(set(scope), receipts, agenda.rows, issues, revisions)
                        if scope is not None and not set(scope) <= set(agenda.rows):
                            issues["unknown_selected_origin"] = 1
                        if summary["rendered"]["status"] not in ("verified", "receipt_only", "absent"):
                            issues["rendered_" + summary["rendered"]["status"]] = 1
                        if summary["capture_errors"]:
                            issues["capture_errors"] = summary["capture_errors"]
                        history = {"issues": issues, "revisions": revisions, "delivery_checked": False}
                    else:
                        history = historical_contract(db, campaign, delivery_key, past, receipts, agenda.rows)
                    extra["historical"] = history
                    failures += sum(contract["issues"].values()) + sum(history["issues"].values())
                if getattr(args, "reading", False):
                    extra["reading"] = reading
            print(json.dumps({"reference_time":stamp, "metadata_census":len(agenda.rows), **extra,
                "scheduled_snapshots":sum("representative" not in r and r["outcome"] != "already_screened"
                                          for r in agenda.rows.values()),
                "trial_reviews_with_observed_identity":len(trials),
                "trial_funnel":review_funnel(agenda, receipts),
                "observed_outcomes":dict(Counter(row["outcome"] for row in receipts.values())),
                "delivery_event_check":None if private else delivery_changes(db, delivery_key),
                "historical_scope":None if private and scope is None else len(past.get("origin_scope", [])), "simulated_gets":len(calls),
                "verified_from_available_records":len(order),
                "allocation":agenda.budget,
                "mode":"offline_as_of_identity_plus_observed_trial_comparison_no_models",
                "observed_routes":None if private else outcomes(db, campaign, delivery_key, past, args.find),
                "observed_hypotheses":None if private else observed_hypotheses(db, campaign, args.find),
                "observed_direction_reviews":None if private else observed_direction_reviews(db, campaign, args.find),
                "trace":[{"url":item.url, "title":item.title,
                          "observed_byline":observed_byline(item, receipts.get(item.fingerprint)),
                          "historical_selected":None if private and scope is None else item.fingerprint in past.get("origin_scope", []),
                          "observed_review":receipts.get(item.fingerprint),
                          "trial_if_observed_identity":trials.get(item.fingerprint),
                          "simulated_supplements":agenda.rows[item.fingerprint].get("identity_attempts"),
                          "team_basis":agenda.rows[item.fingerprint].get("team_basis"),
                          "original_focus":item.raw.get("research_focus", {}).get("decision"),
                          "legacy_order":index, "identity":("header_not_archived"
                              if agenda.rows[item.fingerprint]["identity"] == "LookupError"
                              else agenda.rows[item.fingerprint]["identity"]),
                          "scheduling":agenda.rows[item.fingerprint]["reasons"],
                          "identity_order":agenda.rows[item.fingerprint].get("identity_rank"),
                          "representative":agenda.rows[item.fingerprint].get("representative"),
                          "planned_query":item.fingerprint in query_keys,
                          "opportunity_order":positions.get(item.fingerprint)}
                         for index,item in enumerate(agenda.order,1)
                         if matches_investigation(item, agenda.rows[item.fingerprint], args.find)][:30]},
                ensure_ascii=False))
    if panel and matched != 1:
        raise ValueError("benchmark reference_time must identify exactly one replayed batch")
    if (verify or getattr(args, "blind_sample", None)) and not batches:
        raise ValueError("No delivered campaigns to verify")
    return failures


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path, nargs="?", help="A prior SQLite snapshot when using --reviews")
    parser.add_argument("--reviews", type=Path, help="Replay one private weekly ZIP or any one of its parts")
    parser.add_argument("--snapshot", choices=("intake", "selection"), help="Choose discovery before or after selection")
    parser.add_argument("--headers", type=Path)
    parser.add_argument("--repository-pages", type=Path, help="Offline commit and README responses by URL SHA-256")
    parser.add_argument("--paper-stories", type=Path, help="Offline HN index and native item responses by URL SHA-256")
    parser.add_argument("--archived-github", action="store_true", help="Replay matching GitHub search receipts")
    parser.add_argument("--find", help="Trace a title, URL, technical phrase or direction and its historical work-bound bylines")
    parser.add_argument("--reading", action="store_true", help="Replay opportunity and SUB prompt construction, no calls")
    parser.add_argument("--verify", action="store_true", help="Verify all origins and replay with reversed inputs")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--blind-sample", type=int, help="Export up to N distinct works per source, latest batch only")
    group.add_argument("--benchmark", type=Path, help="Evaluate independent reading labels after --verify")
    parser.add_argument("--batches", type=int, default=3)
    parser.add_argument("--isolated", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.reviews and (not args.state or args.snapshot):
        parser.error("provide a state database or --reviews; --snapshot requires --reviews")
    if args.benchmark and not args.verify:
        parser.error("--benchmark requires --verify")
    if args.blind_sample is not None and (args.blind_sample < 1 or args.verify or args.reading):
        parser.error("--blind-sample needs a positive size and runs separately from replay")
    if not args.isolated:
        from scripts.offline_checks import _safe_environment
        raise SystemExit(subprocess.call([sys.executable, str(Path(__file__).resolve()), "--isolated",
                                          *sys.argv[1:]], env=_safe_environment()))
    if not 1 <= args.batches <= 100 or os.environ.get("AI_RADAR_SKIP_DOTENV") != "true":
        parser.error("requires isolation and 1..100 batches")
    from contextlib import ExitStack, closing
    with ExitStack() as stack:
        state = args.state
        if state is None:
            import tempfile
            from database.paradigm_store import ParadigmStore
            state = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "unavailable-history.db"
            ParadigmStore(state)
        db = stack.enter_context(closing(sqlite3.connect(state.resolve().as_uri()+"?mode=ro&immutable=1", uri=True)))
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if asyncio.run(replay(db, args)):
            raise SystemExit(1)
