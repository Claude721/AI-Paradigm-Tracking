"""No live research. Exercise persistence, selection, joint review and publication."""
import copy
from datetime import timedelta
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import config
from database.direction_review import plan_reviews
from database.paradigm_store import ParadigmStore, _deep_checkpoint_input_signature
from paradigms.analyzer import ParadigmAnalyzer, ParadigmSynthesizer
from paradigms.direction_review import joint_opportunity
from paradigms.evidence_association import supported_origins
from paradigms.paper_author_gate import PaperAuthorGate
from paradigms.paper_history import watch_terms
from runtime_clock import research_window
from paradigms.scoring import is_reportable, score_candidate
from tests import test_direction_review as direction, test_weekly_publication as weekly
from tests.test_direction_review import TERMS, FUNCTION, payload, joint, NOW
from tests.test_agenda_budget import comparison
from tests.test_production_failure_regressions import client_for, synthesis_payload
from tests.test_v0_delivery import batch, origin


def proposal(n, *, trial=False, verified=False):
    paper = comparison(n) if verified else origin(n)
    paper.identifiers["arxiv"] = f"2610.{n:05}"
    paper.title = f"Selective latent routing for task {n}"
    paper.summary = f"We propose selective latent routing to retrieve stored entries during inference on task {n}."
    if trial:
        paper.summary += " In experiments, our method achieves 81% accuracy versus 59% for the baseline."
    return paper


class Watch(unittest.IsolatedAsyncioTestCase):
    setUp = weekly.WeeklyPublicationTests.setUp
    process = weekly.WeeklyPublicationTests.process
    publish = weekly.WeeklyPublicationTests.publish
    generator = weekly.WeeklyPublicationTests.generator

    def test_topic_or_background_is_not_a_proposed_operation(self):
        paper = proposal(100)
        self.assertEqual(watch_terms(paper, set()), ["selective latent routing"])
        self.assertFalse(watch_terms(paper, {"selective latent routing"}))
        paper.title = "Latent routing"
        self.assertFalse(watch_terms(paper, set()))
        paper.title = "Selective latent routing"
        paper.summary = "Selective latent routing is common. We propose a separate data collection protocol."
        self.assertFalse(watch_terms(paper, set()))

    async def run_week(self, papers, clock, *responses):
        process = self.process(batch(papers))
        process.enricher.paper_stories = None
        process.paper_author_gate = gate = PaperAuthorGate(self.store.campaigns, request_limit=0)
        sub, sub_call = client_for(*responses)
        process.analyzer = ParadigmAnalyzer(client=sub, model="offline", enable_batch_prefilter=True,
            stage_cache = self.store.campaigns, paper_author_gate=gate)
        main, main_call = client_for(synthesis_payload([0, 1]))
        process.synthesizer = ParadigmSynthesizer(client=main, model="offline", allow_partial_sources=True,
                                                  paper_author_gate = gate)
        with patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", True), \
             patch.object(config, "PARADIGM_DIRECTION_SIGNALS_ENABLED", False):
            stats = await process.run(reference_time=clock)
            self.assertFalse(stats.get("research_stage_interrupted"))
            result, job, _ = await self.publish(process, stats)
        self.assertEqual(sub_call.await_count, len(responses))
        cid = stats["research_campaign"]["campaign_id"]
        with self.store._connect() as conn:
            conn.execute("UPDATE research_campaigns SET updated_at=? WHERE campaign_id=?",
                         ((clock + timedelta(hours=1)).isoformat(), cid))
            rows = {fp: json.loads(raw) for fp, raw in conn.execute(
                "SELECT fingerprint,receipt FROM work_reviews WHERE campaign=?", (cid,))}
        self.store = ParadigmStore(self.path / "state.db")
        return rows, result, job, main_call.await_count

    async def test_new_peer_finds_old_unverified_proposal_without_publishing_it(self):
        first = NOW - timedelta(weeks=8)
        old, trial = proposal(101), proposal(102, trial=True)
        for paper in (old, trial):
            paper.published_at = (first - timedelta(days=1)).isoformat()
        rows, result, job, calls = await self.run_week([old, trial], first)
        self.assertFalse(calls)
        self.assertFalse(job.candidates)
        self.assertIn("trial_lead", rows[trial.fingerprint]["technical_watch"]["basis"])
        self.assertIn("selective latent routing", rows[old.fingerprint]["technical_watch"]["terms"])
        self.assertIn(rows[old.fingerprint]["outcome"], {"identity_wait", "identity_retry"})
        self.store.observe_origins([origin(i) for i in range(20)])
        peer = proposal(103)
        found = self.store.revisit_origins(set(), 3, reference_time=NOW, incoming=[peer])
        self.assertEqual(found[0].fingerprint, old.fingerprint)
        self.assertEqual(found[0].published_at, old.published_at)
        self.assertNotIn("event_recall_key", found[0].raw)
        mirror = copy.deepcopy(old)
        mirror.title = "Selective latent routing for another task"
        untouched = self.store.revisit_origins(set(), 3, reference_time=NOW, incoming=[mirror])
        self.assertNotIn(old.fingerprint, {i.fingerprint for i in untouched})
        rows, _, job, calls = await self.run_week([peer], NOW)
        self.assertFalse(calls)
        self.assertFalse(job.candidates)
        self.assertIn("prior_technical_work", rows[peer.fingerprint]["technical_watch"]["basis"])
        self.assertNotIn("team_basis", rows[peer.fingerprint])
        self.assertIn(old.fingerprint, rows)
        self.assertIn(rows[peer.fingerprint]["work_id"], rows[old.fingerprint]["technical_watch"]["recalled_by"])
        revised = copy.deepcopy(old)
        revised.summary = "A revised edition without the original intervention."
        self.store.observe_origins([revised])
        # Normal background rotation may still read the new version. The
        # old version's special priority must not travel with it.
        with self.store._connect() as conn:
            priority = self.store._watched_origins(conn, [peer], set(), NOW + timedelta(weeks=1), 3)
        self.assertNotIn(old.fingerprint, {p.fingerprint for p in priority})

    async def test_joint_opportunity_survives_restart_and_weekly_publication(self):
        # Both individual screenings stopped at observe. Simulate a week
        # whose clock ended after screening, before their first joint turn.
        earlier = Joint()
        earlier.store, earlier.path = self.store, self.path / "state.db"
        with research_window(NOW, lookback_days=7):
            pair = earlier.start([proposal(i, verified=True) for i in (131, 132)])
            await earlier.screen_only(pair, payload(TERMS, changes={"controlled_validation": "result_only"}),
                                      payload(TERMS, changes={"mechanism_is_specific": "partial"}))
            await earlier.run_service(earlier.process(), seconds=-1)
            earlier.close_batch()
        self.store = earlier.store
        rows, result, job, calls = await self.run_week([], NOW + timedelta(days=2), joint(pair))
        self.assertEqual(calls, 1)
        route, = job.candidates
        self.assertTrue(joint_opportunity(route, route.evidence, final=True))
        self.assertEqual(result["result_kind"], "weekly_memo")
        for paper in pair:
            self.assertIn(paper.url, Path(result["report_path"]).read_text())

    async def test_identity_recovery_enters_screen_then_cross_week_memo_and_replay(self):
        old = proposal(111, trial=True)
        old.published_at = (NOW - timedelta(weeks=3)).isoformat()
        rows, _, job, calls = await self.run_week([old], NOW - timedelta(weeks=2))
        self.assertFalse(calls)
        self.assertFalse(job.candidates)
        self.assertIn("trial_lead", rows[old.fingerprint]["technical_watch"]["basis"])
        first, second = [proposal(i, trial=True, verified=True) for i in (111, 112)]
        first.published_at = old.published_at
        second.published_at = (NOW - timedelta(days=1)).isoformat()
        for week, paper in [(1, first), (0, second)]:
            answers = [{"decisions": [{"fingerprint": paper.fingerprint, "decision": "full_review"}]},
                       payload(TERMS, function=FUNCTION)]
            if week == 0:
                answers.append(joint([first, second]))
            rows, result, job, calls = await self.run_week([paper], NOW - timedelta(weeks=week), *answers)
            self.assertEqual(rows[paper.fingerprint]["outcome"], "selected")
            self.assertEqual(calls, 1 - week)
        route, = job.candidates
        self.assertEqual(len(supported_origins(route)), 2)
        for p in (first, second):
            self.assertIn(p.url, Path(result["report_path"]).read_text())
        replay = subprocess.run([sys.executable, "scripts/replay_agenda.py", str(self.path / "state.db"),
                                 "--batches", "3", "--verify", "--find", "selective latent routing"],
                                text = True, capture_output=True)
        self.assertEqual(replay.returncode, 0, replay.stderr[ - 700:] + replay.stdout[ - 500:])
        latest, mid, initial = [json.loads(row) for row in replay.stdout.splitlines() if row.startswith("{")]
        self.assertTrue(initial["trace"][0]["observed_review"]["technical_watch"])
        self.assertTrue(latest["observed_routes"][route.key]["delivered"])
        self.assertEqual(latest["observed_direction_reviews"][0]["status"], "queued")


class Joint(unittest.IsolatedAsyncioTestCase):
    setUp = direction.DirectionReview.setUp
    start = direction.DirectionReview.start
    process = direction.DirectionReview.process
    close_batch = direction.DirectionReview.close_batch
    screen_only = direction.DirectionReview.screen_only
    run_service = direction.DirectionReview.run_service

    async def test_complementary_controls_buy_one_review_and_a_real_deep_turn(self):
        papers = self.start([proposal(i, verified=True) for i in (221, 222)])
        await self.screen_only(papers, payload(TERMS, changes={"controlled_validation": "result_only"}),
                               payload(TERMS, changes={"mechanism_is_specific": "partial"}))
        obj = self.process(joint(papers))
        obj.paper_author_gate = obj.analyzer.paper_author_gate = PaperAuthorGate(request_limit=0)
        with patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", True):
            service = await self.run_service(obj)
            self.assertEqual(service["research_service"]["direction_reviews"], {"queued": 1})
            self.assertEqual(self.call.await_count, 1)
            obj._deep_analyze_in_batches.assert_awaited_once()
            value, = self.store.load_pending_deep_candidates()
            self.assertTrue(all(p.raw["research_focus"]["decision"] == "watch" for p in value.evidence))
            self.assertTrue(joint_opportunity(value, value.evidence))
            self.assertFalse(joint_opportunity(value, value.evidence[:1]))
            stale = copy.deepcopy(value)
            stale.evidence[0].source_revision = "new"
            self.assertFalse(joint_opportunity(stale, stale.evidence))
            for indices in ([0], [0, 1]):
                candidate = copy.deepcopy(value)
                client, send = client_for(synthesis_payload(indices))
                await ParadigmSynthesizer(client=client, model="offline").run([candidate])
                score_candidate(candidate)
                self.assertEqual(send.await_count, 1)
                self.assertEqual(is_reportable(candidate), len(indices) == 2)

    async def test_final_single_origin_observation_can_fill_a_later_screens_gap(self):
        old, = self.start([proposal(231, verified=True)], weeks=1)
        await self.screen_only([old], payload(TERMS, observe=False))
        prior, = self.store.load_pending_deep_candidates()
        answer = synthesis_payload([0])
        for r in answer["rubric_answers"]:
            if r["criterion_id"] in {"controlled_validation", "current_work_intervention"}:
                r["answer"] = "unknown"
        client, _ = client_for(answer)
        await ParadigmSynthesizer(client=client, model="offline").run([prior])
        score_candidate(prior)
        self.assertEqual(prior.status, "observe")
        self.store.save_candidates([prior])
        self.store.campaigns.include(self.campaign.campaign_id, "deep",
            [(prior.key, _deep_checkpoint_input_signature(prior), prior.to_dict())])
        self.close_batch()
        fresh = self.start([proposal(232, verified=True)])
        obj = await self.screen_only(fresh, payload(TERMS))
        plan, =plan_reviews(self.store, self.campaign, obj.analyzer)
        self.assertEqual(set(plan["stages"].values()), {"deep", "origin"})
        self.assertIn("controlled_validation", plan["check"])

    async def test_time_deferred_single_paper_remains_a_peer_not_a_new_publication(self):
        old, = self.start([proposal(241, verified=True)], weeks=1)
        old.published_at = (NOW - timedelta(days=90)).isoformat()
        old = self.store.observe_origins([old])[0][0]
        await self.screen_only([old], payload(TERMS, observe=False))
        prior, = self.store.load_pending_deep_candidates()
        client, _ = client_for(synthesis_payload([0]))
        await ParadigmSynthesizer(client=client, model="offline").run([prior])
        score_candidate(prior)
        self.store.save_candidates([prior])
        self.store.campaigns.include(self.campaign.campaign_id, "deep",
            [(prior.key, _deep_checkpoint_input_signature(prior), prior.to_dict())])
        self.close_batch()
        fresh = self.start([proposal(242, verified=True)])
        obj = await self.screen_only(fresh, payload(TERMS, changes={"controlled_validation": "result_only"}))
        plan, = plan_reviews(self.store, self.campaign, obj.analyzer)
        self.assertEqual(plan["stages"][old.fingerprint], "deep")
        self.assertIn("controlled_validation", plan["check"])
        self.assertFalse(self.store.load_pending_deep_candidates())

    async def test_free_form_check_list_does_not_authorize_a_joint_screen(self):
        pair = self.start([proposal(i, verified=True) for i in (251, 252)])
        obj = self.process(joint(pair))
        with patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", True):
            with self.assertRaisesRegex(ValueError, "取材"):
                await obj.analyzer.review_direction(pair, ["controlled_validation"])
        self.call.assert_not_awaited()
