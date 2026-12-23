"""A sealed production DB, provider access and SMTP are not prerequisites for review."""
import copy
import json
import subprocess
import sys
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import research_archive as archive
from database.paradigm_store import ParadigmStore
from paradigms.analyzer import ParadigmSynthesizer
from paradigms.paper_author_gate import PaperAuthorGate
from reports.paradigm_generator import ParadigmReportGenerator
from scripts.replay_agenda import check_rendered, review_input
from tests import test_v0_delivery as fixture, test_weekly_publication as weekly
from tests.test_production_failure_regressions import synthesis_payload, client_for
from tests.test_paradigm_pipeline import candidate
from tests.test_research_archive import ArchiveFixture, response


class ReviewWithoutState(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.path = self.root
        self.archive = self.store
        self.store = ParadigmStore(self.root / "business.db")

    process = weekly.WeeklyPublicationTests.process
    publish = weekly.WeeklyPublicationTests.publish
    generator = weekly.WeeklyPublicationTests.generator

    def freeze(self):
        archive.review_archive.checkpoint()
        self.assertEqual(archive.review_archive.errors, [])
        target = self.root / "week.zip"
        files = self.archive.export(target, run_prefix=archive.review_archive.run_id)
        return target, files

    def replay(self, path, *extra):
        proc = subprocess.run([sys.executable, "scripts/replay_agenda.py", "--reviews", str(path),
                               "--verify", *extra], text=True, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr[-1200:] + proc.stdout[-800:])
        return json.loads(proc.stdout.splitlines()[-1])

    async def test_unread_paper_and_support_survive_without_state_or_model_calls(self):
        paper = fixture.origin()
        paper.authors = []
        paper.raw["headers"] = {"cookie": "exclude-header"}
        support = fixture.origin(2)
        support.raw["ephemeral_content"] = True
        support.summary = "exclude-ephemeral-body"
        batch = fixture.batch([paper])
        batch.supporting = [support]
        proc = self.process(batch)
        proc.paper_author_gate = PaperAuthorGate(request_limit=0)
        proc.analyzer.enable_batch_prefilter = True
        proc.analyzer.prefetch_origin_eligibility = AsyncMock(return_value={})
        await proc.run(reference_time=fixture.NOW)
        target, files = self.freeze()
        self.assertFalse(any(k.startswith("calls/") for k in files))
        self.assertNotIn("exclude-header", json.dumps(files))
        self.assertNotIn("exclude-ephemeral-body", json.dumps(files))
        self.store.db_path.rename(self.root / "withheld.db")
        for stage in ("intake", "selection"):
            row = self.replay(target, "--snapshot", stage, "--find", paper.title)
            self.assertEqual(row["metadata_census"], 1)
            self.assertEqual(row["private_replay"]["supporting_count"], 1)
            self.assertFalse(row["private_replay"]["prior_state_supplied"])
            self.assertFalse(row["trace"][0]["historical_selected"])
            self.assertFalse(row["historical"]["delivery_checked"])
            self.assertIsNone(row["delivery_event_check"])
        self.assertFalse(self.store.db_path.exists())

    async def test_report_draft_and_final_copy_are_bound_to_the_run(self):
        proc = self.process(accepted=True)
        stats = await proc.run(reference_time=fixture.NOW)
        route = proc.pending_delivery[0]
        create = AsyncMock(return_value=response(weekly.prose(route)))
        client = NS(chat=NS(completions=NS(create=create)))
        generator = ParadigmReportGenerator(self.root, client=client, model="offline")
        result, job, _ = await self.publish(proc, stats, generator)
        target, files = self.freeze()
        calls = [v for k, v in files.items() if k.startswith("calls/") and v["stage"] == "weekly_route_draft"]
        self.assertEqual([c["candidate_key"] for c in calls], [route.key])
        self.assertEqual(calls[0]["request"]["messages"], create.await_args.kwargs["messages"])
        self.assertEqual(calls[0]["response"]["content"], weekly.prose(route))
        self.assertNotIn("PRIVATE REASONING", json.dumps(files))
        final, = [v["payload"] for k,v in files.items() if k.startswith("replay/") and v["stage"] == "rendered"]
        self.assertEqual(final["content"], (self.root / job.report_name).read_text())
        self.assertEqual(final["ordered_keys"], [route.key])
        self.assertNotIn("email_sent", final)
        result = self.replay(target)
        self.assertEqual(result["private_replay"]["rendered"],
                         dict(status="verified", routes=1, matched=1, violations=0))
        self.assertFalse(result["historical"]["delivery_checked"])
        rendered = copy.deepcopy(next(v for k,v in files.items()
                                      if k.startswith("replay/") and v["stage"] == "rendered"))
        self.assertEqual(check_rendered({}, rendered)["status"], "missing_snapshots")
        rendered["payload"]["content"] = "https://invented.invalid/"
        self.assertEqual(check_rendered(files, rendered)["status"], "editorial_violations")
        rendered["payload"]["delivery_scope"]["routes"][0]["signature"] = "wrong"
        self.assertEqual(check_rendered(files, rendered)["status"], "signature_mismatch")
        rendered["payload"]["delivery_scope"]["execution_receipts"] = []
        self.assertEqual(check_rendered(files, rendered)["status"], "research_not_completed")
        local = archive.ArchiveStore(self.root / "master")
        local.merge(target.read_bytes())
        local.merge(target.read_bytes())
        self.assertEqual(local.files(), files)

    async def test_interruption_leaves_intake_without_fabricating_a_selection(self):
        proc = self.process()
        proc._select_origin_scope = AsyncMock(side_effect=RuntimeError("offline interruption"))
        await proc.run(reference_time=fixture.NOW)
        target, files = self.freeze()
        row = self.replay(target, "--find", fixture.origin().title)
        self.assertIsNone(row["historical_scope"])
        self.assertIsNone(row["trace"][0]["historical_selected"])
        with self.assertRaises(ValueError):
            review_input(target, "selection")
        record = next(v for k,v in files.items() if k.startswith("replay/"))
        record["payload"]["discovery"]["origins"].clear()
        with self.assertRaises(archive.ArchiveError):
            archive._validate_bundle(files)

    async def test_snapshot_storage_failure_does_not_change_technical_qualification(self):
        proc = self.process(accepted=True)
        with patch.object(archive.ArchiveStore, "replay_snapshot", side_effect=OSError("secret")):
            stats = await proc.run(reference_time=fixture.NOW)
        self.assertTrue(stats["delivery_ready"])
        self.assertEqual(len(proc.pending_delivery), 1)
        self.assertTrue(archive.review_archive.errors)
        self.assertNotIn("secret", json.dumps(archive.review_archive.errors))


class CompoundRepair(unittest.IsolatedAsyncioTestCase):
    async def test_question_patch_replaces_or_appends_by_id_without_rewriting_evidence(self):
        for missing in (False, True):
            original = synthesis_payload([0])
            fixed = copy.deepcopy(original["rubric_answers"][1])
            if missing:
                original["rubric_answers"].pop(1)
            else:
                original["rubric_answers"][1]["answer"] = "invalid"
            client, send = client_for(original, {"rubric_answers": [fixed],
                "mechanism": "forbidden", "excluded_evidence_indices": [0]})
            item = candidate()
            mechanism = item.mechanism
            model = ParadigmSynthesizer(client=client, model="offline")
            model.defer_retries = True
            await model.run([item])
            self.assertEqual(item.rubric_assessment["decision"], "incomplete")
            await model.run([item])
            self.assertEqual(send.await_count, 2)
            self.assertEqual(item.rubric_assessment["decision"], "report")
            self.assertEqual(item.mechanism, mechanism)
            self.assertFalse(item.excluded_evidence)

    async def test_ambiguous_incomplete_and_foreign_repairs_stay_pending(self):
        good = synthesis_payload([0])
        fixed = good["rubric_answers"][0]
        for case in ("duplicate", "foreign", "missing_evidence", "bad_option", "ambiguous_base",
                     "another_error", "type_change", "missing_id"):
            with self.subTest(case=case):
                bad = copy.deepcopy(good)
                bad["rubric_answers"][0]["answer"] = "invalid"
                rows = [copy.deepcopy(fixed)]
                patch = {"rubric_answers": rows}
                if case == "duplicate":
                    rows.append(fixed)
                elif case == "foreign":
                    rows.append(dict(fixed, criterion_id="other_question"))
                elif case == "missing_evidence":
                    del rows[0]["evidence"]
                elif case == "bad_option":
                    rows[0]["answer"] = "not_valid"
                elif case == "ambiguous_base":
                    bad["rubric_answers"].append(fixed)
                elif case == "another_error":
                    bad["rubric_answers"][1]["answer"] = "invalid"
                elif case == "type_change":
                    patch["innovation_types"] = ["algorithm"]
                elif case == "missing_id":
                    del rows[0]["criterion_id"]
                client, send = client_for(bad, patch)
                item = candidate()
                await ParadigmSynthesizer(client=client, model="offline").run([item])
                self.assertEqual(item.rubric_assessment["decision"], "incomplete")
                self.assertEqual(send.await_count, 2)

    async def test_one_repair_sees_independent_errors_without_rewriting_evidence(self):
        good = synthesis_payload([0])
        bad = copy.deepcopy(good)
        answer = bad["rubric_answers"][0]
        answer["answer"] = "invalid_for_this_criterion"
        for node in bad["mental_model"]["resolution_ladder"]:
            node["evidence_status"] = "unlisted_kind"
        client, send = client_for(bad, {**good, "mechanism": "untrusted change", "excluded_evidence_indices": [0]})
        item = candidate()
        original = item.mechanism
        model = ParadigmSynthesizer(client=client, model="offline")
        model.defer_retries = True
        await model.run([item])
        self.assertEqual(send.await_count, 1)
        await model.run([item])
        self.assertEqual(send.await_count, 2)
        message = send.await_args.kwargs["messages"][0]["content"]
        self.assertIn(answer["criterion_id"] + " 的 answer", message)
        self.assertIn("resolution_ladder 第 1 项 evidence_status 无效", message)
        self.assertIn("resolution_ladder 第 2 项 evidence_status 无效", message)
        self.assertIn("source_fact / interpretive_compression / inference / unknown", message)
        self.assertNotEqual(item.rubric_assessment["decision"], "incomplete")
        self.assertEqual(item.mechanism, original)
        self.assertFalse(item.excluded_evidence)

    async def test_partial_repair_never_upgrades_an_invalid_node_or_adds_requests(self):
        good = synthesis_payload([0])
        bad = copy.deepcopy(good)
        bad["rubric_answers"][0]["answer"] = "not_an_option"
        bad["mental_model"]["resolution_ladder"][0]["evidence_status"] = "unverified_grade"
        client, send = client_for(bad, {"rubric_answers": good["rubric_answers"]})
        item = candidate()
        await ParadigmSynthesizer(client=client, model="offline").run([item])
        self.assertEqual(send.await_count, 2)
        self.assertEqual(item.rubric_assessment["decision"], "incomplete")
        self.assertIn("evidence_status", item.rubric_assessment["failure_reason"])
