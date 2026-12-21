"""End-to-end selection and history canaries. No HTTP, models or mail."""
import tempfile
import unittest
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import config
from database.paradigm_store import ParadigmStore
from paradigms.models import EvidenceType, TechnicalEvidence, assess_candidate_freshness
from paradigms.paper_author_gate import PaperAuthorGate
from paradigms.propagation import recent_related_events, verified_diffusion
from paradigms.research_agenda import Agenda
from paradigms.research_focus import benefit_receipt, probe, assess
from paradigms.work_identity import alias_reason
from reports.paradigm_generator import _internal_score
from sources.direction_signal_source import parse_capital_feed, REGISTRY
from runtime_clock import research_window
from tests.test_paper_author_gate import graph_peer
from tests.test_research_focus import focus_process
from tests.test_v0_delivery import origin

NOW = datetime(2026, 12, 14, 6, tzinfo=timezone.utc)
TITLE = "StreamDLM: Streaming Video Understanding with Diffusion Large Language Model"
HEADER = """<title>Figure caption</title><p>StreamDLM: Streaming Video Understanding<br>
with Diffusion Large Language Model</p>
<p>Zifeng&nbsp;Wang<sup><span>1,2,∗</span></sup> Jiangtao Wu<sup>1,2,∗</sup></p>
<p><sup>1</sup>Peking University<br><sup>2</sup>Beijing Academy of Artificial Intelligence</p>
<p><sup>∗</sup>Equal contribution.</p><span>Abstract</span>"""


def canary():
    return TechnicalEvidence(source="arxiv", evidence_type=EvidenceType.PRIMARY_PAPER, title=TITLE,
        url="https://arxiv.org/abs/2611.38688", authors=["Zifeng Wang", "Jiangtao Wu"],
        published_at="2026-11-28T09:31:49Z", identifiers={"arxiv": "2611.38688"},
        raw={"arxiv_id":"2611.38688v4", "arxiv_comment":"Project page: https://streamdlm.github.io/",
             "updated_at":"2026-12-09T17:00:27Z"})


def mention(title):
    return TechnicalEvidence(source="hackernews", evidence_type=EvidenceType.COMMUNITY_DISCUSSION,
        title=title, url="https://news.ycombinator.com/item?id=123", metrics={"score":27},
        published_at="2026-12-11T12:26:00Z")


class AgendaReplay(unittest.IsolatedAsyncioTestCase):
    def test_explicit_baseline_is_a_lead_not_an_external_action_or_new_event(self):
        from paradigms.research_focus import trial_lead
        item = canary()
        method = "We propose TestUnit, a new gating mechanism. "
        result = r"TestUnit improves the success rate from 71.7\% to 85.0\%."
        item.summary = method + result
        self.assertEqual(trial_lead(item)["result_quote"], result)
        self.assertEqual(assess(probe(item))["basis"][0]["kind"], "author_reported_trial_lead")
        self.assertEqual(assess_candidate_freshness(probe(item), reference_time=NOW, window_days=7)["decision"], "defer")
        for measured in ("TestUnit reduces mean policy inference latency from 137.25 to 93.25 ms.",
                         "The ablation study shows that the proposed filtering mechanism increases the normalized task score from 16.7 to 53.1.",
                         "Experiments show the benefits of our method, improving answer accuracy from 0.36 to 0.54."):
            item.summary = method + measured
            self.assertEqual(trial_lead(item)["result_quote"], measured)
        for negative in ("Our model improves accuracy from 90% to 80%.",
                         "Our approach increases latency from 100ms to 120ms.",
                         "We reduce memory usage from 1GB to 0.8ms.",
                         "TestUnit may improve accuracy from 12 to 19.",
                         "Our model does not improve throughput from 3 to 6.",
                         "AnotherMethod improves accuracy from 12 to 20.",
                         "Previous work reduces latency from 120ms to 80ms."):
            item.summary = method + negative
            self.assertEqual(trial_lead(item), {}, negative)

    def setUp(self):
        self.enterContext(research_window(NOW, lookback_days=7))
        self.enterContext(patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", True))
        self.enterContext(patch.object(config, "PARADIGM_DIRECTION_SIGNALS_ENABLED", False))
        self.store = ParadigmStore(Path(self.enterContext(tempfile.TemporaryDirectory())) / "state.db")
        self.process = focus_process()
        self.process.store = self.store
        self.options = dict(reference_time=NOW, days=30, ordinary_days=7, include_recent_arxiv_revisions=True)

    async def test_comparative_trial_without_number_buys_review_not_publication(self):
        paper = canary()
        paper.summary = ("We introduce a block diffusion model with pre-answer gating. "
                         "Across streaming benchmarks, our model achieves lower first-output latency "
                         "and higher throughput than autoregressive streaming models.")
        # A metadata byline with no mapping must not shadow numbered evidence.
        html = HEADER.replace("Figure caption", TITLE).replace("<p>", '<meta name="citation_author" content="Zifeng Wang"><p>', 1)
        self.process.paper_author_gate = PaperAuthorGate(transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text=html)))
        chosen = await self.process._select_origin_scope([paper], time.monotonic()+10, {})
        self.assertEqual(chosen, [paper])
        from paradigms.authorship import candidate_authorship
        projected = probe(paper)
        self.process.paper_author_gate.project(projected)
        self.assertIn("Peking University", candidate_authorship(projected)[0].affiliations)
        projected.evidence[0].source_revision = "changed"
        self.assertFalse(candidate_authorship(projected)[0].affiliations)
        receipt = paper.raw["research_focus"]["basis"][0]
        self.assertEqual(receipt["kind"], "author_reported_trial_lead")
        self.assertIn(receipt["result_quote"], paper.summary)
        from scripts.replay_agenda import observed_trial_review
        row = self.process._review_rows[paper.fingerprint]
        comparison = observed_trial_review(paper, row, row)
        self.assertEqual(comparison["local_focus"], "research")
        self.assertEqual(comparison["primary_only_freshness"], "defer")
        self.assertIsNone(observed_trial_review(paper, row, dict(row, revision="different")))
        negative = canary()
        negative.summary = paper.summary.replace("lower first-output latency and higher throughput", "lower accuracy")
        self.assertEqual(assess(probe(negative))["decision"], "watch")
        self.assertEqual(assess_candidate_freshness(probe(paper), reference_time=NOW, window_days=7)["decision"], "defer")
        for phrase in ("may achieve", "does not achieve", "will achieve", "expects to achieve"):
            negative = canary()
            negative.summary = paper.summary.replace("achieves", phrase)
            self.assertEqual(assess(probe(negative))["decision"], "watch")

    async def test_mirrors_have_one_slot_not_one_shared_verdict(self):
        import copy
        item = canary()
        peer = copy.deepcopy(item)
        peer.identifiers["doi"] = "10.48550/arXiv.2611.38688"
        peer.raw["rotation_revision"] = "archive"
        self.assertNotEqual(peer.fingerprint, item.fingerprint)
        for order in ([item, peer], [peer, item]):
            agenda = Agenda(order, options=self.options)
            self.assertEqual(agenda.rank(agenda.order), [item])
            self.assertEqual(agenda.rows[peer.fingerprint]["representative"], item.fingerprint)
            self.assertNotIn("identity_rank", agenda.rows[peer.fingerprint])
        peer.summary += "Correction"
        agenda = Agenda([peer, item], options=self.options)
        self.assertEqual(len(agenda.rank(agenda.order)), 2)

    async def test_full_population_identity_and_evidence_before_model(self):
        paper = canary()
        noise = [origin(index) for index in range(500)]
        for i in noise:
            i.published_at = "2026-12-12T00:00:00Z"
        hit = mention("Release: https://streamdlm.github.io/")
        def respond(req):
            if req.url.path == "/html/2611.38688v4":
                return httpx.Response(200, text=HEADER)
            return httpx.Response(404)
        gate = self.process.paper_author_gate = PaperAuthorGate(self.store.campaigns, transport=httpx.MockTransport(respond))
        seen = []
        async def screen(items):
            for item in items:
                self.assertTrue(gate.admits(item))
                self.assertEqual(item.raw["research_focus"]["decision"], "research")
                seen.append(item.title)
            return {i.fingerprint: ("full_review", "mechanism") for i in items}
        self.process.analyzer.prefetch_origin_eligibility.side_effect = screen
        stats = {}
        selected = await self.process._select_origin_scope([*noise, paper], time.monotonic()+20, stats, supporting=[hit])
        self.assertEqual(selected, [paper])
        self.assertEqual(seen, [TITLE])
        self.assertEqual(gate.result(paper)["institutions"], ["Peking University","Beijing Academy of Artificial Intelligence"])
        self.assertEqual(gate.requests, 48)
        self.assertEqual(sum(stats["work_census"]["outcomes"].values()), 501)
        self.assertEqual(stats["work_census"]["outcomes"]["identity_wait"], 453)
        self.assertEqual(assess_candidate_freshness(probe(paper), reference_time=NOW,window_days=7)["decision"], "defer")

    async def test_earlier_pending_recalled_by_alias_but_not_certified_by_it(self):
        paper = canary()
        self.store.observe_origins([paper])
        headline = mention("智源、北大联合发布视频理解模型StreamDLM")
        self.assertEqual(alias_reason(paper, headline.title), "project_name_lead")
        recalled = self.store.load_event_recalled_origins([headline],reference_time=NOW,window_days=7)
        self.assertEqual([o.title for o in recalled], [TITLE])
        value = probe(paper)
        value.evidence.append(headline)
        self.assertEqual(assess(value)["decision"], "watch")
        self.assertFalse(verified_diffusion(value, headline))
        self.assertEqual(assess_candidate_freshness(value, reference_time=NOW,window_days=7)["decision"], "defer")
        for wrong in ("StreamDLM-Plus", "https://streamdlm.github.io.evil.example", "StreamDLM 2611.12345"):
            self.assertFalse(recent_related_events(probe(paper), [mention(wrong)],reference_time=NOW))
        headline.published_at = "2026-11-01T00:00:00Z"
        self.assertFalse(recent_related_events(probe(paper), [headline],reference_time=NOW))

    async def test_unknown_blog_and_wrong_title_never_reach_sub(self):
        unknown = origin(10)
        unknown.evidence_type = EvidenceType.TECHNICAL_BLOG
        unknown.source = "priority-research-page"
        unknown.url = "https://openai.com.example.org/news"
        unknown.raw.update(source_owner_id="openai", publisher_tier="established")
        self.process.paper_author_gate = PaperAuthorGate(transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text=HEADER.replace("StreamDLM:", "Unrelated:"))))
        stats = {}
        self.assertFalse(await self.process._select_origin_scope([unknown, canary()], time.monotonic()+10, stats))
        self.process.analyzer.prefetch_origin_eligibility.assert_not_awaited()
        self.assertEqual(stats["work_census"]["outcomes"], {"identity_retry":2})

    def test_pre_agenda_history_uses_only_as_of_deliveries_with_graph_id(self):
        paper = graph_peer(origin(1))
        paper.raw["frontier_domains"] = ["foundation_models"]
        paper.identifiers["arxiv"] = paper.url.rsplit("/", 1)[1]
        value = probe(paper)
        self.store.save_candidates([value])
        with self.store._connect() as conn:
            self.store._mark_candidate_reported(conn, value, Path("one.md"), NOW.isoformat(), delivery_key="one")
        self.assertEqual(self.store.work_memory(NOW)[1], {})
        history = self.store.work_memory(NOW + timedelta(days=1))[1]
        self.assertEqual(history[("https://openalex.org/A10", "foundation_models")],
                         {"arxiv:" + paper.identifiers["arxiv"]})

    async def test_memory_uses_disambiguated_people_and_distinct_works(self):
        old, new = graph_peer(origin(1)), graph_peer(origin(2))
        gate = PaperAuthorGate(request_limit=0)
        for i in (old,new):
            i.raw["frontier_domains"] = ["foundation_models"]
            i.identifiers["arxiv"] = i.url.rsplit("/",1)[1]
        await gate.check([old,new], time.monotonic()+10)
        first = Agenda([old], options=self.options)
        first.record_identities(gate)
        self.store.checkpoint_work_reviews("old", NOW-timedelta(days=7), first.rows)
        next_round = Agenda([old,new], options=self.options, store=self.store)
        next_round.record_identities(gate)
        self.assertIn("team_continuity",next_round.rows[new.fingerprint]["reasons"])
        self.assertNotIn("team_continuity",next_round.rows[old.fingerprint]["reasons"])
        self.assertEqual(assess(probe(new))["decision"],"watch")

    def test_history_rotates_without_manufacturing_publication_or_consuming_receipt(self):
        a, b = origin(91), origin(92)
        self.store.observe_origins([a,b])
        first = self.store.revisit_origins(set(), 1)[0]
        agenda = Agenda([first], options=self.options)
        self.store.checkpoint_work_reviews("batch", NOW, agenda.rows)
        other = self.store.revisit_origins(set(), 1)[0]
        self.assertNotEqual(first.fingerprint, other.fingerprint)
        self.assertEqual(other.published_at, b.published_at)
        self.assertEqual(other.source_revision, other.raw["rotation_revision"])
        self.assertEqual(len(self.store.load_pending_origins()),2)

    async def test_legacy_missing_work_rotates_into_live_orchestrator_without_fresh_date(self):
        from tests import test_v0_delivery as fixture
        paper = canary()
        self.store.observe_origins([paper, *[origin(n) for n in range(1, 20)]])
        with self.store._connect() as conn:
            conn.execute("UPDATE evidence_state SET first_seen_at=?,last_seen_at=?", ("2026-12-10T01:00:00+00:00",)*2)
        recent = self.store.revisit_origins(set(), 3, reference_time=NOW)
        self.assertIn(paper.fingerprint, {i.fingerprint for i in recent})
        helper = fixture.V0DeliveryTests()
        helper.store = self.store
        process = helper.process(fixture.batch([]), accepted=True)
        process.delivery_contract_version = 5
        process.paper_author_gate = PaperAuthorGate(self.store.campaigns, transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text=HEADER) if req.url.path.endswith("38688v4") else httpx.Response(404)))
        stats = await process.run(reference_time=NOW)
        self.assertFalse(stats.get("research_stage_interrupted"))
        self.assertEqual(stats["work_census"]["outcomes"]["watch"], 1)
        self.assertFalse(process.pending_delivery)
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("SELECT outcome FROM work_reviews WHERE fingerprint=?",
                             (paper.fingerprint,)).fetchone(), ("watch",))
            self.assertEqual(conn.execute("SELECT last_seen_at FROM evidence_state WHERE fingerprint=?",
                             (paper.fingerprint,)).fetchone(), ("2026-12-10T01:00:00+00:00",))
        self.assertEqual(self.store.load_origin_snapshots([paper.fingerprint])[0].published_at, paper.published_at)

    def test_news_name_requires_corroboration_and_never_forges_freshness(self):
        import json
        from urllib.parse import urlsplit
        feeds = json.loads(REGISTRY.read_text())["media_feeds"]
        records = []
        for feed in feeds[:2]:
            url = "https://" + urlsplit(feed["url"]).hostname + "/coverage"
            body = ("<rss><channel><item><title>最新发布StreamDLM视频理解模型</title>"
                    f"<link>{url}</link><pubDate>Fri, 11 Dec 2026 10:00:00 GMT</pubDate></item></channel></rss>")
            parse_capital_feed(body, feed, now=NOW, headlines=records)
        self.assertEqual(len(records),2)
        value = probe(canary())
        self.assertEqual(assess(value, supporting=records[:1]*2)["decision"], "watch")
        self.assertEqual(assess(value, supporting=records)["decision"], "research")
        self.assertEqual(assess_candidate_freshness(value,reference_time=NOW,window_days=7)["decision"],"defer")

    def test_publisher_needs_registered_host_and_corresponding_owner(self):
        gate = PaperAuthorGate()
        blog = TechnicalEvidence(source="priority-research-page", evidence_type=EvidenceType.TECHNICAL_BLOG,
            title="Official research", url="https://qwen.ai/blog?id=qwen-svg", raw={"source_owner_id":"alibaba-qwen"})
        self.assertEqual(gate.result(blog)["basis"], "official_publisher")
        blog.raw["source_owner_id"] = "openai"
        self.assertFalse(gate.admits(blog))

    def test_benchmark_numbers_and_model_names(self):
        paper = canary()
        a,b = "the Small model is built on Small 4", "Voxtral Transcribe 3 improves over its baseline"
        paper.summary = a + ". " + b
        self.assertFalse(benefit_receipt({"kind":"measured_comparison","baseline_quote":a,"result_quote":b},paper))
        self.assertFalse(_internal_score("IVE-Bench 总分 0.742 对 0.744"))
        self.assertTrue(_internal_score("IVE-Bench 总分 0.742 对 0.744；趋势得分 90"))
        self.assertTrue(_internal_score("路线总分 0.742 对 0.744"))

