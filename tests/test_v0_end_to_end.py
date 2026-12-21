"""V5 continuity across interrupted campaigns, busy queues and weekly publication."""
from datetime import timedelta
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import AsyncMock, patch

import config
import main
from database.direction_review import plan_reviews
from paradigms.analyzer import ParadigmAnalyzer, ParadigmSynthesizer
from paradigms.evidence_association import supported_origins
from paradigms.mechanism_history import records
from paradigms.paper_author_gate import PaperAuthorGate
from tests.test_agenda_budget import comparison
from tests import test_direction_review as direction, test_weekly_publication as weekly
from tests import test_publication_artifact_isolation as artifacts
from tests import test_v0_delivery as fixture
from tests.test_direction_review import item, payload, TERMS, ALTERNATE, FUNCTION, joint
from tests.test_production_failure_regressions import client_for, synthesis_payload
from tests.test_research_service import Clock


class Revisit(unittest.IsolatedAsyncioTestCase):
    setUp = direction.DirectionReview.setUp
    start = direction.DirectionReview.start
    process = direction.DirectionReview.process
    screen_only = direction.DirectionReview.screen_only
    run_service = direction.DirectionReview.run_service
    close_batch = direction.DirectionReview.close_batch

    async def test_later_paper_does_not_displace_unserved_comparison(self):
        papers = self.start([item(1), item(2)], weeks=1)
        await self.screen_only(papers, payload(TERMS), payload(TERMS))
        await self.run_service(self.process(), seconds=-1)
        self.close_batch()
        incoming = self.start([item(3)])
        obj = await self.screen_only(incoming, payload(TERMS))
        plan, = plan_reviews(self.store, self.campaign, obj.analyzer)
        self.assertEqual({p["url"] for p in plan["sources"]}, {p.url for p in papers})

    async def test_closed_pair_cannot_hide_an_unserved_work(self):
        papers = self.start([item(i) for i in range(3)], weeks=1)
        obj = await self.screen_only(papers, *(payload(TERMS) for _ in papers))
        first, = plan_reviews(self.store, self.campaign, obj.analyzer)
        await self.run_service(self.process({"relation": "uncertain"}))
        self.assertFalse(plan_reviews(self.store, self.campaign, obj.analyzer))
        self.close_batch()
        self.start([])
        second, = plan_reviews(self.store, self.campaign, obj.analyzer)
        self.assertEqual({p["url"] for p in first["sources"] + second["sources"]},
                         {p.url for p in papers})

    async def test_completed_screen_survives_superseded_campaign(self):
        previous, pending = self.start([item(4), item(40)], weeks=1)
        # Simulate process loss between the single-origin commit and the next
        # batch reconciliation. An unvisited peer must remain pending.
        await self.process(payload(TERMS))._analyze_origins_in_batches([previous], time.monotonic()+5)
        self.store.campaigns.supersede(self.campaign.campaign_id)
        self.assertEqual(self.store.campaigns.pending_keys(self.campaign.campaign_id, "origin"),
                         {pending.fingerprint})
        with self.store._connect() as conn:
            conn.execute("UPDATE research_stage_cache SET created_at=? WHERE stage='mechanism-history-v1'",
                         ((self.campaign.reference_time + timedelta(hours=1)).isoformat(),))
        fresh = self.start([item(5)])
        obj = await self.screen_only(fresh, payload(TERMS))
        plan, = plan_reviews(self.store, self.campaign, obj.analyzer)
        self.assertEqual({p["url"] for p in plan["sources"]}, {p.url for p in [previous, *fresh]})

    async def test_completed_work_does_not_spend_the_only_reading_slot(self):
        completed, = self.start([comparison(31)])
        await self.screen_only([completed], payload(TERMS))
        incoming = comparison(32)
        incoming.published_at = (direction.NOW - timedelta(days=2)).isoformat()
        process = self.process()
        process.paper_author_gate = PaperAuthorGate(request_limit=0)
        process.high_signal_discovery_lookback_days = 30
        with patch.object(config, "PARADIGM_RESEARCH_ORIGIN_LIMIT", 1):
            selected = await process._select_origin_scope([completed, incoming], time.monotonic()+10, {})
        self.assertEqual([p.url for p in selected], [incoming.url])
        self.assertEqual(process._review_rows[completed.fingerprint]["outcome"], "already_screened")
        completed.raw["event_recall_key"] = "a" * 64
        self.assertTrue(await process._select_origin_scope([completed], time.monotonic()+10, {}))
        completed.raw.pop("event_recall_key")
        completed.summary += " Revised evidence."
        self.assertTrue(await process._select_origin_scope([completed], time.monotonic()+10, {}))

    async def test_busy_discovery_still_visits_carried_comparison(self):
        papers = self.start([item(6), item(7)], weeks=1)
        await self.screen_only(papers, payload(TERMS), payload(TERMS))
        await self.run_service(self.process(), seconds=-1)
        self.close_batch()
        origins = self.start([item(i) for i in range(10, 36)])
        obj = self.process(joint(papers))
        clock = Clock()

        async def busy(group, *args, **kwargs):
            clock.advance(8)
            return [], 0, 0, 0, list(group), {}, [], []

        obj._analyze_origins_in_batches = AsyncMock(side_effect=busy)
        with patch.object(config, "PARADIGM_ANALYSIS_BATCH_SIZE", 1):
            result = await obj._service_research_lanes(origins, [], clock()+90, 20,
                candidate_keys=set(), stats={}, clock=clock)
        self.assertGreater(obj._analyze_origins_in_batches.await_count, 0)
        self.assertEqual(result["research_service"]["direction_reviews"], {"queued": 1})
        obj._deep_analyze_in_batches.assert_awaited_once()
        candidate, = obj._deep_analyze_in_batches.await_args.args[0]
        self.assertEqual({p.url for p in candidate.evidence}, {p.url for p in papers})
        self.assertEqual(self.call.await_count, 1)

    async def test_old_pair_without_opportunity_cannot_block_a_new_eligible_peer(self):
        pair = self.start([item(71), item(72)], weeks=1)
        await self.screen_only(pair, payload(TERMS), payload(TERMS))
        await self.run_service(self.process(), seconds=-1)
        self.close_batch()
        incoming = comparison(73)
        incoming.summary = ("We introduce a retrieval rule that selects stored entries by similarity. "
                            "In experiments, our method achieves 81% accuracy versus 59% for the baseline.")
        papers = self.start([incoming])
        process = self.process(payload(TERMS), {"relation": "uncertain"})
        with patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", True):
            result = await self.run_service(process, papers)
        self.assertEqual(result["research_service"]["direction_reviews"],
                         {"opportunity_watch": 1, "uncertain": 1})
        self.assertEqual(self.call.await_count, 2)
        self.assertIn(incoming.summary, self.call.await_args.kwargs["messages"][0]["content"])


class Publication(unittest.IsolatedAsyncioTestCase):
    setUp = weekly.WeeklyPublicationTests.setUp
    process = weekly.WeeklyPublicationTests.process
    generator = weekly.WeeklyPublicationTests.generator
    publish = weekly.WeeklyPublicationTests.publish
    distinct_process = weekly.WeeklyPublicationTests.distinct_process

    async def test_changed_judgment_cannot_be_sent_from_a_frozen_job(self):
        _, generator, job, _ = await artifacts.PublicationArtifactTests.sealed(self, total=3)
        bad = job.candidates[0]
        changed, = self.store.load_candidate_snapshots([bad.key])
        changed.technical_explanation = "新版本缩小了技术的适用范围。"
        self.store.save_candidates([changed])
        generator._draft_one_route.reset_mock()
        with patch.object(config, "EMAIL_PUSH_ENABLED", False), patch.object(
                weekly.run_audit, "write", return_value={"audit_markdown_path": "offline.md"}):
            result = await main._deliver_paradigm_job(self.store, generator, job, recovered=True)
        self.assertEqual(result["published_route_count"], 2)
        self.assertIn(bad.key, result["publication_excluded"])
        generator._draft_one_route.assert_not_awaited()

    async def test_late_change_during_render_cannot_be_confirmed(self):
        _, generator, job, _ = await artifacts.PublicationArtifactTests.sealed(self, total=3)
        render = generator.generate
        bad = job.candidates[0]

        async def change_during_render(*args, **kwargs):
            path = await render(*args, **kwargs)
            changed, = self.store.load_candidate_snapshots([bad.key])
            changed.technical_explanation = "新对照限制了可迁移的场景。"
            self.store.save_candidates([changed])
            return path

        generator.generate = change_during_render
        result, sender = await artifacts.PublicationArtifactTests.deliver(self, generator, job)
        sender.assert_awaited_once()
        self.assertEqual(result["published_route_count"], 2)
        self.assertIn(bad.key, result["publication_excluded"])
        self.assertNotIn(bad.evidence[0].url, Path(result["report_path"]).read_text())

    async def test_same_key_same_original_new_conclusion_only_excludes_changed_route(self):
        process, _ = self.distinct_process(total=3, fail=-1)
        stats = await process.run(reference_time=fixture.NOW)
        generator = self.generator()
        bad = process.pending_delivery[0]

        async def draft(date, item, **kwargs):
            if item.key == bad.key:
                changed, = self.store.load_candidate_snapshots([bad.key])
                changed.technical_explanation = "新研究已修正该结论。"
                self.store.save_candidates([changed])
            return weekly.prose(item)

        generator._draft_one_route.side_effect = draft
        result, job, _ = await self.publish(process, stats, generator)
        self.assertEqual(result["publication_excluded"], {bad.key: "PublicationCheckpointChanged"})
        self.assertEqual(len(job.candidates), 2)
        self.assertEqual(self.store.load_candidate_snapshots([bad.key])[0].technical_explanation,
                         "新研究已修正该结论。")
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM report_deliveries").fetchone()[0], 2)
            self.assertFalse(conn.execute("SELECT last_reported_signature FROM paradigms WHERE paradigm_key=?",
                                          (bad.key,)).fetchone()[0])

    async def test_two_weeks_observations_to_review_to_rendered_and_confirmed_memo(self):
        old, new = comparison(101), comparison(102)
        self.enterContext(patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", True))
        self.enterContext(patch.object(config, "PARADIGM_DIRECTION_SIGNALS_ENABLED", False))
        for week, paper, terms in [(1, old, TERMS), (0, new, ALTERNATE)]:
            reference = direction.NOW - timedelta(weeks=week)
            paper.published_at = (reference - timedelta(days=1)).isoformat()
            paper.summary = (f"We introduce a retrieval rule that selects stored entries by similarity on task {week}. "
                             "In experiments, our method achieves 81% accuracy versus 59% for the baseline.")
            process = self.process(fixture.batch([paper] if week else [old, paper]))
            process.enricher.paper_stories = None
            process.paper_author_gate = gate = PaperAuthorGate(self.store.campaigns, request_limit=0)
            responses = [{"decisions": [{"fingerprint": paper.fingerprint, "decision": "full_review"}]},
                         payload(terms, function=FUNCTION)]
            if not week:
                responses.append(joint([old, new]))
            sub, sub_call = client_for(*responses)
            process.analyzer = ParadigmAnalyzer(client=sub, model="offline", enable_batch_prefilter=True,
                stage_cache=self.store.campaigns, paper_author_gate=gate)
            main, main_call = client_for(synthesis_payload([0, 1]))
            process.synthesizer = ParadigmSynthesizer(client=main, model="offline",
                allow_partial_sources=True, paper_author_gate=gate)
            stats = await process.run(reference_time=reference)
            result, job, _ = await self.publish(process, stats)
            key = stats["research_campaign"]["campaign_id"]
            with self.store._connect() as conn:
                conn.execute("UPDATE research_campaigns SET updated_at=? WHERE campaign_id=?",
                             ((reference + timedelta(hours=1)).isoformat(), key))
                self.assertEqual([r["decision"] for r in records(conn, campaign=key)
                                  if r["kind"] == "origin"], ["observe"])
            self.assertEqual(sub_call.await_count, len(responses))
            self.assertEqual(main_call.await_count, 0 if week else 1)
            if week:
                self.assertEqual(result["result_kind"], "weekly_receipt")
                self.assertFalse(job.candidates)
        self.assertEqual(result["result_kind"], "weekly_memo")
        candidate, = job.candidates
        self.assertEqual(len(supported_origins(candidate)), 2)
        body = Path(result["report_path"]).read_text()
        for paper in (old, new):
            self.assertIn(paper.url, body)
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("SELECT paradigm_key,report_signature FROM report_deliveries").fetchall(),
                             [(candidate.key, candidate.report_signature)])
        replay = subprocess.run([sys.executable, "scripts/replay_agenda.py", str(self.path / "state.db"),
                                 "--batches", "2", "--verify", "--find", "stored representation"],
                                text=True, capture_output=True)
        self.assertEqual(replay.returncode, 0, replay.stderr + replay.stdout[-1200:])
        latest, first = [json.loads(line) for line in replay.stdout.splitlines() if line.startswith("{")]
        self.assertEqual(latest["observed_outcomes"]["already_screened"], 1)
        self.assertFalse(first["observed_direction_reviews"])
        self.assertTrue(latest["observed_routes"][candidate.key]["delivered"])
