"""Dated public coverage is not technical validation. No live endpoints."""
import copy
import json
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from paradigms.models import (assess_candidate_freshness, is_verified_substantive_discussion,
                              scrub_ephemeral_evidence)
from paradigms.propagation import certify_diffusion, recent_related_events, verified_diffusion
from paradigms.report_paper_history import adds_weekly_event
from paradigms.research_focus import assess, probe
from paradigms.search_receipts import record_search
from runtime_clock import research_window
from sources.secondary_page_source import SecondaryPageReader
from sources.work_evidence_cache import WorkEvidenceCache, PROVIDERS, CHECKPOINT
from tests.test_brief_and_momentum import web_lead
from tests.test_propagation_policy import NOW, route


class PublicNews(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(research_window(NOW, lookback_days=7))
        self.enterContext(patch("sources.secondary_page_source._public_host", AsyncMock()))
        self.url = "https://news.example.org/story/4"
        self.date = (NOW - timedelta(days=2)).isoformat()
        self.heading = "ExampleViT can process long video streams"
        self.text = "Alice Smith and Sam Jones present ExampleViT using FrameCutter. " * 6

    def paper(self):
        value = route()
        origin = value.evidence[0]
        origin.title = "ExampleViT: Streaming video with sparse token selection"
        origin.summary = "The model uses FrameCutter for parallel selection."
        origin.authors = ["Alice Smith", "Sam Jones"]
        return value

    def reader(self, *, text=None, heading=None, date=None, author="News Desk", canonical=None):
        html = (f'<html><head><title>{heading or self.heading}</title>'
                f'<link rel="canonical" href="{canonical or self.url}">'
                f'<meta name="author" content="{author}"><meta property="og:type" content="article">'
                f'<meta property="article:published_time" content="{self.date if date is None else date}">'
                f'<meta property="article:modified_time" content="{self.date}"></head>'
                f'<body><article>{text or self.text}</article></body></html>')
        def response(request):
            if str(request.url) != self.url:
                return httpx.Response(410)
            return httpx.Response(200, text=html, headers={"content-type": "text/html"})
        return SecondaryPageReader(client_factory=lambda **kw:
            httpx.AsyncClient(transport=httpx.MockTransport(response), **kw))

    def leads(self, value):
        story = web_lead(value)
        story.url, story.title, story.summary = self.url, self.heading, self.text
        return [web_lead(value, n) for n in range(4)] + [story]

    async def run_case(self, value, **kwargs):
        value.evidence.extend(self.leads(value))
        await self.reader(**kwargs).read(value)
        certify_diffusion(value)
        value.freshness_assessment = assess_candidate_freshness(value, window_days=7)
        return value.evidence[-1]

    async def test_report_reactivates_only_bound_paper_not_a_republication(self):
        value = self.paper()
        article = await self.run_case(value)
        self.assertTrue(verified_diffusion(value, article))
        self.assertIn("work_bound_news", [b["kind"] for b in assess(value)["basis"]])
        self.assertFalse(is_verified_substantive_discussion(article, route_key=value.key))
        self.assertEqual(value.freshness_assessment["classification"], "historical_reactivated")
        unrelated = route(2)
        unrelated.evidence[0].authors = list(value.evidence[0].authors)
        unrelated.evidence[0].title = "ExampleViT: A different approach to video streams"
        self.assertFalse(recent_related_events(unrelated, [article]))
        previous = copy.deepcopy(value)
        scrub_ephemeral_evidence(article)
        self.assertTrue(verified_diffusion(value, article))
        self.assertNotIn("News Desk", json.dumps(article.to_dict()))
        self.assertFalse(adds_weekly_event(value, [previous]))
        value.evidence[0].source_revision = "another-version"
        self.assertFalse(verified_diffusion(value, article))
        self.assertFalse(recent_related_events(value, [article]))

    async def test_preflight_before_observation_matches_stored_version(self):
        from database.origin_state import source_signature
        original = self.paper().evidence[0]
        before = probe(original)
        article = await self.run_case(before)
        self.assertFalse(original.source_revision)
        original.source_revision = source_signature(original)
        self.assertEqual(recent_related_events(probe(original), [article]), [article])
        original.source_revision = "revised"
        self.assertFalse(recent_related_events(probe(original), [article]))

    async def test_report_with_declared_domain_requires_actual_page_and_time(self):
        value = self.paper()
        value.evidence[0].raw["arxiv_comment"] = "Project page: https://examplevit.github.io/"
        article = await self.run_case(value, text="新模型 ExampleViT 的项目主页为 examplevit.github.io。" * 12)
        self.assertEqual(article.raw["diffusion_receipt"]["association"], "headline_and_project_domain")
        for field in ["summary", "title", "published_at", "authors", "url"]:
            modified = copy.deepcopy(value)
            setattr(modified.evidence[-1], field, ["Other"] if field == "authors" else "changed")
            certify_diffusion(modified)
            self.assertFalse(verified_diffusion(modified, modified.evidence[-1]))

    async def test_snippet_cannot_supply_missing_page_facts(self):
        for case in [{"text": self.text.replace("Sam Jones", "another person")},
                     {"text": self.text.replace("FrameCutter", "a selector")},
                     {"text": self.text + " arXiv:2609.00002"}, {"heading": "Related projects"},
                     {"author": "Alice Smith"}, {"date": ""}, {"date": self.date[:10]},
                     {"date": (NOW + timedelta(seconds=1)).isoformat()},
                     {"date": (NOW - timedelta(days=7, seconds=1)).isoformat()},
                     {"canonical": "https://news.example.org/other"}]:
            with self.subTest(case=case):
                value = self.paper()
                await self.run_case(value, **case)
                self.assertEqual(value.freshness_assessment["decision"], "defer")

    async def test_restart_rechecks_the_page_not_the_paid_search(self):
        async def search(candidate):
            for name in PROVIDERS:
                record_search(candidate, name, "disabled", reason="offline")
            record_search(candidate, "tavily_social_web", "completed", count=5)
            return self.leads(candidate)
        community = SimpleNamespace(search=AsyncMock(side_effect=search))
        value = self.paper()
        await WorkEvidenceCache().attach(value, community, pages=self.reader())
        checkpoint = value.evidence[0].raw[CHECKPOINT]
        self.assertEqual(checkpoint["page_audit"]["verified_work_visibility"], 1)
        encoded = json.dumps(checkpoint)
        for private in ["News Desk", "FrameCutter", "Alice Smith", "diffusion_receipt"]:
            self.assertNotIn(private, encoded)
        for date, expected in [(self.date, True), ("", False)]:
            retry = self.paper()
            retry.key = "different-route"
            retry.evidence[0].raw[CHECKPOINT] = copy.deepcopy(checkpoint)
            await WorkEvidenceCache().attach(retry, community, pages=self.reader(date=date))
            self.assertEqual(verified_diffusion(retry, retry.evidence[-1]), expected)
        self.assertEqual(community.search.await_count, 1)

    def test_discovery_requires_two_actual_anchors_or_keeps_normal_query(self):
        from sources.social_web_search_source import _news_query
        value = self.paper()
        origin = value.evidence[0]
        self.assertFalse(_news_query(value, origin.title))
        origin.summary += " ExampleViT also evaluates FrameCutter."
        self.assertEqual(_news_query(value, origin.title), '"ExampleViT" "FrameCutter" 2026 news')
        origin.summary += " SomeOther SomeOther."
        self.assertFalse(_news_query(value, origin.title))
        origin.raw["arxiv_comment"] = "Project page: https://examplevit.github.io/"
        self.assertEqual(_news_query(value, origin.title), '"ExampleViT" "examplevit.github.io" news')

    async def test_sampling_preserves_links_and_does_not_hide_conflicts(self):
        for extra in ("", " arXiv:2609.00002"):
            value = self.paper()
            body = "descriptive prose " * 290 + " https://arxiv.org/pdf/2609.00001 " + extra + " further context " * 120
            article = await self.run_case(value, text=body)
            self.assertIn("2609.00001", article.summary)
            self.assertLessEqual(len(article.summary), 6000)
            self.assertEqual(verified_diffusion(value, article), not extra)
