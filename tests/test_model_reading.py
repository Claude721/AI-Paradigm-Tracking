"""No model transport: negative previews, legacy headers and bounded evidence."""
import copy
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx
import config
from paradigms.analyzer import (ParadigmAnalyzer, _bounded_synthesis_evidence,
                                _mechanism_material, _reading_material)
from paradigms.authorship import report_title_page
from paradigms.enrichment import EvidenceEnricher
from paradigms.paper_author_gate import PaperAuthorGate
from paradigms.propagation import certify_diffusion
from paradigms.research_focus import assess, probe
from runtime_clock import research_window
from tests.test_agenda_replay import HEADER, NOW, TITLE, canary, mention
from tests.test_propagation_policy import route, post
from tests.test_research_focus import focus_process


FRONT = HEADER.replace("<p>", '<article class="ltx_document"><p>Technical Report</p><p>', 1)


class ModelReading(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(research_window(NOW, lookback_days=7))
        self.enterContext(patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", True))
        self.enterContext(patch.object(config, "PARADIGM_DIRECTION_SIGNALS_ENABLED", False))
        self.item = canary()
        self.process = focus_process()
        self.process.analyzer.prefetch_origin_eligibility = AsyncMock(
            return_value={self.item.fingerprint: ("screen_out", "仅见摘要")})
        self.deadline = time.monotonic()+8

    def gate(self, body=FRONT, limit=2):
        gate = PaperAuthorGate(request_limit=limit, transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text=body) if body else httpx.Response(429)))
        self.process.paper_author_gate = gate
        return gate

    async def choose(self):
        self.stats = {}
        return await self.process._select_origin_scope([self.item], self.deadline, self.stats,
            supporting=[mention(TITLE)])

    async def test_verified_front_page_gets_index_not_automatic_technical_pass(self):
        gate = self.gate()
        self.assertEqual(await self.choose(), [self.item])
        self.assertEqual(self.item.raw["origin_kind"], "technical_report")
        self.assertEqual(self.stats["origin_scope_qualification"]["screened_out"], 0)
        self.assertEqual(gate.requests, 1)
        analyzer = ParadigmAnalyzer(client=object(), enable_batch_prefilter=True, paper_author_gate=gate)
        with patch("paradigms.analyzer.run_audit.chat_completion") as llm:
            failed = await analyzer.run([self.item])
            llm.assert_not_called()
        self.assertNotIn(failed[0].rubric_assessment.get("decision"), {"deep_dive", "reject"})
        self.item.raw["document_excerpt"] = "Actual report section on an intervention."
        with patch.object(analyzer, "_request_report_index", AsyncMock(return_value=(
                [], "", "只包含已有机制的说明"))) as index:
            result = await analyzer.run([self.item])
        self.assertIn("Actual report section", index.await_args.args[1])
        self.assertFalse(result[0].is_candidate)

    async def test_old_verified_header_is_supplemented_once_and_never_lost(self):
        gate = self.gate()
        await gate.check([self.item], self.deadline)
        old = dict(gate.result(self.item))
        old.pop("report_title_page")
        for body, limit in [("", 1), (FRONT, 0), (FRONT, 1)]:
            gate = self.gate(body, limit)
            gate._save(self.item, copy.deepcopy(old))
            selected = await self.choose()
            self.assertEqual(bool(selected), bool(body and limit))
            self.assertTrue(gate.admits(self.item))
            self.assertEqual(gate.requests, limit)
            self.assertEqual(gate.result(self.item)["author"], old["author"])

    async def test_ordinary_paper_and_citations_do_not_inherit_report_protection(self):
        self.gate(HEADER)
        self.assertFalse(await self.choose())
        self.assertEqual(self.stats["origin_scope_qualification"]["screened_out"], 1)
        self.assertFalse(report_title_page(FRONT, "Unrelated title"))
        self.assertFalse(report_title_page(FRONT.replace("<p>Technical", "<section><p>Technical"), TITLE))
        self.assertFalse(report_title_page(FRONT.replace("Technical Report", "Related Technical Report"), TITLE))

    async def test_optional_report_header_cannot_spend_dependency_reserve(self):
        from paradigms.paper_author_gate import DEPENDENCY_RESERVE
        gate = self.gate(limit=None)
        await gate.check([self.item], self.deadline)
        gate.result(self.item).pop("report_title_page")
        gate.requests = gate.request_limit - DEPENDENCY_RESERVE
        await gate.refresh_report_headers([self.item], self.deadline)
        self.assertEqual(gate.request_limit - gate.requests, DEPENDENCY_RESERVE)
        self.assertTrue(gate.admits(self.item))
        self.assertNotIn("report_title_page", gate.result(self.item))

    async def test_legacy_report_labels_require_actual_document_metadata_before_preview(self):
        self.gate(HEADER)
        self.item.raw.update(origin_kind="technical_report", query_group="technical_reports")
        self.assertFalse(await self.choose())
        self.item.raw.update(origin_kind="technical_report", arxiv_comment="Technical Report")
        self.assertEqual(await self.choose(), [self.item])
        self.assertTrue(self.item.raw["origin_classification_reason"].startswith("explicit_document_metadata:"))

    async def test_rotation_restores_title_page_only_for_unchanged_paper(self):
        from agents.paradigm_orchestrator import _restore_rotation_selection
        from database.origin_state import source_signature
        self.gate()
        self.item.source_revision = source_signature(self.item)
        saved = copy.deepcopy(self.item)
        self.item.raw["rotation_revision"] = saved.source_revision
        self.assertEqual(await self.choose(), [self.item])
        changed = copy.deepcopy(saved)
        changed.raw["arxiv_id"] = "2611.38688v5"
        self.assertFalse(_restore_rotation_selection(changed, self.item))
        self.assertNotIn("research_focus", changed.raw)
        self.assertTrue(_restore_rotation_selection(saved, self.item))
        self.assertEqual(saved.raw["origin_kind"], "technical_report")
        self.assertEqual(saved.published_at, self.item.published_at)

    async def test_current_work_signals_not_stale_reputation_trigger_hydration(self):
        value = probe(self.item)
        value.evidence.append(mention(TITLE))
        self.item.raw["research_focus"] = assess(value)
        self.item.raw["research_focus"]["basis"] = [{"kind":"work_bound_news"}]
        other = copy.deepcopy(self.item)
        other.summary += " changed"
        enricher = EvidenceEnricher()
        enricher.documents.hydrate = AsyncMock(return_value={})
        await enricher.hydrate_priority_origins([self.item, other])
        enricher.documents.hydrate.assert_awaited_once_with(self.item)

    def test_late_section_reaches_both_index_and_mechanism(self):
        body = "start " * 8000 + "MethodSection tests the routing decision. " * 60 + "tail"
        self.item.raw["document_excerpt"] = body
        self.item.summary = "summary " * 400
        material = _reading_material(self.item.summary, body, limit=50000, label="report")
        self.assertLessEqual(len(material), 50000)
        self.assertIn("tail", material)
        focus = _mechanism_material(self.item, {"keywords":["MethodSection"], "source_evidence":["invented"]})
        self.assertLessEqual(len(focus), 3000)
        self.assertIn("tests the routing decision", focus)
        self.assertNotIn("invented", focus)

    def test_index_leads_cannot_crowd_verified_visibility_out_of_main(self):
        value = route()
        for n in range(12):
            lead = post(value, indexed=True)
            lead.url = f"https://example.org/{n}"
            lead.summary = "summary " * 100
            value.evidence.append(lead)
        value.evidence.append(post(value))
        certify_diffusion(value)
        before = copy.deepcopy(value.to_dict())
        records = _bounded_synthesis_evidence(value.evidence, candidate=value, char_budget=1800)["records"]
        self.assertEqual([r["index"] for r in records[:2]], [0,13])
        self.assertTrue(records[1]["verified_work_visibility"])
        self.assertFalse(records[1].get("detail_deferred_due_to_context"))
        self.assertEqual(value.to_dict(), before)
