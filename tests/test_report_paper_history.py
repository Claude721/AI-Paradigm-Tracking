"""Offline reproduction of the MSA2 paper → formal report → weekly path."""

import copy
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from database.paradigm_store import ParadigmStore, _deep_checkpoint_input_signature
from paradigms.analyzer import ParadigmSynthesizer, _bounded_synthesis_evidence
from paradigms.evidence_association import countable_evidence, mechanism_digest
from paradigms.models import EvidenceType, TechnicalEvidence, assess_candidate_freshness
from paradigms.report_paper_history import mixed_report_route
from tests.test_paradigm_pipeline import candidate, paper
from tests.test_production_failure_regressions import client_for, synthesis_payload


REFERENCE = datetime(2026, 12, 10, 9, 5, tzinfo=timezone.utc)


class FormalReportPaperHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = ParadigmStore(Path(self.tmp.name) / "radar.db")
        self.paper = paper()
        self.paper.title = "MiniMax Sparse Attention 2: Hardware-Efficient Long-Context Modeling at Frontier Scale"
        self.paper.url = "https://arxiv.org/abs/2612.07395"
        self.paper.identifiers = {"arxiv": "2612.07395"}
        self.paper.published_at = "2026-12-04T12:44:38+00:00"
        self.paper.summary = "共享单一 KV 头，索引键学习式池化，跨层提前选择块。"
        self.report = TechnicalEvidence(
            source="official-repository-release", evidence_type=EvidenceType.TECHNICAL_BLOG,
            title="MiniMax-M4 Technical Report (PDF)",
            url="https://github.com/MiniMax-AI/MiniMax-M4/blob/main/docs/MiniMax_M4_Technical_Report.pdf",
            summary="报告同时讨论稀疏注意力、蒸馏和视觉路由机制。",
            raw={"origin_kind": "technical_report", "date_basis": "report_date_unknown"},
        )
        self.paper, self.report = self.store.mark_evidence([self.paper, self.report]).accepted
        self.previous = candidate([self.paper])
        self.previous.key = "hardware-co-designed-sparse-attention-with-decoupled-indexing-and-kv-offloading"
        self.previous.name = "MiniMax Sparse Attention 2 (MSA2)"
        self.previous.route_family = "Hardware-optimized long-context sparse attention"
        self.previous.problem_shift = "稀疏索引与主注意力分离，预取关键数据块。"
        self.previous.keywords = ["sparse attention", "KV cache", "indexing"]
        self.previous.mechanism = "主分支共享 KV；索引键池化压缩，跨层提前选择并预取块。"
        self.previous.mechanism_origin_support = {
            "route_key": self.previous.key,
            "mechanism_digest": mechanism_digest(self.previous),
            "origins": {self.paper.fingerprint: self.paper.source_revision},
        }
        self.previous.freshness_assessment = assess_candidate_freshness(
            self.previous, reference_time=datetime(2026, 12, 7, tzinfo=timezone.utc), window_days=7,
        )
        self.store.save_candidates([self.previous])
        self.store.mark_reported([self.previous], Path("previous.md"))

    def merged(self):
        # Already aligned to the historical key by ordinary route matching.
        value = candidate([copy.deepcopy(self.report)])
        value.key = self.previous.key
        value.name = self.previous.name
        value.route_family = self.previous.route_family
        value.mechanism = "训练索引键池化，用较早层的状态为后层预选稀疏块。"
        return self.store.attach_history([value])[0]

    def test_history_contract_checks_delivery_against_earlier_snapshots_only(self):
        from scripts.replay_agenda import historical_contract
        from runtime_clock import research_window
        with self.store._connect() as conn, research_window(REFERENCE, lookback_days=7):
            # Archived delivery without a completed queue entry is detectable.
            conn.execute("UPDATE report_deliveries SET delivery_key='first', delivered_at='2026-12-07'")
            conn.execute("""INSERT INTO report_deliveries
                (paradigm_key,report_signature,report_path,payload_json,delivered_at,report_kind,delivery_key)
                SELECT paradigm_key,'old-edit','second.md',payload_json,'2026-12-10','update','second'
                FROM report_deliveries WHERE delivery_key='first'""")
            first, second = [historical_contract(conn, "missing", key, {}, {}, {})
                             for key in ("first", "second")]
            self.assertEqual(first["delivery_checks"]["first_delivery_allowed"], 1)
            self.assertEqual(second["delivery_checks"]["no_new_event_blocked"], 1)
            self.assertEqual(first["issues"], {"delivery_without_completed_route": 1})
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM report_deliveries").fetchone()[0], 2)

    def freshness(self, value, reference=REFERENCE):
        value.freshness_assessment = assess_candidate_freshness(value, reference_time=reference, window_days=7)
        return value.freshness_assessment

    async def test_msa2_pdf_only_answer_repairs_and_keeps_paper_without_resending(self):
        value = self.merged()
        version = _deep_checkpoint_input_signature(value)
        provisional = value.mechanism
        first = {**synthesis_payload([0]), "mechanism": provisional}
        repair = {**synthesis_payload([0, 1]), "mechanism": provisional}
        client, call = client_for(first, repair)
        await ParadigmSynthesizer(client=client, model="offline").run([value])
        self.assertEqual(call.await_count, 2)
        self.assertIn("历史论文 [1]", call.await_args_list[1].kwargs["messages"][0]["content"])
        self.assertEqual(set(value.mechanism_origin_support["origins"]), {self.paper.fingerprint, self.report.fingerprint})
        self.assertTrue(self.store.candidate_inputs_current(value))
        self.assertEqual(self.freshness(value)["recent_primary_urls"], [self.paper.url])
        self.assertEqual(value.evidence[0].published_at, "")
        self.assertNotEqual(value.report_signature, self.previous.report_signature)
        self.assertEqual(self.store.prepare_report([value]), [])
        legacy_delivery = copy.deepcopy(value)
        legacy_delivery.prior_paper_support = {}  # Some durable snapshots lack the relay.
        self.assertEqual(self.store.prepare_report([legacy_delivery]), [])
        self.store.save_candidates([value])
        reloaded = next(item for item in self.store.load_refresh_candidates() if item.key == value.key)
        self.assertEqual(_deep_checkpoint_input_signature(reloaded), version)
        self.assertEqual(self.freshness(reloaded, datetime(2026, 12, 12, tzinfo=timezone.utc))["decision"], "defer")

    def test_same_mechanism_can_reuse_receipt_even_when_paper_was_not_expanded(self):
        value = self.merged()
        value.mechanism = self.previous.mechanism
        ParadigmSynthesizer._apply_synthesis_payload(value, synthesis_payload([0]), visible_evidence_indices={0})
        self.assertTrue(countable_evidence(value, value.evidence[1]))
        self.assertEqual(self.freshness(value)["decision"], "include")
        self.assertEqual(self.store.prepare_report([value]), [])

    def test_legacy_pdf_only_receipt_recovers_paper_from_delivered_snapshot(self):
        legacy = self.merged()
        legacy.prior_paper_support = {}
        legacy.mechanism_origin_support = {"route_key": legacy.key, "mechanism_digest": mechanism_digest(legacy),
                                           "origins": {self.report.fingerprint: self.report.source_revision}}
        self.store.save_candidates([legacy])
        first, = self.store.load_refresh_candidates()
        self.assertIn(self.paper.fingerprint, first.prior_paper_support["papers"])
        self.assertEqual(self.freshness(first)["decision"], "defer")  # historical receipt alone never authorizes the rewrite
        self.assertEqual(self.store.load_candidate_snapshots({legacy.key})[0].prior_paper_support, {})

    def test_material_dated_report_can_be_an_update_but_only_once(self):
        value = self.merged()
        value.evidence[0].published_at = "2026-12-09T10:00:00Z"  # an independently established release date
        ParadigmSynthesizer._apply_synthesis_payload(value, synthesis_payload([0, 1]), visible_evidence_indices={0, 1})
        self.assertEqual(self.freshness(value)["decision"], "include")
        self.assertEqual(self.store.prepare_report([value]), [value])
        self.assertEqual(value.report_kind, "update")
        self.store.mark_reported([value], Path("update.md"))
        value.mechanism += " 措辞调整。"
        value.mechanism_origin_support["mechanism_digest"] = mechanism_digest(value)
        self.assertEqual(self.store.prepare_report([value]), [])

    def test_new_verified_uptake_updates_even_after_paper_window_then_deduplicates(self):
        value = self.merged()
        uptake = TechnicalEvidence(
            source="offline-fixture", evidence_type=EvidenceType.PRODUCT_ADOPTION,
            title="Independent implementation review", url="https://example.org/adoption/msa2",
            published_at="2026-12-11T10:00:00Z",
            raw={"relationship": "independent_adoption", "independence": "independent"},
        )
        value.evidence.append(uptake)
        ParadigmSynthesizer._apply_synthesis_payload(value, synthesis_payload([0, 1]),
                                                       visible_evidence_indices={0, 1, 2})
        self.assertEqual(self.freshness(value, datetime(2026, 12, 13, tzinfo=timezone.utc))["classification"],
                         "historical_reactivated")
        self.assertEqual(self.store.prepare_report([value]), [value])
        self.store.mark_reported([value], Path("verified-uptake.md"))
        value.mechanism += " 不同措辞。"
        value.mechanism_origin_support["mechanism_digest"] = mechanism_digest(value)
        self.assertEqual(self.store.prepare_report([value]), [])
        uptake.raw.update(metric_delta={"stars": 1}, metric_delta_observed_at="2026-12-12T10:00:00Z")
        self.freshness(value, datetime(2026, 12, 13, tzinfo=timezone.utc))
        self.assertEqual(self.store.prepare_report([value]), [])
        uptake.raw.update(metric_delta={"stars": 30}, metric_delta_observed_at="2026-12-13T10:00:00Z")
        self.freshness(value, datetime(2026, 12, 14, tzinfo=timezone.utc))
        self.assertEqual(self.store.prepare_report([value]), [value])

    def test_exclusions_and_source_revision_protection_are_not_overridden(self):
        value = self.merged()
        value.mechanism = self.previous.mechanism
        ParadigmSynthesizer._apply_synthesis_payload(value, {**synthesis_payload([0]), "excluded_evidence_indices": [1]},
                                                       visible_evidence_indices={0, 1})
        self.assertEqual([item.fingerprint for item in value.excluded_evidence], [self.paper.fingerprint])
        self.assertEqual(self.freshness(value)["decision"], "defer")
        self.store.save_candidates([value])
        restored, = self.store.load_refresh_candidates()
        self.assertFalse(restored.prior_paper_support)
        stale = self.merged()
        revision = copy.deepcopy(self.paper)
        revision.summary += " 来源正文更新。"
        updated, = self.store.mark_evidence([revision], source_observation=True).accepted
        self.assertNotEqual(updated.source_revision, self.paper.source_revision)
        self.assertFalse(self.store.candidate_inputs_current(stale))  # checked even when not used by the model

    def test_changed_mechanism_cannot_reuse_receipt_for_folded_paper(self):
        value = self.merged()
        with self.assertRaisesRegex(ValueError, "历史论文"):
            ParadigmSynthesizer._apply_synthesis_payload(value, synthesis_payload([0]), visible_evidence_indices={0})
        missing_support = synthesis_payload([1])
        missing_support.pop("mechanism_support_evidence_indices")
        with self.assertRaisesRegex(ValueError, "历史论文"):
            ParadigmSynthesizer._apply_synthesis_payload(value, missing_support, visible_evidence_indices={1})
        # In the usual budget, earlier verified papers compete with primary
        # sources, not with the last position in a large uptake tail.
        secondary = [TechnicalEvidence(source="web", evidence_type=EvidenceType.SECONDARY_INTERPRETATION,
                     title=f"讨论 {i}", url=f"https://example.org/{i}", summary="讨论" * 400) for i in range(20)]
        value.evidence[1:1] = secondary
        records = _bounded_synthesis_evidence(value.evidence, char_budget=1200, candidate=value)["records"]
        self.assertTrue(any(item["url"] == self.paper.url and not item.get("detail_deferred_due_to_context")
                            for item in records))

    def test_sibling_and_ordinary_routes_do_not_inherit_the_paper_or_mix_gate(self):
        self.store.save_candidates([self.merged()])  # Both children now share the report.
        sibling = candidate([self.report])
        sibling.key = "different-m4-mechanism"
        sibling.name = "Block-wise Expert Choice for Vision"
        sibling.route_family = "Mixture of Experts routing"
        sibling.mechanism = "按图像块路由至不同视觉专家。"
        sibling = self.store.attach_history([sibling])[0]
        self.assertEqual(sibling.key, "different-m4-mechanism")
        self.assertFalse(sibling.prior_paper_support)
        self.assertEqual(self.freshness(sibling)["decision"], "defer")
        ordinary = copy.deepcopy(self.previous)
        ordinary.mechanism += " 实验新增一个有证据的对照。"
        self.assertEqual(self.store.prepare_report([ordinary]), [])
        ordinary.evidence[0].metrics["upvotes"] = 3
        self.assertEqual(self.store.prepare_report([ordinary]), [])
        ordinary.evidence[0].raw["origin_kind"] = "technical_report"
        self.assertFalse(mixed_report_route(ordinary))  # An arXiv report is not both sides of a merge.
        self.assertEqual(self.store.prepare_report([ordinary]), [])
