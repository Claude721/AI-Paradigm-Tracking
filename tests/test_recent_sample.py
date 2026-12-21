"""Injected clock, mocked HTTP/LLM only: recent sample and publication semantics."""
import json
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from runtime_clock import research_window
from sources.hf_papers_source import HuggingFacePapersSource
from paradigms.discovery import _raw_to_origin, _hf_to_support
from scripts.one_route_check import _official_origin, _require_recent_primary, _write_sample_review

NOW = datetime(2026, 10, 14, 2, tzinfo=timezone.utc)
ARTICLE = "https://www.anthropic.com/research/offline-sample"
INDEX = "https://www.anthropic.com/research"


class PublicationDateTests(unittest.TestCase):
    def parse(self, paper_date, *, featured="2026-10-13T12:00:00Z"):
        paper = {"id": "2610.00001", "title": "Offline mechanism", "summary": "Facts", "authors": [],
                 "submittedOnDailyAt": featured}
        if paper_date is not None:
            paper["publishedAt"] = paper_date
        with research_window(NOW, lookback_days=3):
            return HuggingFacePapersSource(lookback_days=3)._parse([{"paper": paper, "publishedAt": paper_date}])

    def test_recent_feature_does_not_make_old_paper_recent(self):
        self.assertEqual(self.parse("2026-10-09T12:00:00Z"), [])

    def test_primary_and_platform_dates_stay_separate(self):
        rows = self.parse("2026-10-12T12:00:00Z")
        self.assertEqual(_raw_to_origin(rows[0]).published_at, "2026-10-12T12:00:00Z")
        self.assertEqual(_hf_to_support(rows[0]).published_at, "2026-10-13T12:00:00Z")
        self.assertEqual(rows[0].extra["date_basis"], "paper_published")

    def test_missing_or_bad_primary_date_is_not_replaced_by_feature(self):
        for date in (None, "", "not-a-date"):
            with self.subTest(date=date):
                rows = self.parse(date)
                self.assertEqual(rows[0].created_at, "")
                self.assertEqual(rows[0].extra["date_basis"], "unknown")
                with self.assertRaises(ValueError):
                    _require_recent_primary(_raw_to_origin(rows[0]), NOW, 3)

    def test_future_primary_is_not_current_research(self):
        self.assertEqual(self.parse("2026-10-15T00:00:00Z"), [])

    def test_window_is_exact_and_uses_injected_time(self):
        edge = NOW - timedelta(days=3)
        _require_recent_primary(SimpleNamespace(published_at=edge.isoformat()), NOW, 3)
        for date in (edge - timedelta(seconds=1), NOW + timedelta(seconds=1)):
            with self.assertRaises(ValueError):
                _require_recent_primary(SimpleNamespace(published_at=date.isoformat()), NOW, 3)


class OfficialSampleTests(unittest.IsolatedAsyncioTestCase):
    async def probe(self, *, article_date="2026-10-12T09:30:00Z", listed=True, modified=None):
        paths = []
        index = f'<html><a href="{ARTICLE}">A new mechanism</a></html>' if listed else '<html><a href="/research/other">Other</a></html>'
        dates = f'<meta property="article:published_time" content="{article_date}">' if article_date else ""
        if modified:
            dates += f'<meta property="article:modified_time" content="{modified}">'
        article = '<html><head><title>A new mechanism</title>' + dates + '</head><body><article>' + ("Technical source facts. " * 40) + '</article></body></html>'
        async def get(client, url):
            paths.append(url)
            return httpx.Response(200, text=index if url == INDEX else article, request=httpx.Request("GET", url))
        with patch("sources.document_limits.bounded_document_get", new=AsyncMock(side_effect=get)):
            with research_window(NOW, lookback_days=3):
                origin = await _official_origin(ARTICLE, NOW, 3)
        return origin, paths

    async def test_exact_registered_link_and_production_parser_before_model(self):
        origin, paths = await self.probe()
        self.assertEqual(paths, [INDEX, ARTICLE])
        self.assertEqual(origin.url, ARTICLE)
        self.assertEqual(origin.organization, "Anthropic")
        self.assertTrue(origin.raw["document_excerpt"])
        self.assertEqual(origin.published_at, "2026-10-12T09:30:00+00:00")

    async def test_unlisted_old_or_modified_only_material_not_paid(self):
        for kwargs in ({"listed": False}, {"article_date": "2026-10-09T09:30:00Z"},
                       {"article_date": "", "modified": "2026-10-13T12:00:00Z"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                await self.probe(**kwargs)

    async def test_arbitrary_or_credential_url_never_accessed(self):
        with patch("sources.document_limits.bounded_document_get", new=AsyncMock()) as get:
            for url in ("https://unregistered.example/research/paper", "http://www.anthropic.com/research/a",
                        "https://user:private@www.anthropic.com/research/a", ARTICLE + "?Signature=x",
                        "https://www.anthropic.com/research/a#x", "https://127.0.0.1/research/a"):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    await _official_origin(url, NOW, 3)
            get.assert_not_awaited()


class SampleReviewTests(unittest.TestCase):
    def result(self):
        return {"status": "screening_closed", "lookback_days": 3,
                "primary": {"title": "原点", "url": ARTICLE, "published_at": "2026-10-12"},
                "screening_decision": "reject", "screening_reason": "只有局部优化，未改变学习信号。"}

    def test_completed_reject_has_clear_scope_not_weekly_empty_claim(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            _write_sample_review(self.result(), path)
            text = (path / "sample_review.md").read_text()
            self.assertIn("不符合路线准入", text)
            self.assertIn("只有局部优化", text)
            self.assertIn(ARTICLE, text)
            self.assertIn("不推断整个窗口没有重要技术", text)
            for forbidden in ("研究未完成", "阶段性", "待续研"):
                self.assertNotIn(forbidden, text)

    def test_internal_score_is_not_published(self):
        result = self.result()
        result["screening_reason"] = "Rubric 确定性得分 42.1，未达到本阶段阈值 70.0；主要未闭合问题：是否有跨任务验证"
        with tempfile.TemporaryDirectory() as temporary:
            _write_sample_review(result, Path(temporary))
            text = (Path(temporary) / "sample_review.md").read_text()
        self.assertIn("是否有跨任务验证", text)
        for private in ("42.1", "70.0", "Rubric", "得分"):
            self.assertNotIn(private, text)

    def test_execution_failure_never_written_as_completed_conclusion(self):
        result = self.result()
        result["status"] = "failed"
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(ValueError):
                _write_sample_review(result, Path(temporary))
            self.assertEqual(list(Path(temporary).iterdir()), [])


class OfficialBylineTests(unittest.TestCase):
    def parse(self, body, *, url=ARTICLE):
        from sources.priority_research_source import _ArticleParser
        parser = _ArticleParser(url)
        parser.feed('<html><body><main><div class="ArticleDetail-module-scss-module__hash__body-container">' + body + '</div></main></body></html>')
        return parser

    def test_registered_first_italic_signature_is_preserved(self):
        parser = self.parse('<p class="post-footnote"><em>William Zhou, Daniel Freeman</em></p><p>Research body.</p>')
        self.assertEqual(parser.authors, ["William Zhou", "Daniel Freeman"])

    def test_later_notes_plain_prose_and_unregistered_layout_not_authors(self):
        for body, url in (
            ('<p>Introduction</p><p class="post-footnote"><em>William Zhou, Daniel Freeman</em></p>', ARTICLE),
            ('<p class="post-footnote"><em>See our appendix for details.</em></p>', ARTICLE),
            ('<p class="post-footnote"><em>Read Appendix</em></p>', ARTICLE),
            ('<p class="post-footnote"><em>William Zhou, Daniel Freeman</em></p>', "https://unknown.example/research/paper"),
        ):
            with self.subTest(body=body, url=url):
                self.assertEqual(self.parse(body, url=url).authors, [])

    def test_article_signature_does_not_infer_employment_or_paper_roles(self):
        from paradigms.models import EvidenceType, TechnicalEvidence
        from sources.researcher_profile_source import _seed_profiles
        origin = TechnicalEvidence(source="priority-research-page", evidence_type=EvidenceType.TECHNICAL_BLOG,
            title="Official article", url=ARTICLE, authors=["William Zhou", "Daniel Freeman"], organization="Anthropic")
        profiles = _seed_profiles(origin, [], 3)
        self.assertEqual(len(profiles), 2)
        self.assertTrue(all(person.role == "公开署名作者/贡献角色未披露" for person in profiles))
        self.assertTrue(all(person.current_affiliation == "" for person in profiles))

    def test_explicit_author_affiliation_is_still_preserved(self):
        from paradigms.models import EvidenceType, TechnicalEvidence
        from sources.researcher_profile_source import _seed_profiles
        origin = TechnicalEvidence(source="priority-research-page", evidence_type=EvidenceType.TECHNICAL_BLOG,
            title="Official article", url=ARTICLE, authors=["William Zhou"], organization="Publisher",
            raw={"author_affiliations": {"William Zhou": ["Verified employer"]}})
        from paradigms.authorship import source_authorship
        self.assertEqual(source_authorship(origin)[0].affiliations, ("Verified employer",))
        profile = _seed_profiles(origin, [], 3)[0]
        self.assertEqual(profile.current_affiliation, "")
        self.assertTrue(any("本工作署名机构" in note and "Verified employer" in note for note in profile.contact_search_notes))


class SampleDeliveryGateTests(unittest.TestCase):
    def candidate(self, *, formal=False, tier="established", team=False):
        from paradigms.models import ParadigmCandidate, TechnicalEvidence, EvidenceType, ResearcherProfile
        candidate = ParadigmCandidate(key="sample", name="已判断路线", thesis="", problem_shift="", mechanism="",
                                      publisher_tier=tier, is_formal_technical_report=formal)
        candidate.evidence = [TechnicalEvidence(source="priority-research-page", evidence_type=EvidenceType.TECHNICAL_BLOG,
            title="Official article", url=ARTICLE, organization="Anthropic",
            authors=["Anthropic Research Team"] if team else ["William Zhou", "Daniel Freeman"],
            raw={"origin_kind": "technical_report" if formal else "official_model_release"})]
        if not team:
            candidate.researchers = [ResearcherProfile(name="William Zhou", role="公开署名作者/贡献角色未披露")]
        return candidate

    def test_real_case_official_blog_cannot_hide_unverified_people(self):
        from paradigms.models import verified_organization_attribution
        from agents.paradigm_orchestrator import _delivery_profile_ready
        from reports.paradigm_generator import _report_input_violations
        candidate = self.candidate()
        self.assertEqual(verified_organization_attribution(candidate), {})
        self.assertFalse(_delivery_profile_ready(candidate))
        self.assertEqual(_report_input_violations([candidate]), [])

    def test_even_formal_report_cannot_drop_named_unready_person(self):
        from paradigms.models import verified_organization_attribution
        self.assertEqual(verified_organization_attribution(self.candidate(formal=True)), {})

    def test_collective_established_report_exception_is_retained(self):
        from paradigms.models import verified_organization_attribution
        self.assertEqual(verified_organization_attribution(self.candidate(formal=True, team=True))["name"], "Anthropic")
        for tier in ("unknown", "monitored", "verified"):
            self.assertEqual(verified_organization_attribution(self.candidate(formal=True, team=True, tier=tier)), {})

    def test_long_official_source_retains_end_limitations(self):
        from sources.priority_research_source import PriorityResearchPageSource, _ResearchLink
        body = "Opening claim " * 1800 + " Middle experiment " * 1800 + " IMPORTANT_FINAL_LIMITATION: full-system capability not demonstrated."
        html = '<html><head><title>Research</title><meta property="article:published_time" content="2026-10-12T09:30:00Z"></head><body><main>' + body + '</main></body></html>'
        response = httpx.Response(200, text=html, request=httpx.Request("GET", ARTICLE))
        source = PriorityResearchPageSource(pages=[INDEX], lookback_days=3)
        source.page_coverage[INDEX] = {"detail_failures": 0, "detail_parsed": 0, "detail_outside_window": 0}
        with research_window(NOW, lookback_days=3):
            origin = source._parse_detail(INDEX, _ResearchLink(title="Research", url=ARTICLE), response,
                NOW - timedelta(days=3), {})
        self.assertIn("IMPORTANT_FINAL_LIMITATION", origin.summary)
        self.assertEqual(origin.raw["document_excerpt_basis"], "distributed")

    def test_writing_prompts_keep_experiment_conditions_separate(self):
        from skills.loader import SkillLoader
        loader = SkillLoader()
        for name in ("paradigm_extraction", "paradigm_synthesis", "weekly_research_memo", "weekly_route_draft"):
            with self.subTest(skill=name):
                text = loader.load(name)
                self.assertIn("端到端", text)
                self.assertIn("预测", text)

    def test_synthesis_and_writer_receive_primary_tail_not_only_previous_model_prose(self):
        from paradigms.analyzer import _bounded_synthesis_evidence
        from reports.paradigm_generator import _compact_route_dossier
        from paradigms.models import ParadigmCandidate, TechnicalEvidence, EvidenceType
        excerpt = "Source introduction. " * 430 + " Controlled experiment. " * 260 + " FINAL_CONDITION: agent runs on a separate server; full replication is not demonstrated."
        primary = TechnicalEvidence(evidence_type=EvidenceType.TECHNICAL_BLOG, source="official-page",
                title="Source", url=ARTICLE, summary="Brief", published_at="2026-10-12", raw={"document_excerpt":excerpt})
        record = _bounded_synthesis_evidence([primary])["records"][0]
        self.assertIn("FINAL_CONDITION", record["document_excerpt"])
        candidate = ParadigmCandidate(key="offline", name="route", thesis="", problem_shift="", mechanism="", evidence=[primary])
        writer_record = _compact_route_dossier(candidate)["primary_sources"][0]
        self.assertIn("FINAL_CONDITION", writer_record["document_excerpt"])
        self.assertLess(len(record["document_excerpt"]), 16_001)

    def test_upstream_analysis_is_not_fact_and_agent_payload_conditions_are_explicit(self):
        from skills.loader import SkillLoader
        loader = SkillLoader()
        for name in ("paradigm_extraction", "paradigm_synthesis", "weekly_route_draft", "weekly_research_memo"):
            text = loader.load(name)
            self.assertIn("执行代理", text)
            self.assertIn("服务模型", text)
        self.assertIn("不是事实来源", loader.load("paradigm_synthesis"))

    def test_missing_reasoning_detail_remains_unknown_even_when_total_usage_known(self):
        from run_audit import RunAudit
        audit = RunAudit()
        response = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=29, completion_tokens=5, total_tokens=34))
        audit.record_llm(stage="offline", role="main", model="offline", subject="offline", response=response)
        self.assertTrue(audit.llm_calls[0]["usage_reported"])
        self.assertIsNone(audit.llm_calls[0]["reasoning_tokens"])
        self.assertIsNone(audit.llm_calls[0]["cached_tokens"])
        self.assertEqual(audit.token_totals()["llm_reasoning_usage_missing_count"], 1)


if __name__ == "__main__":
    unittest.main()
