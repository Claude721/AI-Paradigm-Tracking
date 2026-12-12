import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts.historical_route_check import open_snapshot, parse_selection, review_route
from tests import test_report_paper_history as fixtures
from tests.test_production_failure_regressions import client_for, synthesis_payload


class HistoricalRouteContracts(unittest.TestCase):
    def test_only_one_numeric_run_and_route(self):
        self.assertEqual(parse_selection('{"run_id":123,"key":"one-route"}'), (123, "one-route"))
        for value in (
            '{"run_id":"123","key":"one-route"}',
            '{"run_id":true,"key":"one-route"}',
            '{"run_id":123,"key":["one","two"]}',
            '{"run_id":123,"key":"a/b"}',
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_selection(value)

    def test_snapshot_requires_matching_provenance_and_is_immutable(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "state").mkdir()
            (root / "audit").mkdir()
            db = root / "state" / "paradigm_radar.db"
            with sqlite3.connect(db) as conn:
                conn.execute("CREATE TABLE example (x INTEGER)")
            meta = root / "state" / "state-meta.json"
            sha = "a" * 40
            meta.write_text(json.dumps({"run_id": "123", "commit_sha": sha}))
            (root / "audit" / "run_audit_latest.json").write_text(json.dumps({
                "runtime": {"commit_sha": sha},
                "pipeline_stats": {"reference_time": fixtures.REFERENCE.isoformat(), "ordinary_discovery_lookback_days": 7},
            }))
            conn, reference, days = open_snapshot(root, 123)
            try:
                self.assertEqual((reference, days), (fixtures.REFERENCE, 7))
                with self.assertRaises(sqlite3.OperationalError):
                    conn.execute("INSERT INTO example VALUES (1)")
            finally:
                conn.close()
            with self.assertRaises(ValueError):
                open_snapshot(root, 124)

    def test_workflow_historical_job_does_not_inject_other_keys_or_publish(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/one-route-acceptance.yml").read_text()
        _, job = workflow.split("  historical-route:", maxsplit=1)
        for forbidden in ("SMTP", "TAVILY", "SUB_AGENT", "actions: write", "weekly-radar"):
            self.assertNotIn(forbidden, job)
        self.assertIn("actions: read", job)
        self.assertIn("secrets.MAIN_AGENT_LLM_API_KEY", job)
        self.assertIn("inputs.live_authorized", job)


class SingleJudgmentReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_association_does_not_spend_another_request(self):
        fixture = fixtures.FormalReportPaperHistoryTests()
        fixture.setUp()
        try:
            value = fixture.merged()
            fake, calls = client_for(synthesis_payload([0]))
            outcome = await review_route(fixture.store, value, None, fake, "offline", fixtures.REFERENCE, 7)
            self.assertEqual(outcome["status"], "judgment_incomplete")
            self.assertEqual(calls.await_count, 1)
        finally:
            fixture.tmp.cleanup()

    async def test_retained_paper_does_not_republish_from_historical_window(self):
        fixture = fixtures.FormalReportPaperHistoryTests()
        fixture.setUp()
        try:
            value = fixture.merged()
            fake, calls = client_for(synthesis_payload([0, 1]))
            outcome = await review_route(fixture.store, value, None, fake, "offline", fixtures.REFERENCE, 7)
            self.assertTrue(outcome["original_paper_supported"])
            self.assertEqual(outcome["historical_window_primary_urls"], [fixture.paper.url])
            self.assertFalse(outcome["would_enter_report_after_dedup"])
            self.assertEqual(calls.await_count, 1)
        finally:
            fixture.tmp.cleanup()
