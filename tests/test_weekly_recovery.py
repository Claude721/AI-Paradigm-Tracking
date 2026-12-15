"""Production-path regression fixtures; no remote services or wall-clock windows."""
import time
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import httpx

import config
from paradigms.paper_author_gate import PaperAuthorGate, VERIFIED_COLLECTIVE
from reports.paradigm_generator import _publication_route_violations
from run_audit import run_audit
from tests import test_weekly_publication as weekly
from tests.test_paradigm_pipeline import candidate
from tests.test_v0_delivery import NOW, batch, origin


class PublicationRetryTests(unittest.IsolatedAsyncioTestCase):
    setUp = weekly.WeeklyPublicationTests.setUp
    process = weekly.WeeklyPublicationTests.process
    generator = weekly.WeeklyPublicationTests.generator
    publish = weekly.WeeklyPublicationTests.publish
    distinct_process = weekly.WeeklyPublicationTests.distinct_process

    async def excluded(self):
        process, _ = self.distinct_process(fail=-1)
        for paper, name, identifier in zip(process.discovery.run.return_value.origins,
                ("ReMemSplat", "F²Edit"), ("2612.17335", "2612.13358")):
            paper.title, paper.url = name, "https://arxiv.org/abs/" + identifier
            paper.raw["origin_kind"] = "paper"
        stats = await process.run(reference_time=NOW)
        self.assertEqual(len(process.pending_delivery), 3)
        generator = self.generator()
        def draft(date, item, **kw):
            if item.evidence[0].title in {"ReMemSplat", "F²Edit"}:
                raise ValueError("legacy writer error")
            return weekly.prose(item)
        generator._draft_one_route.side_effect = draft
        result, job, _ = await self.publish(process, stats, generator)
        self.assertEqual(len(job.candidates), 1)
        return set(result["publication_excluded"])

    async def test_rememsplat_and_f2edit_reuse_only_current_unpublished_checkpoints(self):
        keys = await self.excluded()
        for day in (2, 3):
            process = self.process(batch([]))
            process.synthesizer.run = AsyncMock(side_effect=AssertionError("no second synthesis"))
            with patch.object(config, "PARADIGM_RESEARCH_REFRESH_LIMIT", 0):
                stats = await process.run(reference_time=NOW + timedelta(days=day))
            self.assertFalse(stats.get("research_stage_interrupted"))
            self.assertEqual(set(stats["publication_retries"]), keys if day == 2 else set())
            self.assertEqual({item.key for item in process.pending_delivery}, keys if day == 2 else set())
            process.synthesizer.run.assert_not_awaited()
            result, job, generator = await self.publish(process, stats)
            self.assertEqual(generator._draft_one_route.await_count, 2 if day == 2 else 0)
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*), COUNT(DISTINCT paradigm_key) FROM report_deliveries").fetchone(), (3, 3))

    async def test_expired_failures_do_not_borrow_old_window(self):
        await self.excluded()
        process = self.process(batch([]))
        with patch.object(config, "PARADIGM_RESEARCH_REFRESH_LIMIT", 0):
            stats = await process.run(reference_time=NOW + timedelta(days=8))
        self.assertEqual(stats["publication_retries"], [])
        self.assertFalse(process.pending_delivery)

    async def test_new_source_version_does_not_inherit_writer_retry(self):
        keys = await self.excluded()
        old = self.store.load_candidate_snapshots(keys)[0]
        revised = old.evidence[0]
        revised.summary = "A new version with materially different research evidence."
        self.store.observe_origins([revised])
        self.assertFalse(self.store.candidate_inputs_current(old))
        with patch.object(config, "PARADIGM_RESEARCH_REFRESH_LIMIT", 0):
            stats = await self.process(batch([])).run(reference_time=NOW + timedelta(days=2))
        self.assertEqual(set(stats["publication_retries"]), keys - {old.key})

    async def test_interrupted_discovery_can_still_write_valid_checkpoints(self):
        keys = await self.excluded()
        process = self.process(batch([]))
        process.discovery.run.side_effect = RuntimeError("offline outage")
        stats = await process.run(reference_time=NOW + timedelta(days=2))
        self.assertTrue(stats["research_stage_interrupted"])
        self.assertEqual(set(stats["publication_retries"]), keys)
        _, job, _ = await self.publish(process, stats)
        self.assertEqual({item.key for item in job.candidates}, keys)

    async def test_author_hold_rotates_without_counting_as_research(self):
        papers, _, _ = self.store.observe_origins([origin(1), origin(2)])
        for index, paper in enumerate(papers):
            item = candidate([paper])
            item.key = f"pending-{index}"
            item.status = "pending_deep"
            self.store.save_candidates([item])
        visits = []
        for day in (0, 1):
            process = self.process(batch([]))
            process.paper_author_gate = PaperAuthorGate(transport=httpx.MockTransport(lambda req: httpx.Response(404)))
            with patch.object(config, "PARADIGM_RESEARCH_REFRESH_LIMIT", 1):
                stats = await process.run(reference_time=NOW + timedelta(days=day))
            visits.extend(stats["paper_author_deferred_routes"])
            self.assertEqual(stats["research_campaign"]["deep_unattempted"], 1)
            self.assertEqual(stats["research_campaign"]["deep_completed"], 0)
            await self.publish(process, stats)
        self.assertEqual(set(visits), {"pending-0", "pending-1"})

    async def test_rememsplat_name_optional_bad_link_still_blocked_and_audited(self):
        process = self.process(accepted=True)
        await process.run(reference_time=NOW)
        item, = process.pending_delivery
        text = weekly.prose(item).replace("A. Researcher", "KAIST AI 团队")
        self.assertFalse(_publication_route_violations(text, item))
        generator = weekly.ParadigmReportGenerator(self.path, client=False)
        plain = text.replace("### ", "## ").replace("**讨论势能判断：**", "讨论势能判断：")
        plain = plain.replace(f"[一手原文]({item.evidence[0].url})", "")
        generator._request_markdown = AsyncMock(return_value=plain)
        value = await generator._draft_one_route("offline", item, index=1, total=1)
        self.assertFalse(_publication_route_violations(value, item))
        self.assertIn(item.evidence[0].url, value)
        generator._request_markdown.return_value = plain + " [引用](https://not-grounded.invalid/hidden)"
        with self.assertRaises(ValueError):
            await generator._draft_one_route("offline", item, index=1, total=1)
        events = [e for e in run_audit.events if e["stage"] == "weekly_route_validation"]
        self.assertEqual([e["status"] for e in events], ["draft_1", "draft_2"])
        self.assertIn("未溯源链接", str(events))
        self.assertNotIn("not-grounded.invalid", str(events))


class CollectiveTests(unittest.IsolatedAsyncioTestCase):
    async def check_team(self, *, owner="Tencent-Hunyuan", target="2610.36729", cap=2, allow=True,
                         team="Tencent Hy Visual Generation Team", title="Hy-Nomas: Interactive World Generation",
                         readme_status=200):
        paper = origin()
        paper.title = "Hy-Nomas: Interactive World Generation"
        paper.url = "https://arxiv.org/abs/2610.36729"
        paper.authors = ["Tencent Hy Visual Generation Team"]
        paper.raw = {"arxiv_id": "2610.36729v1", "all_authors": ["Qiaoling Chen", "Jiaxiang Cheng"]}
        def respond(request):
            if request.url.host == "arxiv.org":
                return httpx.Response(200, text=f'<title>{title}</title><span class="ltx_creator">'
                    f'<span class="ltx_personname">{team}</span></span><div class="ltx_abstract">'
                    + "x" * 9000 + f'</div><a href="https://github.com/{owner}/Hy-Nomas">Code</a>')
            self.assertEqual(str(request.url), "https://raw.githubusercontent.com/Tencent-Hunyuan/Hy-Nomas/main/README.md")
            return httpx.Response(readme_status, text=f'<a href="https://arxiv.org/abs/{target}"><b>Technical Report</b></a>')
        gate = PaperAuthorGate(request_limit=cap, transport=httpx.MockTransport(respond),
                               allow_team_repository=allow)
        await gate.check([paper], time.monotonic() + 4)
        return gate, paper

    async def test_hy_nomas_collective_not_a_person(self):
        gate, paper = await self.check_team()
        self.assertTrue(gate.admits(paper))
        self.assertEqual(gate.result(paper)["basis"], VERIFIED_COLLECTIVE)
        self.assertNotIn("author", gate.result(paper))
        self.assertNotIn("author_affiliations", paper.raw)
        self.assertEqual(gate.requests, 2)

    async def test_repository_cooldown_does_not_stop_arxiv_or_rebuy_its_header(self):
        from tests.test_paper_author_gate import page
        gate, paper = await self.check_team(readme_status=429, cap=3)
        self.assertEqual(gate.result(paper)["reason"], "team_readme_http_429")
        peer = origin(2)
        gate.transport = httpx.MockTransport(lambda request: httpx.Response(200, text=page(peer)))
        await gate.check([paper, peer], time.monotonic()+5)
        self.assertFalse(gate.admits(paper))
        self.assertTrue(gate.admits(peer))
        self.assertEqual(gate.requests, 3)

    async def test_hy_nomas_requires_reciprocal_exact_work_and_shared_request_cap(self):
        for changes in ({"owner": "Tencent-Hunyuan-copy"}, {"team": "Another Team"},
                        {"target": "2610.367290"}, {"title": "Other report"}, {"cap": 1}):
            with self.subTest(changes=changes):
                gate, paper = await self.check_team(**changes)
                self.assertFalse(gate.admits(paper))
                self.assertLessEqual(gate.requests, changes.get("cap", 2))

    async def test_restricted_sample_does_not_fetch_repository(self):
        gate, paper = await self.check_team(allow=False)
        self.assertFalse(gate.admits(paper))
        self.assertEqual(gate.requests, 1)

    async def test_original_names_require_a_fresh_individual_binding(self):
        paper = origin()
        paper.authors = ["Collective Research Team"]
        paper.raw["all_authors"] = ["Qiaoling Chen"]
        for author, expected in (("Qiaoling Chen", True), ("Someone Else", False)):
            html = (f'<title>{paper.title}</title><div class="ltx_creator">'
                    f'<span class="ltx_personname">{author}</span>'
                    '<span class="ltx_affiliation">Tencent</span></div><div class="ltx_abstract">')
            gate = PaperAuthorGate(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=html)))
            await gate.check([paper], time.monotonic() + 4)
            self.assertEqual(gate.admits(paper), expected)
