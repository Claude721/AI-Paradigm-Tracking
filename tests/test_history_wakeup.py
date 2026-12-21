"""Fixed clock, no external services. Recall is not permission to publish."""
import copy
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from database.paradigm_store import ParadigmStore
from paradigms.models import EvidenceType, assess_candidate_freshness
from paradigms.propagation import certify_diffusion, history_recall_plan, recent_related_events
from paradigms.report_paper_history import adds_weekly_event
from paradigms.research_agenda import Agenda
from paradigms.research_focus import assess, probe
from paradigms.work_identity import article_project_reference
from runtime_clock import research_window
from sources.secondary_page_source import SecondaryPageReader
from tests.test_propagation_policy import NOW, route, post


class WakeupContracts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(research_window(NOW, lookback_days=7))
        self.opts = dict(reference_time=NOW, days=30, ordinary_days=7, include_recent_arxiv_revisions=True)
        self.store = ParadigmStore(Path(self.enterContext(tempfile.TemporaryDirectory())) / "state.db")
        self.paper = route(age=23).evidence[0]
        self.paper.title = "ExampleDLM: Streaming inference with parallel decoding"
        self.paper.raw["arxiv_comment"] = "Project page: https://exampledlm.github.io/"

    def test_bare_address_requires_project_declaration_title_and_clean_boundaries(self):
        heading = "模型 ExampleDLM 正式开源"
        self.assertTrue(article_project_reference(self.paper, heading, "项目主页为 exampledlm.github.io，详见论文"))
        for body in ["other.exampledlm.github.io", "exampledlm.github.io.evil.test", "exampledlm.github.io/user",
                     "exampledlm.github.io@another.org", "exampledlm.github.io 2609.00002", "ExampleDLM"]:
            self.assertFalse(article_project_reference(self.paper, heading, body))
        self.assertFalse(article_project_reference(self.paper, "Other paper", "exampledlm.github.io"))

    async def test_article_seen_after_scan_wakes_only_unfinished_matching_work(self):
        item = self.store.observe_origins([self.paper])[0][0]
        candidate = probe(item)
        lead = post(route(), indexed=True)
        lead.title = lead.summary = ""
        lead.url = "https://news.example.org/tech/exampledlm-release"
        mirror = copy.deepcopy(lead)
        mirror.url = "https://www.alphaxiv.org/abs/2609.00001"
        candidate.evidence.extend([mirror, lead])
        reader = SecondaryPageReader()
        self.assertIs(reader._ranked_targets(candidate)[0], lead)
        page = dict(title="关于 ExampleDLM", text="项目主页为 exampledlm.github.io，详见原文。" * 15,
                    authors=["News Desk"], published_at=lead.published_at, url=lead.url)
        with patch.object(reader, "_page", AsyncMock(side_effect=[page, ValueError()])):
            await reader.read(candidate)
        self.assertEqual(lead.source, "read-web-article")
        self.assertEqual(recent_related_events(probe(item), [lead]), [lead])
        receipt = assess(candidate)
        self.assertEqual(len(receipt["read_event_leads"]), 1)
        self.assertNotIn("exampledlm.github.io", str(receipt["read_event_leads"]))
        self.assertEqual(assess_candidate_freshness(candidate, window_days=7)["decision"], "defer")
        item.raw["research_focus"] = receipt
        agenda = Agenda([item], options=self.opts)
        agenda.finish([item], {}, [], {})
        self.store.checkpoint_work_reviews("first", NOW, agenda.rows)
        def revisit(days):
            return self.store.load_event_recalled_origins([], reference_time=NOW+timedelta(days=days), window_days=7)
        self.assertEqual(revisit(0), [])
        self.assertEqual(revisit(9), [])
        self.assertEqual([r.fingerprint for r in revisit(1)], [item.fingerprint])
        lead.summary += "edited"
        self.assertFalse(assess(candidate)["read_event_leads"])
        self.store.mark_evidence([item], analyzed=True)
        self.assertEqual(revisit(1), [])
        newer = copy.deepcopy(self.paper)
        newer.summary += " revised source"
        self.store.observe_origins([newer])
        self.assertEqual(revisit(1), [])

    def test_old_post_new_measured_change_recalled_once_across_same_bucket(self):
        candidate = route()
        prior = post(candidate, age=38)
        candidate.evidence.append(prior)
        growth = copy.deepcopy(prior)
        growth.raw.update(metric_delta={"retweets": 5}, metric_delta_observed_at=NOW.isoformat())
        self.assertEqual(history_recall_plan([candidate], [growth], limit=0)[0], [candidate])
        for delta, when in [(4, NOW), (5, NOW+timedelta(seconds=1)), (5, NOW-timedelta(days=8))]:
            noise = copy.deepcopy(growth)
            noise.raw.update(metric_delta={"retweets": delta}, metric_delta_observed_at=when.isoformat())
            self.assertEqual(history_recall_plan([candidate], [noise], limit=0)[0], [])
        candidate.evidence[-1] = growth
        certify_diffusion(candidate)
        candidate.freshness_assessment = assess_candidate_freshness(candidate, window_days=7)
        self.assertEqual(candidate.freshness_assessment["classification"], "historical_reactivated")
        self.assertEqual(history_recall_plan([candidate], [growth], limit=0)[0], [])
        self.assertFalse(adds_weekly_event(candidate, [copy.deepcopy(candidate)]))

    def test_clock_has_no_future_grace_for_publication_or_secondary_events(self):
        instant = (NOW + timedelta(seconds=1)).isoformat()
        candidate = route()
        candidate.evidence[0].published_at = instant
        later = post(candidate)
        later.published_at = instant
        later.evidence_type = EvidenceType.PRODUCT_ADOPTION
        later.raw.update(independence="independent", metric_delta={"stars": 80}, metric_delta_observed_at=instant)
        candidate.evidence.append(later)
        self.assertEqual(assess_candidate_freshness(candidate, window_days=7)["decision"], "defer")
        candidate.evidence[0].published_at = (NOW - timedelta(days=7)).isoformat()
        self.assertEqual(assess_candidate_freshness(candidate, window_days=7)["classification"], "recent_primary")
