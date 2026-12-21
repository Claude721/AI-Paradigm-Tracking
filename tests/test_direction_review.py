"""Fixed-clock cross-paper discovery through the live v5 scheduler, with fake LLMs."""
from __future__ import annotations

import copy
from datetime import timedelta
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import config
from agents.paradigm_orchestrator import ParadigmOrchestrator
from database.direction_review import plan_reviews
from database.paradigm_store import ParadigmStore
from paradigms.analyzer import ParadigmAnalyzer, ParadigmSynthesizer
from paradigms.clustering import cluster_extractions
from paradigms.evidence_association import supported_origins
from paradigms.mechanism_history import records
from paradigms.paper_author_gate import PaperAuthorGate
from paradigms.research_focus import receipt_current
from paradigms.scoring import score_candidate
from runtime_clock import research_window
from tests.test_agenda_budget import comparison
from tests.test_agenda_replay import NOW
from tests.test_paradigm_pipeline import rubric_answers
from tests.test_production_failure_regressions import client_for, synthesis_payload
from tests.test_v0_delivery import batch, origin


TERMS = dict(object="archived code vectors", operation="select vectors during inference",
             signal="decoder similarity scores")
FUNCTION = dict(object="stored representation", operation="inference select entries",
                signal="query match score")
ALTERNATE = dict(object="cached embedding", operation="inference retrieve neighbors",
                 signal="input alignment measure")


def item(n):
    paper = origin(n)
    paper.title = f"Work number {n}"
    paper.summary = f"The method selects matching stored representations during inference in setting {n}."
    paper.identifiers = {"arxiv": f"2610.{n:05d}"}
    return paper


def payload(axes, *, function=None, observe=True, changes=None):
    answers = rubric_answers(["architecture"])
    edits = {"current_work_intervention": "unknown"} if observe else {}
    edits.update(changes or {})
    for row in answers:
        if row["criterion_id"] in edits:
            row["answer"] = edits[row["criterion_id"]]
    return dict(canonical_name="检索状态控制", mechanism="相似度控制读取哪些状态，候选池大小影响覆盖。",
                problem_shift="按查询选择可用状态。", mechanism_axes=axes, functional_axes=function,
                innovation_types=["architecture"], rubric_answers=answers)


def joint(items, *, relation="shared", observe=False):
    papers = sorted(items, key=lambda p: p.fingerprint)
    result = dict(relation=relation, passages=[dict(index=i, quote=p.summary) for i,p in enumerate(papers)])
    if relation == "shared":
        result["hypothesis"] = payload(FUNCTION, observe=observe)
    return result


class DirectionReview(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(research_window(NOW, lookback_days=7))
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "state.db"
        self.store = ParadigmStore(self.path)
        self.enterContext(patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", False))
        self.enterContext(patch.object(config, "PARADIGM_DIRECTION_SIGNALS_ENABLED", False))

    def start(self, papers, weeks=0):
        now = NOW - timedelta(weeks=weeks)
        self.campaign = self.store.campaigns.begin(reference_time=now, ordinary_days=7, high_signal_days=30,
                                      bootstrap=False, seeds=[], delivery_contract_version=5)
        for paper in papers:
            paper.published_at = (now - timedelta(days=1)).isoformat()
        papers = self.store.observe_origins(papers)[0]
        key = self.campaign.campaign_id
        self.store.campaigns.save_discovery(key, batch(papers))
        self.store.campaigns.set_origin_scope(key, papers)
        self.store.campaigns.reconcile(key)
        return papers

    def close_batch(self):
        campaign = self.campaign
        self.store.campaigns.reconcile(campaign.campaign_id)
        with self.store._connect() as db:
            db.execute("UPDATE research_campaigns SET status='delivered', updated_at=? WHERE campaign_id=?",
                ((campaign.reference_time + timedelta(hours=1)).isoformat(), campaign.campaign_id))
        self.store = ParadigmStore(self.path)
        return campaign.campaign_id

    def process(self, *responses):
        obj = ParadigmOrchestrator.__new__(ParadigmOrchestrator)
        obj.store, obj.campaign = self.store, self.campaign
        obj.ordinary_discovery_lookback_days = 7
        obj.delivery_contract_version = 5
        obj.enricher = SimpleNamespace(hydrate_priority_origins=AsyncMock(return_value={}),
                                       _attach_support=lambda *_: None)
        client, self.call = client_for(*responses)
        obj.analyzer = ParadigmAnalyzer(concurrency=1, client=client, model="offline")
        async def park(candidates, *_):
            return [], candidates, []
        obj._deep_analyze_in_batches = AsyncMock(side_effect=park)
        return obj

    async def run_service(self, process, papers=(), *, seconds=8):
        with research_window(self.campaign.reference_time, lookback_days=7):
            return await process._service_research_lanes(list(papers), [], time.monotonic()+seconds,
                                                     0, candidate_keys=set(), stats={})

    async def screen_only(self, papers, *responses):
        process = self.process(*responses)
        with research_window(self.campaign.reference_time, lookback_days=7):
            output = await process._analyze_origins_in_batches(papers, time.monotonic()+5)
            self.assertEqual(output[2], 0)
            self.store.campaigns.reconcile(self.campaign.campaign_id)
        return process

    def test_role_preserving_normalization_and_streaming_retrieval(self):
        papers = self.store.observe_origins([item(1), item(2)])[0]
        def extract(p, axes, function=None):
            return ParadigmAnalyzer._from_payload(p, payload(axes, function=function, observe=False))
        first = extract(papers[0], TERMS, FUNCTION)
        for axes, alternate in [
            (dict(object="archived code vector", operation="inference select vectors", signal="decoder similarity score"), None),
            (ALTERNATE, FUNCTION)]:
            other = extract(papers[1], axes, alternate)
            other.canonical_name = "另一组名字"
            other.mechanism = "无字面重叠。"
            self.assertEqual(len(cluster_extractions([first, other])), 1)
            prior, = cluster_extractions([first])
            self.store.save_candidates([prior])
            merged, = self.store.attach_history(cluster_extractions([other]))
            self.assertEqual(merged.key, prior.key)
            self.assertEqual(len(merged.evidence), 2)
            self.assertEqual(len(supported_origins(merged)), 1)
            self.assertFalse(merged.mechanism_origin_support)
        training = extract(papers[1], dict(ALTERNATE, operation="training retrieve neighbors"), FUNCTION)
        self.assertEqual(len(cluster_extractions([first, training])), 2)
        training.mechanism_axes["operation"] = "inference not retrieve neighbors"
        self.assertEqual(len(cluster_extractions([first, training])), 2)

    async def test_cross_week_two_observations_reach_real_deep_queue_and_replay(self):
        old, = self.start([item(10)], weeks=1)
        first = self.process(payload(TERMS, function=FUNCTION))
        self.assertFalse((await self.run_service(first, [old]))["deep_pool"])
        self.assertEqual(self.call.await_count, 1)
        earlier = self.close_batch()
        new, = self.start([item(11)])
        obj = self.process(payload(ALTERNATE, function=FUNCTION), joint([old,new]))
        service = await self.run_service(obj, [new])
        self.assertEqual(service["research_service"]["direction_reviews"], {"queued": 1})
        self.assertEqual(self.call.await_count, 2)
        self.assertEqual(obj._deep_analyze_in_batches.await_count, 1)
        prompt = self.call.await_args.kwargs["messages"][0]["content"]
        for paper in [old,new]:
            self.assertIn(paper.summary, prompt)
            self.assertNotIn(paper.authors[0], prompt)
        candidate, = self.store.load_pending_deep_candidates()
        self.assertEqual({i.url for i in candidate.evidence}, {old.url,new.url})
        self.assertFalse(candidate.mechanism_origin_support)
        self.assertEqual(len(supported_origins(candidate)), 1)
        self.assertEqual(self.store.campaigns.pending_keys(self.campaign.campaign_id, "deep"), {candidate.key})
        self.assertEqual(candidate.screening_rubric["decision"], "deep_dive")
        self.assertFalse(plan_reviews(self.store, self.campaign, obj.analyzer))
        client, call = client_for(synthesis_payload([0,1]))
        await ParadigmSynthesizer(client=client, model="offline").run([candidate])
        self.assertEqual(call.await_count, 1)
        score_candidate(candidate)
        self.assertEqual(len(supported_origins(candidate)), 2)
        self.store.save_candidates([candidate])
        current = self.close_batch()
        with self.store._connect() as db:
            for key in (earlier, current):
                self.assertEqual([r["decision"] for r in records(db, campaign=key)
                                  if r["kind"] == "origin"], ["observe"])
        result = subprocess.run([sys.executable, "scripts/replay_agenda.py", str(self.path),
            "--batches", "2", "--find", "stored representation"], check=True, text=True, capture_output=True)
        latest, earlier = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
        review, = latest["observed_direction_reviews"]
        self.assertEqual(review["via"], "function")
        self.assertEqual(review["route_key"], candidate.key)
        self.assertEqual(set(review["spans"]), {old.fingerprint, new.fingerprint})
        self.assertFalse(earlier["observed_direction_reviews"])
        self.assertFalse(latest["observed_routes"][candidate.key]["delivered"])

    async def test_same_week_different_observe_and_unreadable_never_skip_rubric(self):
        pair = self.start([item(20),item(21)])
        await self.screen_only(pair, payload(TERMS), payload(TERMS))
        bad = joint(pair)
        bad["passages"][0]["quote"] = "not in any visible paper"
        incomplete = joint(pair)
        incomplete["hypothesis"]["rubric_answers"].pop()
        obj = self.process(bad, incomplete)
        failed = await self.run_service(obj)
        self.assertEqual(failed["research_service"]["direction_reviews"], {"execution_failed":1})
        self.assertFalse(failed["deep_pool"])
        self.assertEqual(self.call.await_count, 2)
        obj = self.process(joint(pair, observe=True))
        result = await self.run_service(obj)
        self.assertEqual(result["research_service"]["direction_reviews"], {"observe":1})
        self.assertFalse(result["deep_pool"])
        self.assertFalse(plan_reviews(self.store, self.campaign, obj.analyzer))
        self.assertFalse(self.store.load_pending_deep_candidates())

    async def test_empty_budget_and_missing_byline_defer_without_losing_comparison(self):
        pair = self.start([item(30), item(31)])
        await self.screen_only(pair, payload(TERMS), payload(TERMS))
        obj = self.process(joint(pair, relation="different"))
        deferred = await self.run_service(obj, seconds=-1)
        self.assertEqual(deferred["research_service"]["direction_reviews"], {"budget_deferred":1})
        obj.paper_author_gate = SimpleNamespace(check=AsyncMock(), admits=lambda p:p.url==pair[0].url,
            result=lambda p:{"status":"verified" if p.url==pair[0].url else "unknown"})
        denied = await self.run_service(obj)
        self.assertEqual(denied["research_service"]["direction_reviews"], {"identity_pending":1})
        self.assertFalse(self.call.await_count)
        obj.paper_author_gate = None
        with patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", True):
            watch = await self.run_service(obj)
            self.assertEqual(watch["research_service"]["direction_reviews"], {"opportunity_watch":1})
            self.assertFalse(self.call.await_count)
        result = await self.run_service(obj)
        self.assertEqual(result["research_service"]["direction_reviews"], {"different":1})
        self.assertFalse(result["deep_pool"])
        self.assertEqual(self.call.await_count, 1)

    async def test_change_between_sub_and_commit_does_not_promote_stale_pair(self):
        pair = self.start([item(40), item(41)])
        await self.screen_only(pair, payload(TERMS), payload(TERMS))
        obj = self.process(joint(pair))
        original = obj.analyzer.review_direction
        async def race(papers, checks):
            result = await original(papers, checks)
            changed = copy.deepcopy(pair[0])
            changed.summary += " Revised."
            self.store.observe_origins([changed])
            return result
        obj.analyzer.review_direction = race
        output = await self.run_service(obj)
        self.assertEqual(output["research_service"]["direction_reviews"], {"source_changed":1})
        self.assertFalse(output["deep_pool"])
        self.assertFalse(plan_reviews(self.store, self.campaign, obj.analyzer))
        self.assertFalse(self.store.load_pending_deep_candidates())

    async def test_partial_step_with_controls_and_precise_uncontrolled_step_can_prompt_review(self):
        papers = self.start([item(50), item(51)])
        variant = dict(TERMS, signal="reference alignment distance")
        process = await self.screen_only(papers,
            payload(TERMS, changes={"controlled_validation":"result_only"}),
            payload(variant, changes={"mechanism_is_specific":"partial"}))
        plan, = plan_reviews(self.store, self.campaign, process.analyzer)
        self.assertEqual(plan["match"], "signal_variant")
        self.assertEqual(plan["check"], ["controlled_validation", "mechanism_is_specific"])
        process = self.process({"relation":"uncertain"})
        result = await self.run_service(process)
        self.assertFalse(result["deep_pool"])
        self.assertEqual(result["research_service"]["direction_reviews"], {"uncertain":1})
        self.assertIn("controlled_validation", self.call.await_args.kwargs["messages"][0]["content"])

    async def test_no_trigger_for_generic_vague_or_mirror_only_observations(self):
        a, b, bridge, other, vague, extra = [item(i) for i in range(60,66)]
        a.identifiers["openreview"] = "first-entry"
        bridge.identifiers.update(doi="10.1000/only", openreview="first-entry", arxiv=b.identifiers["arxiv"])
        papers = self.start([a, b, bridge, other, vague, extra])
        weak = dict(mechanism_is_specific="unknown", controlled_validation="unknown")
        process = await self.screen_only(papers, payload(TERMS), payload(TERMS), payload({}),
            payload(dict(TERMS, operation="inference replace vectors")),
            payload(TERMS, changes=weak), payload(dict(TERMS, signal="reference alignment distance")))
        self.assertFalse(plan_reviews(self.store, self.campaign, process.analyzer))

    async def test_one_failed_pair_does_not_block_a_peer_and_retry_skips_completed(self):
        papers = self.start([item(i) for i in range(70,74)])
        await self.screen_only(papers, payload(TERMS), payload(TERMS), payload(ALTERNATE), payload(ALTERNATE))
        obj = self.process({}, {}, {"relation":"uncertain"})
        result = await self.run_service(obj)
        self.assertEqual(result["research_service"]["direction_reviews"], {"execution_failed":1,"uncertain":1})
        self.assertEqual(self.call.await_count, 3)
        self.assertEqual(len(plan_reviews(self.store, self.campaign, obj.analyzer)), 1)
        self.close_batch()

    async def test_completed_review_is_not_purchased_again_but_a_new_work_can_reopen(self):
        previously = self.start([item(80), item(81)], weeks=2)
        await self.screen_only(previously, payload(TERMS), payload(TERMS))
        await self.run_service(self.process({"relation":"uncertain"}))
        self.close_batch()
        self.start([], weeks=1)
        obj = self.process()
        self.assertFalse(plan_reviews(self.store, self.campaign, obj.analyzer))
        self.close_batch()
        additional, = self.start([item(82)])
        obj = await self.screen_only([additional], payload(TERMS))
        plan, = plan_reviews(self.store, self.campaign, obj.analyzer)
        self.assertIn(additional.url, [s["url"] for s in plan["sources"]])

    async def test_real_byline_and_research_focus_checks_allow_original_control_evidence(self):
        papers = [comparison(90), comparison(91)]
        for i, paper in enumerate(papers):
            paper.summary = (f"We introduce a retrieval rule that selects stored entries by similarity on task {i}. "
                             "In experiments, our method achieves 81% accuracy versus 59% for the baseline.")
        papers = self.start(papers)
        await self.screen_only(papers, payload(TERMS), payload(TERMS))
        process = self.process(joint(papers))
        process.paper_author_gate = process.analyzer.paper_author_gate = PaperAuthorGate(request_limit=0)
        with patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", True):
            result = await self.run_service(process)
            self.assertEqual(result["research_service"]["direction_reviews"], {"queued":1})
            self.assertEqual(self.call.await_count, 1)
            queued, = result["deep_pool"]
            self.assertTrue(all(receipt_current(p) for p in queued.evidence))
            self.assertTrue(all(process.paper_author_gate.admits(p) for p in queued.evidence))
            self.assertEqual(process._deep_analyze_in_batches.await_count, 1)

    def test_alias_triangle_cannot_create_an_unsupported_common_step(self):
        values = [ParadigmAnalyzer._from_payload(item(i), payload(a, function=b, observe=False))
                  for i,(a,b) in enumerate(((TERMS, FUNCTION), (FUNCTION, ALTERNATE), (ALTERNATE, TERMS)))]
        self.assertEqual(sorted(len(c.evidence) for c in cluster_extractions(values)), [1,2])
