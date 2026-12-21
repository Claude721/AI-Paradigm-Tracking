"""Budget pressure, input permutations, and admission boundaries (offline)."""
import copy
import random
import tempfile
from pathlib import Path
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx
import config
from agents.paradigm_orchestrator import _frozen_origin_order
from database.paradigm_store import ParadigmStore
from paradigms.paper_author_gate import PaperAuthorGate
from paradigms.research_agenda import Agenda
from paradigms.research_focus import benefit_receipt
from runtime_clock import research_window
from tests.test_agenda_replay import NOW, mention
from tests.test_paper_author_gate import graph_peer
from tests.test_research_focus import BENEFIT, focus_process
from tests.test_v0_delivery import origin


def comparison(n, *, known=True):
    item = graph_peer(origin(n))
    item.published_at = "2026-12-12T00:00:00Z"
    item.identifiers.update(openalex=f"https://openalex.org/W{n}", arxiv=f"2610.{n:05}")
    if known:
        item.raw["author_affiliations"][item.authors[0]] = ["NVIDIA Corporation"]
    item.summary = BENEFIT["baseline_quote"] + ": " + BENEFIT["result_quote"]
    return item


class AgendaBudget(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(research_window(NOW, lookback_days=7))
        self.enterContext(patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", True))
        self.enterContext(patch.object(config, "PARADIGM_RESEARCH_ORIGIN_LIMIT", 2))
        self.enterContext(patch.object(config, "PARADIGM_DIRECTION_SIGNALS_ENABLED", False))
        self.options = dict(reference_time=NOW, days=30, ordinary_days=7, include_recent_arxiv_revisions=True)

    async def test_pressure_uses_verified_results_not_provider_order(self):
        records = [comparison(i) for i in range(10, 18)]
        no_proof = origin(99)
        no_proof.summary = records[0].summary
        brand_only = comparison(22)
        brand_only.summary = "The authors describe their lab."
        records += [brand_only, no_proof]
        traces = []
        for shuffle in range(3):
            items = copy.deepcopy(records)
            random.Random(shuffle).shuffle(items)
            proc = focus_process()
            proc.paper_author_gate = PaperAuthorGate(request_limit=0)
            proc.enricher.preflight_community = AsyncMock()
            screened = []
            async def prefilter(batch):
                screened.extend(x.fingerprint for x in batch)
                for item in batch:
                    if item.fingerprint != records[0].fingerprint:
                        proc.analyzer.origin_benefits[item.fingerprint] = benefit_receipt(BENEFIT, item)
                return {i.fingerprint: ("screen_out" if i.fingerprint == records[1].fingerprint
                                        else "full_review", "fixture") for i in reversed(batch)}
            proc.analyzer.prefetch_origin_eligibility.side_effect = prefilter
            stats = {}
            chosen = await proc._select_origin_scope(items, time.monotonic()+10, stats)
            keys = [i.fingerprint for i in chosen]
            self.assertEqual(set(keys), {i.fingerprint for i in records[2:8]})
            self.assertNotIn(no_proof.fingerprint, screened)
            self.assertNotIn(brand_only.fingerprint, screened)
            allocation = stats["work_census"]["allocation"]
            self.assertEqual(allocation["priority"], 6)
            self.assertEqual(allocation["overflow"], 4)
            self.assertEqual(proc.enricher.preflight_community.await_count, 4)
            self.assertEqual(_frozen_origin_order(list(reversed(chosen)), keys), chosen)
            traces.append((screened, keys, allocation))
        self.assertEqual(traces[0], traces[1])
        self.assertEqual(traces[0], traces[2])

    async def test_identity_growth_only_for_real_misses_and_preserves_explicit_caps(self):
        records = [origin(i) for i in range(1, 62)]
        for item in records:
            item.raw["event_recall_key"] = "lead"
        records += [comparison(i) for i in range(70, 90)]
        requests = []
        for cap, size in [(None, 61), (None, 61), (3, 3)]:
            paths = []
            def respond(req):
                paths.append(req.url.path)
                return httpx.Response(404)
            gate = PaperAuthorGate(request_limit=cap, transport=httpx.MockTransport(respond))
            agenda = Agenda(records, options=self.options)
            await gate.check(agenda.rank(records), time.monotonic()+10, identity_plan=agenda.identity_plan)
            self.assertEqual(gate.requests, size)
            self.assertEqual(agenda.budget["identity_planned"], 61)
            self.assertEqual(sum(gate.admits(item) for item in records), 20)
            requests.append(paths)
            records.reverse()
            gate.reset()
            self.assertEqual(gate.request_limit, 64 if cap is None else cap)
        self.assertEqual(requests[0], requests[1])
        self.assertEqual(requests[0][:3], requests[2])

    async def test_existing_work_evidence_outside_query_budget_is_not_lost(self):
        items = [comparison(n, known=False) for n in range(11, 18)]
        supporting = []
        for n, item in enumerate(items):
            item.summary = "The authors describe a decoding mechanism."
            post = mention("Discussion of " + item.title)
            post.identifiers["arxiv"] = item.identifiers["arxiv"]
            post.url = f"https://news.ycombinator.com/item?id={100+n}"
            supporting.append(post)
        proc = focus_process()
        proc.paper_author_gate = PaperAuthorGate(request_limit=0)
        proc.enricher.preflight_community = AsyncMock()
        stats = {}
        chosen = await proc._select_origin_scope(items, time.monotonic()+10, stats, supporting=supporting)
        self.assertEqual(len(chosen), 7)
        self.assertEqual(proc.enricher.preflight_community.await_count, 4)
        self.assertEqual(stats["work_census"]["allocation"]["local_only"], 3)
        self.assertEqual(stats["work_census"]["allocation"]["overflow"], 5)

    async def test_expired_deadline_never_mints_comparisons_or_spends_model_budget(self):
        proc = focus_process()
        proc.paper_author_gate = PaperAuthorGate(request_limit=0)
        proc.enricher.preflight_community = AsyncMock()
        stats = {}
        chosen = await proc._select_origin_scope([comparison(i) for i in range(10, 16)],
                                                time.monotonic()-1, stats)
        self.assertEqual(chosen, [])
        proc.enricher.preflight_community.assert_not_awaited()
        self.assertEqual(stats["work_census"]["outcomes"], {"opportunity_wait": 6})
        proc.analyzer.prefetch_origin_eligibility.assert_not_awaited()
        self.assertEqual(stats["work_census"]["allocation"]["overflow"], 0)
        self.assertNotIn("screen_out", stats["work_census"]["outcomes"])

    async def test_full_local_pass_needs_no_event_hint_or_provider_slot(self):
        from paradigms.models import EvidenceType
        from scripts.replay_agenda import selection_contract
        items = [comparison(n, known=False) for n in range(11, 20)]
        for item in items:
            item.summary = "A decoder with separate memory for each modality."
            item.title = "Multimodal memory under sparse attention " + item.identifiers["arxiv"][-3:]
        supporting = []
        for n, item in enumerate(items):
            post = mention("Code for " + item.title)
            post.evidence_type = EvidenceType.IMPLEMENTATION
            post.url = f"https://github.com/ExampleLab/memory{n}"
            post.metrics = {"stars": 500}
            post.source = "official-repository-release"
            post.raw.update(relationship="official_release_repository", independence="publisher")
            if n in (0, 1, 2):
                post.summary = "This repository brings together research papers and technical reports."
            supporting.append(post)
        proc = focus_process()
        gate = proc.paper_author_gate = PaperAuthorGate(request_limit=0)
        proc.enricher.preflight_community = AsyncMock()
        stats = {}
        chosen = await proc._select_origin_scope(items, time.monotonic()+10, stats, supporting=supporting)
        self.assertEqual({i.fingerprint for i in chosen}, {i.fingerprint for i in items[3:]})
        self.assertEqual(proc.enricher.preflight_community.await_count, 2)
        self.assertEqual(stats["research_focus"]["input_count"], 9)
        self.assertGreaterEqual(stats["work_census"]["allocation"]["local_positive"], 4)
        for item in items[:3]:
            row = proc._review_rows[item.fingerprint]
            if not row.get("query_planned"):
                self.assertEqual(row["outcome"], "opportunity_wait")
        rendered = {i.fingerprint: n for n,i in enumerate(chosen, 1)}
        check = lambda: selection_contract(items, proc._review_rows, rendered, gate, stats)["issues"]
        self.assertFalse(check())
        rendered.pop(chosen[0].fingerprint)
        rendered[items[0].fingerprint] = 1
        self.assertEqual(check(), {"unqualified_prompt": 1, "missing_positive_prompt": 1})

    async def test_strong_queue_crosses_second_window_but_429_stops_new_http(self):
        items = [origin(n) for n in range(1, 115)]
        for item in items:
            item.raw["event_recall_key"] = "lead"
        for status in (404, 429):
            agenda = Agenda(items, options=self.options)
            gate = PaperAuthorGate(concurrency=1, transport=httpx.MockTransport(
                lambda req: httpx.Response(status)))
            await gate.check(agenda.rank(items), time.monotonic()+10, identity_plan=agenda.identity_plan)
            agenda.record_identities(gate)
            self.assertEqual(gate.requests, 1 if status == 429 else len(items))
            self.assertEqual(agenda.budget["identity_top_wait"], len(items)-gate.requests)
            self.assertFalse(any(gate.admits(i) for i in items))

    def test_elastic_overflow_cannot_spend_the_investigation_reserve(self):
        from paradigms.paper_author_gate import IDENTITY_BASE
        hot = [origin(i) for i in range(1, 130)]
        for item in hot:
            item.raw["event_recall_key"] = "recent"
        peers = [comparison(i) for i in range(200, 270)]
        for item in peers:
            item.raw["priority_researcher_match"] = True
        report, legacy = origin(300), origin(301)
        report.raw.update(origin_kind="technical_report",
                          origin_classification_reason="explicit_document_metadata:technical_report")
        legacy.raw.update(origin_kind="technical_report", query_group="technical_reports")
        records = [*hot, *peers, report, legacy]
        agenda = Agenda(records, options=self.options)
        planned = agenda.identity_plan(records)
        self.assertEqual(planned, [*hot, *peers[:IDENTITY_BASE], report])
        self.assertEqual(agenda.budget["identity_reserved_investigations"], IDENTITY_BASE)
        self.assertEqual(agenda.supplement_plan([report]), [report])
        self.assertFalse(any(i.raw.get("research_focus") for i in planned))

    async def test_v5_frozen_rank_survives_storage_and_reserve_protects_deep(self):
        from tests import test_v0_delivery as fixture
        helper = fixture.V0DeliveryTests()
        helper.store = ParadigmStore(Path(self.enterContext(tempfile.TemporaryDirectory())) / "db")
        items = [comparison(n) for n in range(10, 15)]
        proc = helper.process(fixture.batch(items), accepted=True)
        proc.delivery_contract_version = 5
        proc.paper_author_gate = PaperAuthorGate(request_limit=0)
        proc.analyzer.enable_batch_prefilter = True
        proc.analyzer.origin_benefits = {}
        async def qualify(batch):
            for item in batch:
                proc.analyzer.origin_benefits[item.fingerprint] = benefit_receipt(BENEFIT, item)
            return {i.fingerprint: ("full_review", "fixture") for i in batch}
        proc.analyzer.prefetch_origin_eligibility = qualify
        calls = []
        analyze = proc.analyzer.run
        async def extract(batch):
            calls.extend(i.fingerprint for i in batch)
            return await analyze(batch)
        proc.analyzer.run = extract
        end = time.monotonic()+60
        with (patch.object(config, "PARADIGM_ORIGIN_PREFILTER_BATCH_SIZE", 1),
              patch("agents.paradigm_orchestrator._execution_deadlines", return_value=(end,end-60,end,60))):
            stats = await proc.run(reference_time=NOW)
        saved = helper.store.campaigns.get(proc.campaign.campaign_id, load_discovery=False)
        self.assertFalse(stats.get("research_stage_interrupted"))
        self.assertEqual(len(calls), 5)
        self.assertEqual(calls, saved.stats["origin_scope"])
        self.assertEqual(stats["work_census"]["allocation"]["overflow"], 3)
        self.assertGreater(stats["research_service"]["protected_deep_turns"], 0)

    async def test_arxiv_keeps_whole_transport_page_but_honors_explicit_safety(self):
        from sources.arxiv_source import ArxivSource
        rows = [origin(n) for n in range(4)]
        for hard in (None, 2):
            source = ArxivSource(query_result_limit=2, max_results=hard)
            source._request = AsyncMock(return_value=httpx.Response(200,
                text='<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>one</id></entry></feed>'))
            with (patch.object(source, "_parse_atom_feed", return_value=rows),
                  patch.object(source, "_page_state", return_value=(4, False))):
                received = await source._fetch_query(None,"test",result_limit=2)
            self.assertEqual(received, rows[:hard])
            self.assertEqual(source._request.await_count, 1)
            self.assertEqual(source.saturated_windows, 0 if hard else 1)

