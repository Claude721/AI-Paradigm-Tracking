"""Fixed-window production boundaries. No providers, models, credentials or mail."""
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import config
from paradigms.discovery import ParadigmDiscovery, _hf_evidence
from paradigms.models import EvidenceType, assess_candidate_freshness
from paradigms.paper_author_gate import PaperAuthorGate
from paradigms.research_focus import assess, probe, select
from runtime_clock import research_window
from scripts.replay_agenda import replay_reading
from sources.direction_signal_source import DirectionSignalClient, topic_origins, REGISTRY
from sources.hf_papers_source import HuggingFacePapersSource
from tests.test_agenda_budget import comparison
from tests.test_agenda_replay import NOW
from tests.test_research_focus import focus_process
from tests.test_v0_delivery import origin


def trial(n):
    item = comparison(n)
    item.summary = ("We propose a new parallel prefill algorithm. Across benchmarks, "
                    "our model achieves higher accuracy than autoregressive models.")
    return item


def daily(item, day="2026-12-13", votes=20):
    return {"publishedAt": "2026-11-30T19:00:00Z", "numComments": 2, "paper": {
        "title": item.title, "summary": item.summary, "id": item.identifiers["arxiv"],
        "submittedOnDailyAt": day + "T00:00:00Z", "publishedAt": "2026-12-01T00:00:00Z",
        "upvotes": votes}}


class OpportunityAcceptance(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(research_window(NOW, lookback_days=7))
        self.enterContext(patch.object(config, "PARADIGM_DIRECTION_SIGNALS_ENABLED", False))

    async def test_midweek_feature_survives_failure_and_is_not_a_new_primary(self):
        item = trial(1)
        item.published_at = "2026-12-01T00:00:00Z"
        source = ParadigmDiscovery(bounded=True, broad_lookback_days=7).hf
        days = []
        def handler(req):
            day = req.url.params["date"]
            self.assertEqual(req.url.params["limit"], "100")
            days.append(day)
            if day == "2026-12-13":
                return httpx.Response(200, json=[daily(item), daily(item), {}])
            if day == "2026-12-12":
                return httpx.Response(503)
            if day == "2026-12-11":
                return httpx.Response(429)
            return httpx.Response(200, json=[])
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch("sources.hf_papers_source.httpx.AsyncClient", return_value=client):
            rows = await source.safe_fetch()
        self.assertEqual(days, ["2026-12-14", "2026-12-13", "2026-12-12", "2026-12-11"])
        self.assertEqual(source.fetch_status, "partial")
        self.assertEqual(source.day_status["2026-12-10"], "not_executed")
        self.assertEqual(len(rows), 1)
        signals = _hf_evidence(rows[0])
        self.assertEqual([s.evidence_type for s in signals], [EvidenceType.COMMUNITY_DISCUSSION])
        self.assertEqual(signals[0].published_at, "2026-12-13T00:00:00Z")
        candidate = probe(item)
        candidate.evidence.extend(signals)
        self.assertIn("paper_platform_attention", [s["kind"] for s in assess(candidate)["basis"]])
        self.assertEqual(assess_candidate_freshness(candidate, reference_time=NOW, window_days=7)["decision"], "defer")

    async def test_adapter_change_rechecks_coverage_without_changing_campaign_scope(self):
        discovery = ParadigmDiscovery(bounded=True, broad_lookback_days=7)
        plans = discovery._plan_signatures()
        scopes = discovery._plan_signatures(include_adapters=False)
        discovery.hf.daily_window = False
        self.assertNotEqual(plans["huggingface-papers"], discovery._plan_signatures()["huggingface-papers"])
        self.assertEqual(scopes, discovery._plan_signatures(include_adapters=False))

    async def test_no_implicit_feature_date_or_future_signal(self):
        src = HuggingFacePapersSource()
        data = daily(trial(2))
        for value in (None, "2026-12-15T00:00:00Z", "2026-12-07T00:00:00Z"):
            data["paper"]["submittedOnDailyAt"] = value
            self.assertEqual(src._parse([data], allow_old_feature=True), [])

    async def test_real_sub_prompt_boundary_no_verdict_and_no_identity_bypass(self):
        first, second, unknown = trial(1), trial(2), origin(3)
        unknown.summary = second.summary
        origins = [first, unknown, second]
        gate = PaperAuthorGate(request_limit=0)
        await gate.check(origins, time.monotonic()+3)
        data = HuggingFacePapersSource()._parse([daily(second)], allow_old_feature=True)
        batch = SimpleNamespace(origins=origins, supporting=_hf_evidence(data[0]))
        options = {"ordinary_days": 7, "days": 30}
        with patch("paradigms.analyzer.run_audit.chat_completion") as llm:
            result = await replay_reading(batch, gate, options, None)
            llm.assert_not_called()
        self.assertEqual(result["rendered"], 2)
        entries = {r["fingerprint"]: r for r in result["entries"]}
        self.assertEqual(entries[unknown.fingerprint]["blocked_at"], "identity")
        self.assertEqual(entries[second.fingerprint]["reading_position"], 1)
        self.assertEqual(entries[second.fingerprint]["non_trial_signals"], ["paper_platform_attention"])
        self.assertEqual(entries[first.fingerprint]["non_trial_signals"], [])
        self.assertNotIn("research_focus", first.raw)

    async def test_broken_optional_channel_preserves_local_trial(self):
        item, quiet = trial(1), comparison(2)
        process = focus_process()
        process.enricher.preflight_community = AsyncMock(side_effect=ValueError("unreadable response"))
        stats = {}
        chosen = await select([item, quiet], [], enricher=process.enricher, analyzer=process.analyzer,
                              stats=stats, deadline=time.monotonic()+5)
        self.assertEqual(chosen, [item])
        self.assertEqual(item.raw["research_focus"]["preflight_status"]["community_preflight"], "failed")
        self.assertEqual(stats["research_focus"]["pending"], 1)
        self.assertNotIn("research_focus", quiet.raw)

    async def test_direction_classification_and_circuit_do_not_create_growth(self):
        reg = json.loads(REGISTRY.read_text())
        reg.update(job_boards=[], media_feeds=[])
        item = trial(1)
        item.summary = "Typed decisions use prefill-based option scoring."
        candidate = probe(item)
        self.assertEqual(set(topic_origins(candidate, reg)), {"decision_scoring"})
        item.summary = "Business decisions, scoring sports results."
        self.assertNotIn("decision_scoring", topic_origins(probe(item), reg))
        client = DirectionSignalClient(registry=reg)
        client.arxiv.circuit_reason = "transport_failure"
        with patch.object(client.arxiv, "_get_with_retry") as fetch:
            await client.attach([candidate])
            fetch.assert_not_called()
        receipt = assess(candidate)
        self.assertEqual(receipt["preflight_status"]["arxiv:decision_scoring"],
                         "not_executed_circuit_transport_failure")
        self.assertEqual(receipt["decision"], "watch")
