"""Offline checks for work query rotation and bounded secondary page reads."""
import asyncio
import copy
import json
import sqlite3
import time
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import config
from database.origin_state import source_signature
from database.research_campaign import recent_queries
from paradigms.propagation import certify_diffusion, verified_diffusion
from paradigms.research_agenda import Agenda, query_visit, visit_key
from paradigms.research_focus import assess
from runtime_clock import research_window
from sources.secondary_page_source import SecondaryPageReader, _NewsParser, _skip_reason
from sources.social_web_search_source import SocialWebSearchClient, _parse_results
from sources.work_evidence_cache import CHECKPOINT, PROVIDERS, WorkEvidenceCache
from tests.test_agenda_replay import NOW
from tests.test_brief_and_momentum import web_lead
from tests.test_propagation_policy import route
from tests.test_v0_delivery import origin


def visited(item, clock):
    item.raw[CHECKPOINT] = {"signature": "snapshot", "receipts": {
        k: {"status": "completed" if k == "hackernews" else "disabled",
            "input_signature": "request-" + k} for k in PROVIDERS}}
    item.raw["research_focus"] = dict(reference_time=clock.isoformat(), window_days=7, decision="watch", basis=[],
                                       source_revision=source_signature(item))
    return item


class QueryRotation(unittest.TestCase):
    def setUp(self):
        self.enterContext(research_window(NOW, lookback_days=7))
        self.options = dict(reference_time=NOW, days=30, ordinary_days=7, include_recent_arxiv_revisions=True)

    def test_only_repeat_discretionary_turns_move_in_their_own_tier(self):
        items = [origin(n) for n in range(9)]
        earlier = {visit_key(i) for i in items[:4]}
        store = SimpleNamespace(recent_queries=lambda *args: earlier)
        ag = Agenda(items, options=self.options, store=store)
        for i, item in enumerate(items):
            ag.rows[item.fingerprint]["reasons"] = (["current_event"] if i == 0 else
                ["primary_report"] if i in (2, 3, 4, 5, 6) else [])
        plan = ag.opportunities(items, 2)
        self.assertEqual(plan, [items[0], items[4], items[5], items[7]])
        self.assertEqual(ag.budget["query_rotated"], 3)
        self.assertEqual(ag.rows[items[0].fingerprint]["outcome"], "identity_wait")
        self.assertFalse(any(ag.signals(i) for i in items))
        self.assertEqual(ag._rotate_queries(items[:4], items[:4], earlier), items[:4])

    def test_visit_specific_to_work_revision_edition_counters_and_actual_completion(self):
        item = visited(origin(), NOW)
        self.assertTrue(query_visit(item, NOW, 7)["complete"])
        self.assertIsNone(query_visit(item, NOW, 8))
        self.assertIsNone(query_visit(item, NOW+timedelta(seconds=1), 7))
        for what in ("revision", "summary", "edition", "metrics"):
            other = copy.deepcopy(item)
            if what == "edition":
                other.raw["arxiv_id"] = "2610.00001v4"
            elif what == "metrics":
                other.metrics["upvotes"] = 22
            elif what == "summary":
                other.summary += " Revised."
                self.assertIsNone(query_visit(other, NOW, 7))
            else:
                other.source_revision = "new"
            self.assertNotEqual(visit_key(item), visit_key(other))
        for status in ("failed", "not_configured", "not_executed", "disabled"):
            other = copy.deepcopy(item)
            other.raw[CHECKPOINT]["receipts"]["hackernews"]["status"] = status
            self.assertFalse(query_visit(other, NOW, 7)["complete"])
        item.raw[CHECKPOINT]["page_audit"] = {"failed_ValueError": 1}
        self.assertFalse(query_visit(item, NOW, 7)["complete"])
        item.raw[CHECKPOINT].pop("page_audit")
        item.raw["research_focus"]["preflight_status"] = {"community_preflight": "not_executed"}
        self.assertFalse(query_visit(item, NOW, 7)["complete"])

    def test_old_provider_receipts_do_not_close_new_steps_or_displace_positive_work(self):
        from tests.test_repository_trials import article
        item = visited(article(), NOW)
        focus = item.raw["research_focus"]
        self.assertFalse(query_visit(item, NOW, 7)["rotatable"])
        for status in ("unavailable", "not_executed", "rate_limited"):
            focus["preflight_status"] = {"repository_trial": status}
            self.assertFalse(query_visit(item, NOW, 7)["complete"])
        focus["preflight_status"] = {"repository_trial": "no_bound_comparison"}
        self.assertTrue(query_visit(item, NOW, 7)["rotatable"])
        checkpoint = item.raw[CHECKPOINT]
        checkpoint["evidence"] = [{"url": "https://journal.example/a", "source": "tavily-web"}]
        self.assertFalse(query_visit(item, NOW, 7)["rotatable"])
        for status in ("not_attempted", "outside_read_limit", "time_budget_interrupted", "unknown"):
            checkpoint["page_audit"] = {status: 1}
            self.assertFalse(query_visit(item, NOW, 7)["rotatable"])
        checkpoint["page_audit"] = {"unrelated_body": 1}
        self.assertTrue(query_visit(item, NOW, 7)["rotatable"])
        checkpoint["evidence"].extend({"url": "https://journal.example/" + path, "source": "tavily-web"}
                                      for path in ("b", "c"))
        checkpoint["page_audit"] = {"unrelated_body": 2, "outside_read_limit": 1}
        self.assertTrue(query_visit(item, NOW, 7)["rotatable"])
        focus.update(decision="research", basis=[{"kind": "work_bound_news"}])
        self.assertTrue(query_visit(item, NOW, 7)["complete"])
        self.assertFalse(query_visit(item, NOW, 7)["rotatable"])

    def test_sealed_as_of_index_ignores_future_and_honours_later_failures(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE research_campaigns(campaign_id,updated_at,reference_time,status,discovery_json,ordinary_days)")
        db.execute("CREATE TABLE work_reviews(campaign,reviewed,receipt)")
        def save(i, stamp, updated):
            item = visited(origin(i), stamp)
            db.execute("INSERT INTO research_campaigns VALUES (?,?,?,?,?,?)",
                       (str(i), updated.isoformat(), stamp.isoformat(), "delivered",
                        json.dumps({"origins": [item.to_dict()]}), 7))
            return visit_key(item)
        then = NOW - timedelta(days=1)
        key = save(1, then, then)
        save(2, NOW-timedelta(days=7), then)
        save(3, then, NOW+timedelta(seconds=1))
        save(4, NOW, NOW)
        memo = {}
        self.assertEqual(recent_queries(db, NOW, 7, memo=memo), {key})
        db.execute("INSERT INTO work_reviews VALUES (?,?,?)", ("1", then.isoformat(),
                   json.dumps({"query_visit": {"key": key, "complete": False}})))
        self.assertFalse(recent_queries(db, NOW, 7, memo=memo))
        self.assertFalse(recent_queries(db, NOW, 3, memo=memo))


class PageUse(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(research_window(NOW, lookback_days=7))
        self.url = "https://journal.example/news/system"
        self.stamp = (NOW - timedelta(hours=2)).isoformat(timespec="seconds")
        self.claim = {"@type": "NewsArticle", "headline": "Optimization experiment", "url": self.url,
                      "datePublished": self.stamp, "author": {"@type": "Person", "name": "Jo Smith"}}

    def page(self, value, **changes):
        data = json.dumps({**self.claim, **changes})
        return (f'<html><head><title>Optimization experiment</title><link rel="canonical" href="{self.url}">'
                f'<meta property="og:type" content="article"><meta name="author" content="journal.example">'
                f'<meta name="datePublished" content="{self.stamp[:19]}">'
                f'<script type="application/ld+json">{data}</script></head>'
                f'<body><article><a href="/people/jo" rel="author">Jo Smith</a><time datetime="{self.stamp}"></time>'
                f'<p>{value.evidence[0].title}</p>' + '<p>The work tests memory use and routing.</p>'*12 +
                '</article></body></html>')

    def test_no_inferred_timezone_or_misattributed_article(self):
        value = route(age=1)
        good = self.page(value)
        for bad in (self.page(value, datePublished=None, dateModified=self.stamp),
                    self.page(value, datePublished=self.stamp[:19]),
                    self.page(value, datePublished=NOW.isoformat()),
                    self.page(value, url="https://other.example/entry"),
                    self.page(value, headline="Unrelated article"), self.page(value, author={"name": "Jo Smith"}),
                    good.replace("Jo Smith</a>", "Someone Else</a>"), good.replace("<article>", "<article hidden>"),
                    good.replace("rel=\"author\"", "rel=\"sponsor\""), good.replace("<time ", "<time hidden ")):
            parser = _NewsParser(self.url)
            parser.feed(bad)
            parser.reconcile_byline(bad)
            self.assertFalse(parser.signed_article())

    async def test_mirrors_dont_use_read_slots_and_bound_article_only_counts_as_attention(self):
        value = route(age=1)
        urls = ["https://huggingface.co/papers/2601.12345", "https://www.alphaxiv.org/fr/abs/2601.12345",
                "https://video.example/news.mp4", "https://github.com/org/software",
                "https://www.youtube.com/watch?v=42", "https://export.arxiv.org/api/query",
                self.url, self.url+"?utm_source=daily", "https://huggingface.co/blog/project-testing"]
        leads = []
        for url in urls:
            lead = web_lead(value)
            lead.url = url
            leads.append(lead)
        value.evidence.extend(reversed(leads))
        calls = []
        def respond(req):
            calls.append(str(req.url))
            return httpx.Response(200, text=self.page(value), headers={"content-type":"text/html"})
        reader = SecondaryPageReader(client_factory=lambda **kw: httpx.AsyncClient(
            transport=httpx.MockTransport(respond), **kw))
        with patch("sources.secondary_page_source._public_host", AsyncMock()):
            await reader.read(value)
        self.assertEqual(set(calls), {self.url, urls[-1]})
        self.assertEqual(len(calls), 2)
        self.assertEqual(leads[7].raw["secondary_read_status"], "duplicate_page")
        self.assertTrue(all(i.raw["indexed_discovery_only"] for i in leads[:6]))
        certify_diffusion(value)
        self.assertTrue(verified_diffusion(value, leads[6]))
        self.assertFalse(verified_diffusion(value, leads[-1]))
        self.assertEqual(leads[6].authors, ["Jo Smith"])
        self.assertIn("work_bound_news", [b["kind"] for b in assess(value)["basis"]])
        self.assertFalse(leads[6].raw.get("substantive_uptake"))
        self.assertFalse(_skip_reason("https://github.com/org/software/pull/23", {"github.com"}))

    async def test_deadline_preserves_completed_query_and_does_not_repurchase(self):
        value = route(age=1)
        community = SimpleNamespace(search=AsyncMock(return_value=[web_lead(value)]))
        cache = WorkEvidenceCache()
        async def slow(_):
            await asyncio.sleep(10)
        pages = SimpleNamespace(read=slow)
        await cache.attach(value, community, pages=pages, deadline=time.monotonic()+.08)
        self.assertEqual(value.evidence[0].raw[CHECKPOINT]["page_audit"], {"time_budget_interrupted": 1})
        await cache.attach(value, community)
        community.search.assert_awaited_once()

    async def test_cancelled_free_read_can_resume_without_a_second_search(self):
        value = route(age=1)
        community = SimpleNamespace(search=AsyncMock(return_value=[web_lead(value)]))
        cache = WorkEvidenceCache()
        reader = SecondaryPageReader()
        started = asyncio.Event()
        async def download(url):
            if not started.is_set():
                started.set()
                await asyncio.Event().wait()
            return dict(url=url, title=value.evidence[0].title, authors=["Jo Smith"],
                        text="A report on " + value.evidence[0].title, published_at=self.stamp)
        with patch.object(reader, "_download", side_effect=download) as get:
            job = asyncio.create_task(cache.attach(value, community, pages=reader))
            await asyncio.wait_for(started.wait(), 2)
            job.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await job
            await cache.attach(value, community, pages=reader)
        self.assertEqual(get.await_count, 2)
        community.search.assert_awaited_once()
        self.assertEqual(value.evidence[1].source, "read-web-article")

    async def test_unsafe_index_never_stored_and_user_domains_override_default(self):
        value = route(age=1)
        title = value.evidence[0].title
        payload = {"results":[{"url": url, "title": title} for url in (
            "https://bad:user@example.org/article", "https://example.org/file?Expires=1",
            "https://[invalid", self.url)]}
        self.assertEqual([i.url for i in _parse_results(payload, value, title)], [self.url])
        self.enterContext(patch.object(config, "TAVILY_SOCIAL_SEARCH_ENABLED", True))
        self.enterContext(patch.object(config, "TAVILY_API_KEY", "fixture"))
        self.enterContext(patch.object(config, "TAVILY_MONTHLY_CREDIT_LIMIT", 0))
        for domains in ([], ["arxiv.org"]):
            client = SimpleNamespace(post=AsyncMock(return_value=httpx.Response(200, json=payload)))
            with patch.object(config, "TAVILY_DISCOVERY_DOMAINS", domains):
                await SocialWebSearchClient().search(client, value)
            client.post.assert_awaited_once()
            params = client.post.await_args.kwargs["json"]
            self.assertEqual(params["search_depth"], "basic")
            self.assertIn("arxiv.org", params["include_domains" if domains else "exclude_domains"])
            self.assertNotIn("exclude_domains" if domains else "include_domains", params)
