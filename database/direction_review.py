"""Durable, source-version-bound pair reviews, independent of delivery eligibility."""
from __future__ import annotations

from datetime import datetime
import json

from paradigms.direction_review import CLOSED, STAGE, comparisons, complementary_checks, digest
from paradigms.mechanism_history import MechanismHistory
from paradigms.models import technical_evidence_from_dict


def plan_reviews(store, campaign, analyzer, *, skip_signatures=(), single=False):
    """Filter completed pairs before choosing this campaign's representative.

    A budget deferral keeps its place. Once actually visited, an open pair
    rotates behind peers waiting since before its last turn.
    """
    before = campaign.reference_time
    key = campaign.campaign_id
    with store._connect() as conn:
        history = MechanismHistory.load(conn, before, running_campaign=key)
        plans = comparisons(history)
        if not plans:
            return []
        finished, assigned, previous = set(), {}, {}
        for payload, stamp in conn.execute("""SELECT s.result_json, c.reference_time FROM research_stage_cache s
                JOIN research_campaigns c ON c.campaign_id=json_extract(s.result_json,'$.campaign')
                WHERE s.stage=? AND (c.campaign_id=? OR (julianday(c.reference_time)<julianday(?) AND
                ((c.status='delivered' AND julianday(c.updated_at)<julianday(?))
                OR (c.status='superseded' AND julianday(s.created_at)<julianday(?)))))
                ORDER BY julianday(c.reference_time), c.campaign_id""",
                (STAGE, key, before.isoformat(), before.isoformat(), before.isoformat())):
            receipt = json.loads(payload)
            signature = receipt.get("signature")
            if receipt.get("status") in CLOSED:
                finished.add(signature)
            if (receipt.get("campaign") == key and receipt.get("family")
                    and receipt.get("status") not in {"identity_pending", "opportunity_watch", "focus_pending"}):
                assigned[receipt["family"]] = signature
            previous[signature] = (receipt, stamp)
    policy = analyzer.direction_policy()
    choices = []
    for plan in plans:
        signature = digest([policy, [(s["fingerprint"], s["revision"]) for s in plan["sources"]],
                            plan["check"]])
        family = plan["family"]
        if (signature in finished or signature in skip_signatures
                or family in assigned and assigned[family] != signature):
            continue
        last, stamp = previous.get(signature, ({}, plan["latest"]))
        rotated = bool(last) and (last.get("visited") or last.get("status") not in ("pending", "budget_deferred"))
        since = stamp if rotated else last.get("waiting_since", plan["latest"])
        plan.update(signature=signature, campaign=key, waiting_since=since)
        choices.append(((datetime.fromisoformat(since), rotated, signature), plan))
    ready = []
    served = set()
    with store.transaction():
        for _, plan in sorted(choices, key=lambda pair: pair[0]):
            if plan["family"] not in served and save_receipt(store, plan, status="pending"):
                ready.append(plan)
                served.add(plan["family"])
                if single:
                    break
    return ready


def save_receipt(store, plan, **result):
    campaign = plan["campaign"]
    with store._connect() as conn:
        if not conn.execute("""SELECT 1 FROM research_campaigns WHERE campaign_id=?
                AND status NOT IN ('delivered','superseded')""", (campaign,)).fetchone():
            return False
        key = digest([campaign, plan["signature"]])
        old = store.campaigns.cache_get(STAGE, key)
        if old and old.get("status") in CLOSED:
            return False
        store.campaigns.cache_save(STAGE, key, {**plan, **result})
        return True


def load_materials(store, plan):
    items = []
    with store._connect() as conn:
        for source in plan["sources"]:
            saved = conn.execute("""SELECT e.payload_json FROM evidence_state e
                    JOIN origin_research_state o USING(fingerprint)
                    WHERE e.fingerprint=? AND o.source_signature=? AND e.last_analyzed_at IS NOT NULL""",
                    (source["fingerprint"], source["revision"])).fetchone()
            if not saved:
                return []
            item = technical_evidence_from_dict(json.loads(saved[0]))
            if (item.source_revision != source["revision"] or item.fingerprint != source["fingerprint"]
                    or item.raw.get("origin_kind") == "technical_report"):
                return []
            items.append(item)
    return items


def finish(store, plan, candidate, result, history_index):
    """Commit executable input and campaign membership before closing a comparison."""
    from .paradigm_store import _deep_checkpoint_input_signature, _persistable_candidate
    with store.transaction():
        if not load_materials(store, plan):
            return None, "source_changed"
        if candidate is not None:
            if (result.get("status") != "queued" or candidate.status != "pending_deep"
                    or candidate.screening_rubric.get("decision") != "deep_dive"
                    or candidate.mechanism_origin_support or len(candidate.evidence) != 2 or {
                    (e.fingerprint, e.source_revision) for e in candidate.evidence} != {
                    (s["fingerprint"], s["revision"]) for s in plan["sources"]}):
                raise ValueError("方向复核返回外来输入")
            candidate, = store.attach_history([candidate], history_index=history_index)
            if result.get("selection") == "complementary_experiment":
                candidate.direction_opportunity = dict(
                    route=candidate.key, signature=plan["signature"], checks=complementary_checks(plan["check"]),
                    screening=digest(candidate.screening_rubric),
                    sources={s["fingerprint"]:s["revision"] for s in plan["sources"]})
            if not store.candidate_inputs_current(candidate):
                raise ValueError("方向复核原文版本冲突")
            store.save_candidates([candidate])
            store.campaigns.include(plan["campaign"], "deep", [(candidate.key,
                _deep_checkpoint_input_signature(candidate), _persistable_candidate(candidate).to_dict())])
            result = {**result, "route_key": candidate.key}
        elif result.get("status") not in CLOSED - {"queued"}:
            raise ValueError("方向复核未闭合")
        if not save_receipt(store, plan, **result):
            raise ValueError("方向复核已关闭，撤回过期写入")
    if candidate is not None:
        history_index.upsert(candidate)
    return candidate, result["status"]
