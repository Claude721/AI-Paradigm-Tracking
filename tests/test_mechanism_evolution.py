"""Early discovery, provisional cross-paper comparisons and evidence-bound evolution."""
import copy
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import config
from database.paradigm_store import ParadigmStore, RouteHistoryIndex
from paradigms.analyzer import ParadigmAnalyzer, ParadigmSynthesizer, _bounded_synthesis_evidence
from paradigms.clustering import cluster_extractions
from paradigms.evidence_association import supported_origins
from paradigms.mechanism_links import active_axes
from paradigms.models import candidate_from_dict, TechnicalEvidence, EvidenceType
from paradigms.paper_author_gate import PaperAuthorGate
from paradigms.research_focus import trial_lead, assess, probe
from reports.paradigm_generator import _candidate_dossier, _compact_route_dossier
from runtime_clock import research_window
from scripts.replay_agenda import outcomes
from tests.test_agenda_budget import comparison
from tests.test_agenda_replay import NOW
from tests.test_paradigm_pipeline import rubric_answers
from tests.test_production_failure_regressions import client_for, synthesis_payload
from tests.test_research_focus import focus_process
from tests.test_v0_delivery import batch


AXES = dict(object="latent transition state", operation="gate inference update", signal="prediction residual")
OLDER = "The predictor gates its state update with the previous transition error."
NEWER = "Our controller uses a delayed discrepancy to filter writes during inference."


def extract(item, name, mechanism, *, axes=AXES):
    return ParadigmAnalyzer._from_payload(item, dict(
        canonical_name=name, mechanism=mechanism, thesis="识别何时需要改变推理状态。",
        route_family="状态表示", problem_shift="状态更新不再固定。", keywords=["latent state"],
        mechanism_axes=axes, innovation_types=["architecture"],
        rubric_answers=rubric_answers(["architecture"])))


def payload():
    return {**synthesis_payload([0, 1]), "mechanism_comparison": {
        "dimension": "signal", "passages": [{"index": 0, "quote": NEWER}, {"index": 1, "quote": OLDER}]}}


class MechanismDiscovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(research_window(NOW, lookback_days=7))
        self.store = ParadigmStore(Path(self.enterContext(tempfile.TemporaryDirectory())) / "radar.db")
        old, new = comparison(101, known=False), comparison(102, known=False)
        old.published_at, new.published_at = "2026-11-18", "2026-12-11"
        old.summary, new.summary = OLDER, NEWER
        self.old, self.new = self.store.observe_origins([old, new])[0]
        self.first = extract(self.old, "Latent filtering", "根据预测误差选择性地改写隐状态。")
        self.second = extract(self.new, "写入控制", "推断时以延迟的偏差调节内部转移。")
        self.second.route_family = "Online correction"
        self.second.problem_shift = "限制长期推断中的误差传播。"
        self.second.keywords = ["delayed write"]

    async def test_first_work_without_consensus_reaches_reading_on_neutral_comparison(self):
        self.enterContext(patch.object(config, "PARADIGM_DIRECTION_SIGNALS_ENABLED", False))
        self.enterContext(patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", True))
        value = comparison(211, known=False)
        value.title = "Untitled control study"
        method = "We introduce an inference rule that gates state writes using the last prediction error. "
        result = "In experiments, our method achieves 81% accuracy versus 59% for the baseline."
        value.summary = method + result
        process = focus_process()
        process.paper_author_gate = PaperAuthorGate(request_limit=0)
        process.enricher.preflight_community = AsyncMock()
        chosen = await process._select_origin_scope([value], time.monotonic()+8, {})
        self.assertEqual([item.fingerprint for item in chosen], [value.fingerprint])
        self.assertEqual(process._review_rows[value.fingerprint]["research_lane"], "comparison")
        self.assertEqual(trial_lead(value)["result_quote"], result)
        value.summary = method + result.replace("81% accuracy versus 59%", "12ms latency versus 24ms")
        self.assertTrue(trial_lead(value))
        for bad in ["", result.replace("81%", "50%"), result.replace("59%", "120%"),
                    result.replace("59%", "29ms"), result.replace("59%", "59% recall"),
                    result.replace("our method", "a prior method"), result.replace("In experiments", "We predict"),
                    result.replace("for the baseline", "on another task")]:
            value.summary = method + bad
            self.assertFalse(trial_lead(value), bad)
            self.assertEqual(assess(probe(value))["decision"], "watch")

    def pair(self):
        previous = cluster_extractions([self.first])[0]
        self.store.save_candidates([previous])
        aligned = self.store.attach_history(cluster_extractions([self.second]))[0]
        self.assertEqual(aligned.key, previous.key)
        self.assertEqual([x.fingerprint for x in aligned.evidence], [self.new.fingerprint, self.old.fingerprint])
        self.assertFalse(aligned.mechanism_origin_support)
        self.assertEqual(len(supported_origins(aligned)), 1)
        return aligned

    def test_renamed_directions_match_both_batch_and_stream_without_assigning_support(self):
        for items in ([self.first, self.second], [self.second, self.first]):
            self.assertEqual(len(cluster_extractions(items)), 1)
        pair = self.pair()
        self.assertEqual(len(pair.mechanism_hints), 2)
        self.store.save_candidates([pair])
        restored = self.store.load_candidate_snapshots({pair.key})[0]
        self.assertEqual(active_axes(restored), {tuple(AXES.values())})
        for item in restored.evidence:
            item.source_revision = "new"
        self.assertFalse(active_axes(restored))

    def test_conflicting_operation_is_a_separate_branch_even_under_identical_names(self):
        self.second = extract(self.new, self.first.canonical_name, self.first.mechanism,
                              axes={**AXES, "operation": "train auxiliary predictor"})
        combined = cluster_extractions([self.first, self.second])
        self.assertEqual(len({item.key for item in combined}), 2)
        self.store.save_candidates([combined[0]])
        separate = self.store.attach_history(cluster_extractions([self.second]))[0]
        self.assertEqual(separate.key, combined[1].key)
        self.assertEqual(len(separate.evidence), 1)
        self.store.save_candidates([separate])
        self.second.canonical_name = "Another name"
        repeated = self.store.attach_history(cluster_extractions([self.second]))[0]
        self.assertEqual(repeated.key, separate.key)
        self.assertEqual(len(repeated.evidence), 1)

    def test_legacy_topic_or_same_family_cannot_absorb_an_unrelated_early_mechanism(self):
        self.first.mechanism_axes = {}
        self.store.save_candidates(cluster_extractions([self.first]))
        for name in (self.first.canonical_name, "alternative"):
            value = extract(self.new, name, "把输入预处理成固定长度分块。", axes={"object": "unknown"})
            self.assertFalse(value.mechanism_axes)
            separate = self.store.attach_history(cluster_extractions([value]))[0]
            self.assertNotEqual(separate.key, self.first.normalized_key)
            self.assertEqual(len(separate.evidence), 1)

    def test_ambiguous_history_and_same_report_siblings_do_not_collapse(self):
        previous = cluster_extractions([self.first])[0]
        sibling = copy.deepcopy(previous)
        sibling.key = "related-branch"
        for ordered in ([previous, sibling], [sibling, previous]):
            index = RouteHistoryIndex([(item.key, item) for item in ordered])
            value = self.store.attach_history(cluster_extractions([self.second]), history_index=index)[0]
            self.assertEqual(value.key, self.second.normalized_key)
        self.old.raw["origin_kind"] = "technical_report"
        self.first.mechanism_id = "report-a"
        another = copy.deepcopy(self.first)
        another.mechanism_id = "report-b"
        self.assertEqual(len(cluster_extractions([self.first, another])), 2)

    async def test_current_and_prior_sources_must_both_reach_main_before_comparison(self):
        pair = self.pair()
        comment = TechnicalEvidence(source="forum", evidence_type=EvidenceType.COMMUNITY_DISCUSSION,
                                    title="Related discussion", url="https://example.org/comment",
                                    summary="Details. " * 200)
        pair.evidence.insert(1, comment)
        details = _bounded_synthesis_evidence(pair.evidence, candidate=pair, char_budget=1450)
        self.assertEqual([r["index"] for r in details["records"]
                          if not r.get("detail_deferred_due_to_context")][:2], [0, 2])
        pair.evidence.pop(1)
        client, call = client_for(payload())
        await ParadigmSynthesizer(client=client, model="offline").run([pair])
        self.assertEqual(call.await_count, 1)
        self.assertIn("mechanism_comparison", call.await_args.kwargs["messages"][0]["content"])
        self.assertEqual(len(supported_origins(pair)), 2)
        self.store.save_candidates([pair])
        restored = self.store.load_candidate_snapshots({pair.key})[0]
        for dossier in (_compact_route_dossier, _candidate_dossier):
            view = dossier(restored)["mechanism_comparison"]
            self.assertTrue(view["publication_order_known"])
            self.assertEqual([x["quote"] for x in view["passages"]], [OLDER, NEWER])
            self.assertNotIn("mechanism_hints", dossier(restored))
        for date in ("", self.new.published_at, "2028-01-01"):
            other = copy.deepcopy(restored)
            other.evidence[1].published_at = date
            self.assertFalse(_candidate_dossier(other)["mechanism_comparison"]["publication_order_known"])
        for attr in ("source_revision", "summary"):
            other = candidate_from_dict(restored.to_dict())
            setattr(other.evidence[1], attr, "changed")
            self.assertFalse(_compact_route_dossier(other)["mechanism_comparison"])
        restored.mechanism += "改变了操作。"
        self.assertFalse(_candidate_dossier(restored)["mechanism_comparison"])

    async def test_bad_comparison_is_discarded_without_losing_a_valid_technical_judgment(self):
        original = self.pair()
        for case in ("mirror", "foreign", "invented", "dropped", "excluded", "bridge", "unknown_dimension"):
            pair, result = copy.deepcopy(original), payload()
            entries = result["mechanism_comparison"]["passages"]
            if case == "mirror":
                pair.evidence[1].identifiers["arxiv"] = pair.evidence[0].identifiers["arxiv"]
            if case == "foreign":
                entries[0]["index"] = 99
            if case == "invented":
                entries[1]["quote"] = "The baseline has an invented result."
            if case == "dropped":
                result["mechanism_support_evidence_indices"] = [0]
            if case == "excluded":
                result["mechanism_support_evidence_indices"] = [1]
                result["excluded_evidence_indices"] = [0]
            if case == "bridge":
                pair.evidence[1].identifiers["doi"] = "10.1000/reference"
                other = comparison(103)
                other.identifiers.update(doi="10.1000/reference", arxiv=pair.evidence[0].identifiers["arxiv"])
                pair.evidence.append(other)
            if case == "unknown_dimension":
                result["mechanism_comparison"]["dimension"] = "industry_consensus"
            client, call = client_for(result)
            await ParadigmSynthesizer(client=client, model="offline").run([pair])
            self.assertEqual(call.await_count, 1, case)
            self.assertTrue(pair.mechanism_origin_support, case)
            self.assertFalse(_candidate_dossier(pair)["mechanism_comparison"], case)

    async def test_two_long_documents_fit_the_real_route_writer_and_do_not_create_events(self):
        pair = self.pair()
        for item in pair.evidence:
            item.raw["document_excerpt"] = item.summary + " More context." * 2000
        before = pair.report_signature
        client, _ = client_for(payload())
        await ParadigmSynthesizer(client=client, model="offline").run([pair])
        dossier = _compact_route_dossier(pair)
        self.assertEqual(len(dossier["primary_sources"]), 2)
        self.assertEqual(len(dossier["mechanism_comparison"]["passages"]), 2)
        self.assertEqual(pair.report_signature, before)
        self.assertFalse(pair.freshness_assessment)

    async def test_replay_finds_different_operation_as_a_question_and_never_as_shared_support(self):
        pair = self.pair()
        client, _ = client_for(payload())
        await ParadigmSynthesizer(client=client, model="offline").run([pair])
        branch = extract(comparison(113, known=False), "Residual training", "训练另一条分支估计状态。",
                         axes={**AXES, "operation": "train auxiliary predictor"})
        other = cluster_extractions([branch])[0]
        campaign = self.store.campaigns.begin(reference_time=NOW, ordinary_days=7, high_signal_days=30,
                                              bootstrap=False, seeds=[], delivery_contract_version=5)
        key = campaign.campaign_id
        self.store.campaigns.save_discovery(key, batch([self.new, self.old, branch.evidence]))
        self.store.campaigns.include(key, "deep", [(other.key, "new", other.to_dict())])
        with self.store._connect() as db:
            db.execute("UPDATE research_campaigns SET status='delivered', delivery_key='test' WHERE campaign_id=?",
                       (key,))
            db.execute("""INSERT INTO report_deliveries
                (paradigm_key,report_signature,report_path,payload_json,delivered_at,report_kind,delivery_key)
                VALUES (?,?,'offline.md',?,?,'new','test')""",
                (pair.key, pair.report_signature, json.dumps(pair.to_dict()), NOW.isoformat()))
            result = outcomes(db, key, "test", {}, "train auxiliary predictor")
            self.assertEqual(result[other.key]["snapshot"], "research_input")
            self.assertFalse(result[other.key]["supported_materials"])
        replay = subprocess.run([sys.executable, "scripts/replay_agenda.py", str(self.store.db_path),
                                 "--find", "gate-inference update"], capture_output=True, text=True, check=True)
        data = json.loads(replay.stdout.strip().splitlines()[-1])
        route = data["observed_routes"][pair.key]
        self.assertEqual(route["snapshot"], "delivery")
        self.assertCountEqual(route["supported_materials"], [self.new.url, self.old.url])
        self.assertEqual(route["comparison"]["dimension_to_check"], "signal")
        self.assertEqual(route["other_branches_to_check"], [
            {"key": other.key, "name": other.name, "check_difference": "operation"}])
