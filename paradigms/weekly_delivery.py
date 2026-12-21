"""Weekly publication is a snapshot of qualified work, not a barrier join.

The research ledger retains failures and unfinished work. Only published route
identities are frozen into the outbox; no judgment or human feedback is changed.
"""
from __future__ import annotations

import json

from paradigms.delivery_policy import delivery_proof, weekly_result_kind
from paradigms.models import assess_candidate_freshness
from paradigms.propagation import recent_related_events
from paradigms.scoring import is_reportable
from paradigms.search_receipts import blocking_searches
from reports.paradigm_generator import _route_fragment_key
from run_audit import run_audit


def include_publication_retries(store, campaign, supporting):
    """Use delivered outbox exclusions as a durable, backwards-compatible queue.

    Only borrow a completed checkpoint of the exact same revision. Membership
    lets ordinary reconciliation verify it (attempt_id=0, no paid visit);
    it does not mark research complete, publish anything or edit a signature.
    """
    from database.paradigm_store import _deep_checkpoint_input_signature

    with store.transaction(), store._connect() as conn:
        active = store.campaigns.get(campaign.campaign_id, load_discovery=False)
        if (not active or active.status not in {"researching", "ready"}
                or active.stats.get("delivery_contract_version") != 5):
            return []
        if active.stats.get("refresh_scope_sealed"):
            return active.stats.get("publication_retries", [])
        clock = dict(reference_time=active.reference_time, window_days=active.ordinary_days)
        seen = store.campaigns.candidate_keys(campaign.campaign_id)
        reused = [key for key in active.stats.get("publication_retries", []) if key in seen]
        # Never use quarantined, unsent or merely rendered batches. Read only
        # the metadata from past failures, not the archived reports or drafts.
        rows = conn.execute("""
            SELECT delivered_at, json_extract(stats_json, '$.publication_excluded'),
                   json_extract(stats_json, '$.research_campaign.execution_receipts')
            FROM report_outbox
            WHERE status='delivered' AND delivered_at IS NOT NULL
              AND CASE WHEN json_valid(stats_json) THEN
                    json_type(stats_json, '$.publication_excluded')='object'
                    AND json_extract(stats_json, '$.publication_excluded') != '{}'
                    AND json_type(stats_json, '$.research_campaign.execution_receipts')='array'
                  ELSE 0 END
            ORDER BY delivered_at DESC
        """)
        for delivered_at, exclusions, receipts in rows:
            closed = {(r["key"], r["revision"]) for r in json.loads(receipts)
                      if isinstance(r, dict) and r.get("kind") in ("deep", "refresh")
                      and r.get("outcome") == "completed" and isinstance(r.get("key"), str)
                      and isinstance(r.get("revision"), str)}
            for key, failure in json.loads(exclusions).items():
                if key in seen:
                    continue
                seen.add(key)
                if not isinstance(failure, str) or failure in {
                        "PublicationInputNotReady", "PublicationInputChanged", "PublicationCheckpointChanged"}:
                    continue
                try:
                    snapshots = store.load_candidate_snapshots({key})
                    if not snapshots:
                        continue
                    item = snapshots[0]
                    if (item.key != key or item.status != "reportable" or not is_reportable(item)
                            or item.deep_checkpoint_stage != "research_complete"
                            or (key, item.deep_checkpoint_input_signature) not in closed
                            or not store.candidate_inputs_current(item)
                            or blocking_searches(item, allow_partial=True)):
                        continue
                    if conn.execute("""SELECT 1 FROM report_deliveries WHERE paradigm_key=?
                            AND (delivered_at >= ? OR report_signature=?)""",
                            (key, delivered_at, item.report_signature)).fetchone():
                        continue
                    if assess_candidate_freshness(item, **clock)["decision"] != "include":
                        run_audit.event("publication_retry", "outside_window", key)
                        continue
                    if recent_related_events(item, supporting, **clock):
                        continue  # new event takes the regular refresh path
                    revision = _deep_checkpoint_input_signature(item)
                    if revision != item.deep_checkpoint_input_signature:
                        run_audit.event("publication_retry", "changed_input", key)
                        continue
                    store.campaigns.include(campaign.campaign_id, "deep", [(key, revision, item.to_dict())])
                    reused.append(key)
                    run_audit.event("publication_retry", "checkpoint_reused", key)
                except (ValueError, KeyError, TypeError) as exc:
                    run_audit.event("publication_retry", "invalid_snapshot", f"{key}: {type(exc).__name__}")
        if reused:
            # Keep the queue identity through a restart after the refresh
            # scope is sealed, without charging a new research attempt.
            conn.execute("""UPDATE research_campaigns
                SET stats_json=json_set(stats_json, '$.publication_retries', json(?))
                WHERE campaign_id=?""", (json.dumps(reused), campaign.campaign_id))
    return reused


def publication_stats(stats, selected, excluded, ledger):
    """Reseal publication only; never reinterpret a research failure/verdict."""
    stats = {**stats, "research_campaign": ledger,
             "result_kind": weekly_result_kind(selected), "delivery_ready": True,
             "publication_excluded": excluded, "publication_excluded_count": len(excluded),
             "published_route_count": len(selected),
             "new_paradigms": sum(item.report_kind != "update" for item in selected),
             "updated_paradigms": sum(item.report_kind == "update" for item in selected)}
    stats["delivery_scope"] = delivery_proof(stats, selected, ledger,
        minimum_sources=stats["delivery_scope"]["minimum_primary_sources"])
    stats["research_health"] = ("interrupted" if stats.get("research_stage_interrupted") else
        "with_gaps" if excluded or ledger["pending_total_count"] or stats.get("coverage_incomplete")
        or stats.get("direction_review_pending_count")
        or stats.get("run_budget_exhausted") or len(stats["delivery_scope"]["usable_primary_sources"]) < stats["delivery_scope"]["minimum_primary_sources"]
        else "healthy")
    return stats


def current_research_keys(store, candidates, ledger, *, frozen=None):
    """Check the committed judgment, not only the paper revision or route name."""
    from database.paradigm_store import _persistable_candidate

    def completed(snapshot):
        return {(row["key"], row["kind"], row["revision"]) for row in snapshot["execution_receipts"]
                if row["kind"] in {"deep", "refresh"} and row["outcome"] == "completed"}

    receipts = completed(ledger)
    if frozen is not None:
        receipts &= completed(frozen)
    closed = {key for key, _, _ in receipts}
    saved = {item.key: item for item in store.load_candidate_snapshots(
        {item.key for item in candidates if item.key in closed})}
    return {item.key for item in candidates if item.key in saved
            and _persistable_candidate(item).to_dict() == saved[item.key].to_dict()}


def publication_current(store, job):
    """Read only. A delivery retry must never reopen or rerun research."""
    if job.stats.get("delivery_contract_version") != 5 or not job.candidates:
        return True
    frozen = job.stats["research_campaign"]
    ledger = store.campaigns.snapshot(frozen["campaign_id"])
    current = current_research_keys(store, job.candidates, ledger, frozen=frozen)
    return all(item.key in current and store.candidate_inputs_current(item) for item in job.candidates)


async def prepare_weekly_delivery(store, generator, candidates, stats, *, report_date):
    if stats.get("delivery_contract_version") != 5:
        return candidates, stats, {}
    campaign_id = stats["research_campaign"]["campaign_id"]
    ledger = store.campaigns.reconcile(campaign_id)
    frozen = stats["research_campaign"]
    closed = current_research_keys(store, candidates, ledger, frozen=frozen)
    eligible, excluded, draft_keys = [], {}, {}
    for item in candidates:
        if (item.key in closed and item.status != "pending_deep" and is_reportable(item)
                and store.candidate_inputs_current(item) and not blocking_searches(item, allow_partial=True)
                and item.freshness_assessment.get("decision") == "include"):
            try:
                draft_keys[item.key] = _route_fragment_key(item)
            except (ValueError, TypeError, AttributeError, KeyError, IndexError, OverflowError) as exc:
                excluded[item.key] = type(exc).__name__
            else:
                eligible.append(item)
        else:
            excluded[item.key] = "PublicationInputNotReady"
    cached = {key: payload.get("content", "") for key, payload in store.campaigns.cache_get_many(
        "weekly_publication_draft", list(draft_keys.values())).items() if isinstance(payload, dict)}
    selected, fragments, failures = await generator.prepare_weekly_routes(
        eligible, date=report_date, cached=cached,
        save_fragment=lambda key, content: store.campaigns.cache_save(
            "weekly_publication_draft", key, {"content": content}),
    )
    excluded.update(failures)
    # CAS still applies after writing. A changed route cannot invalidate peers.
    with store.transaction():
        ledger = store.campaigns.reconcile(campaign_id)
        closed = current_research_keys(store, selected, ledger, frozen=frozen)
        for item in selected:
            if not store.candidate_inputs_current(item):
                excluded[item.key] = "PublicationInputChanged"
            elif item.key not in closed or draft_keys[item.key] not in fragments:
                excluded[item.key] = "PublicationCheckpointChanged"
        selected = [item for item in selected if item.key not in excluded]
        stats = publication_stats({**stats, **run_audit.token_totals()}, selected, excluded, ledger)
        stats["publication_draft_keys"] = {item.key: draft_keys[item.key] for item in selected}
        fragments = {key: fragments[key] for key in stats["publication_draft_keys"].values()}
        store.campaigns.save_stats(campaign_id, stats, ready=True)
    run_audit.event("weekly_publication", "snapshot_sealed",
                    f"发表 {len(selected)} 条；单条发表问题 {len(excluded)} 条；研究待办 {ledger['pending_total_count']} 条")
    return selected, stats, fragments
