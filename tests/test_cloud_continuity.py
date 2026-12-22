"""Exercise the actual SQLite/ZIP boundaries with no network, model or email."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from datetime import timedelta
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import config
from database.paradigm_store import ParadigmStore
from database.state_migration import migrate_state
from notifications import email_notifier as mailer
from scripts import cloud_state as cloud, force_handoff
from tests import test_research_archive as archive, test_weekly_publication as weekly, test_v0_delivery as fixture


def artifact(kind, run=110, attempt=1, *, branch="main"):
    suffix = "" if attempt == 1 else f"-attempt-{attempt}"
    return {"name": f"paradigm-radar-{kind}-{run}{suffix}", "id": run*10+attempt,
            "created_at": "2026-12-06T09:00:00Z", "expired": False,
            "workflow_run": {"id": run, "head_branch": branch, "head_sha": "a"*40,
                             "repository_id": 13, "head_repository_id": 13}}


class Snapshots(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / cloud.DB
        ParadigmStore(self.db)
        self.enterContext(patch.dict(os.environ, GITHUB_RUN_ID="110", GITHUB_RUN_ATTEMPT="1", GITHUB_SHA="a"*40))

    def pack(self, row, **overrides):
        path = self.root / (row["name"] + ".zip")
        meta = cloud.metadata(self.db)
        meta.update(overrides)
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(self.db, cloud.DB)
            z.writestr(cloud.META, json.dumps(meta))
        row["digest"] = "sha256:" + cloud.sha256(path)
        return row

    def download(self, row, target):
        shutil.copyfile(self.root / (row["name"] + ".zip"), target)

    def test_overlapping_window_persists_query_rotation_then_seals_and_restores(self):
        from tests.test_momentum_acquisition import visited
        from paradigms.research_agenda import visit_key
        from database.research_campaign import recent_queries
        store = ParadigmStore(self.db)
        stamp = fixture.NOW
        next_run = stamp + timedelta(days=2)
        work = visited(fixture.origin(), stamp)
        campaign = store.campaigns.begin(reference_time=stamp, ordinary_days=7,
            high_signal_days=7, bootstrap=False, seeds=[])
        store.campaigns.save_discovery(campaign.campaign_id, fixture.batch([work]))
        with store._connect() as db:
            db.execute("UPDATE research_campaigns SET status='delivered', updated_at=?", (stamp.isoformat(),))
            self.assertEqual(recent_queries(db, next_run, 7, memo={}), {visit_key(work)})
        for days in (3, 7, 30):
            self.assertEqual(store.recent_queries(next_run, days), {visit_key(work)} if days == 7 else set())
        with store._connect() as db:
            rows = db.execute("SELECT result_json FROM research_stage_cache").fetchall()
            self.assertEqual(len(rows), 3)
            self.assertTrue(all(isinstance(json.loads(row[0]), dict) for row in rows))
        migrate_state(self.db, config.PARADIGM_STATE_SCHEMA_VERSION)
        groups = cloud.catalog([self.pack(artifact("v0-state"))], "main", 13)
        dest = self.root/"restored"
        cloud.restore(groups, dest, self.download)
        restored = ParadigmStore(dest/cloud.DB)
        self.assertEqual(restored.recent_queries(next_run, 7), {visit_key(work)})
        self.assertEqual(cloud.inventory(self.db), cloud.inventory(dest/cloud.DB))

    def test_old_visit_arrays_upgrade_but_invalid_rows_and_other_arrays_are_rejected(self):
        data = [[fixture.NOW.isoformat(), "work", False]]
        with sqlite3.connect(self.db) as db:
            db.execute("INSERT INTO research_stage_cache VALUES (?,?,?,?)",
                       ("query-visits-v3:7", "snapshot", json.dumps(data), "old"))
        migrate_state(self.db, config.PARADIGM_STATE_SCHEMA_VERSION)
        store = ParadigmStore(self.db)
        self.assertEqual(store.campaigns.cache_get("query-visits-v3:7", "snapshot"), {"visits":data})
        for stage, value in (("other", []), ("query-visits-v3:7", {"visits":[["bad","work",True]]}),
                             ("query-visits-v3:7", {"visits":[[fixture.NOW.isoformat(),"work","false"]]})):
            with self.assertRaises(ValueError):
                store.campaigns.cache_save(stage, "invalid", value)
        self.assertEqual(cloud.inventory(self.db)["research_stage_cache"], 1)

    def test_rescue_includes_wal_but_never_participates_in_automatic_restore(self):
        db = sqlite3.connect(self.db)
        self.addCleanup(db.close)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("INSERT INTO research_stage_cache VALUES ('other','bad','[]','stamp')")
        db.commit()
        with self.assertRaisesRegex(ValueError, "研究子阶段缓存损坏"):
            migrate_state(self.db, config.PARADIGM_STATE_SCHEMA_VERSION)
        cloud.rescue(self.root)
        dest = self.root/"rescue"
        meta = json.loads((dest/"rescue.json").read_text())
        self.assertFalse(meta["automatic_restore"])
        self.assertEqual(meta["database_sha256"], cloud.sha256(dest/cloud.DB))
        self.assertEqual(cloud.inventory(dest/cloud.DB)["research_stage_cache"], 1)
        self.assertFalse((dest/cloud.META).exists())
        self.assertFalse(cloud.catalog([artifact("rescue")], "main", 13))

    def test_newest_across_pages_retries_and_branches(self):
        first = self.pack(artifact("v0-state"))
        retry = self.pack(artifact("v0-state", attempt=2), run_attempt=2)
        foreign = artifact("v0-state", run=333)
        foreign["workflow_run"]["head_repository_id"] = 12
        expired = dict(artifact("v0-state", run=888), expired=True)
        groups = cloud.catalog([first, foreign, expired, artifact("v0-state", 550, branch="other"), retry], "main", 13)
        self.assertEqual(len(groups), 2)
        dest = self.root/"restore"
        self.assertEqual(cloud.restore(groups, dest, self.download), retry["name"])
        self.assertEqual(cloud.inventory(dest/cloud.DB), cloud.inventory(self.db))
        self.assertEqual(json.loads((dest/cloud.META).read_text())["run_attempt"], 2)

    def test_corrupt_latest_falls_back_but_transport_failure_never_rolls_back(self):
        first = self.pack(artifact("v0-state"))
        retry = self.pack(artifact("v0-state", attempt=2), run_attempt=2, replay_inventory={})
        groups = cloud.catalog([first, retry], "main", 13)
        dest = self.root/"restore"
        with self.assertRaises(subprocess.TimeoutExpired):
            cloud.restore(groups, dest, lambda *_: self.fail_download())
        self.assertFalse((dest/cloud.DB).exists())
        self.assertEqual(cloud.restore(groups, dest, self.download), first["name"])

    @staticmethod
    def fail_download():
        raise subprocess.TimeoutExpired("gh", 1)

    def test_missing_or_wrong_identity_or_digest_cannot_cold_start(self):
        for row in (None, self.pack(artifact("v0-state"), run_id="111"),
                    dict(self.pack(artifact("v0-state", attempt=2), run_attempt=2), digest="sha256:"+"0"*64)):
            with self.assertRaises(ValueError):
                cloud.restore(cloud.catalog([row] if row else [], "main", 13), self.root/"restore", self.download)
            self.assertFalse((self.root/"restore"/cloud.DB).exists())

    def test_background_handoff_never_splices_attempts(self):
        kinds = ("v0-state", "report", "audit")
        first = [artifact(k) for k in kinds]
        retry = [artifact(k, attempt=2) for k in kinds]
        self.assertEqual(force_handoff.source_set({"id":110}, first[:1]+retry[1:]), (None, {}))
        attempt, files = force_handoff.source_set({"id":110}, first+retry)
        self.assertEqual(attempt, 2)
        self.assertTrue(all("attempt-2" in f["name"] for f in files.values()))

    def test_real_shell_stages_preserve_post_failure_save_and_restore_order(self):
        text = Path(".github/workflows/weekly-radar.yml").read_text()
        self.assertLess(text.index("id: upload_state"), text.index("id: force_handoff"))
        self.assertLess(text.index("id: upload_state"), text.index("id: continuation"))
        self.assertIn("steps.pipeline.outcome == 'success'", text)
        self.assertIn("python -m scripts.cloud_state seal", text)
        self.assertIn("python -m scripts.cloud_state restore", text)
        rescue = text.split("id: rescue_state",1)[1].split("      - name:",1)[0]
        self.assertIn("steps.upload_state.outcome != 'success'", rescue)
        self.assertIn("always()", rescue)
        self.assertIn("python -m scripts.cloud_state rescue", rescue)
        for item in ("state", "audit", "report"):
            block = text.split("id: upload_"+item+"\n",1)[1].split("      - name:",1)[0]
            self.assertIn("always()", block)
            self.assertIn("github.run_attempt", block)
            self.assertNotIn(".private", block)


class Reports(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.V0DeliveryTests.setUp
    process = weekly.WeeklyPublicationTests.process
    publish = weekly.WeeklyPublicationTests.publish
    generator = weekly.WeeklyPublicationTests.generator

    async def test_confirmed_memo_without_state_only_prevents_exact_republication(self):
        process = self.process(accepted=True)
        stats = await process.run(reference_time=fixture.NOW)
        result, job, _ = await self.publish(process, stats)
        route = job.candidates[0]
        report = Path(result["report_path"])
        identity = {"commit_sha": "a"*40}
        stats = dict(delivery_scope=result["delivery_scope"], published_route_count=1,
                     report_date=job.report_date, delivery_key=job.delivery_key, report_path=report.name)
        record = dict(status="completed", runtime=identity, pipeline_stats=stats)
        result = dict(result, runtime=identity, email_sent=True, report_path=report.name)
        groups = cloud.catalog([artifact("report"), artifact("audit")], "main", 13)
        dest = ParadigmStore(self.path/"previous.db")

        def download(row, target):
            with zipfile.ZipFile(target, "w") as archive:
                if target.name == "audit.zip":
                    archive.writestr("pipeline_result.json", json.dumps(result))
                    archive.writestr("run_audit_latest.json", json.dumps(record))
                else:
                    archive.write(report, report.name)
            row["digest"] = "sha256:" + cloud.sha256(target)

        def restore():
            cloud.recover_confirmations(groups, dest.db_path, "2026-12-01T00:00:00Z", download)

        result["email_sent"] = False
        restore()
        result["email_sent"] = True
        stats["delivery_key"] = "0"*64
        restore()
        self.assertEqual(dest.prepare_report([route]), [route])
        stats["delivery_key"] = job.delivery_key
        restore()
        restore()
        self.assertEqual(dest.prepare_report([route]), [])
        route.mechanism += "本轮新增机制。"
        self.assertEqual(dest.prepare_report([route]), [route])
        self.assertEqual(cloud.inventory(dest.db_path)["research_campaigns"], 0)
        self.assertEqual(cloud.inventory(dest.db_path)["report_outbox"], 0)
        with dest._connect() as db:
            receipts = db.execute("SELECT value FROM radar_meta WHERE key GLOB 'delivery-receipt:*'").fetchall()
        self.assertEqual(len(receipts), 1)
        self.assertEqual(json.loads(receipts[0][0])["report_content"], report.read_text())

    async def test_delivered_body_survives_then_only_exact_receipt_can_restore_it(self):
        process = self.process(accepted=True)
        stats = await process.run(reference_time=fixture.NOW)
        result, job, _ = await self.publish(process, stats)
        report = Path(result["report_path"])
        expected = report.read_text()
        self.assertEqual(self.store.get_report_job(job.delivery_key).report_content, expected)
        with self.store._connect() as db:
            db.execute("UPDATE report_outbox SET report_content=''")
        group = cloud.catalog([artifact(kind) for kind in ("report", "audit", "v0-state")], "main", 13)
        audit = {"report_path": str(report), "delivery_key": "unrelated"}
        result = {"email_sent": True}

        def download(row, target):
            with zipfile.ZipFile(target, "w") as bundle:
                if "report-" in row["name"]:
                    bundle.write(report, report.name)
                else:
                    bundle.writestr("pipeline_result.json", json.dumps(result))
                    bundle.writestr("run_audit_latest.json", json.dumps({"pipeline_stats":audit}))
            row["digest"] = "sha256:" + cloud.sha256(target)

        self.assertEqual(cloud.recover_bodies(group, self.store.db_path, download), 0)
        audit["delivery_key"] = job.delivery_key
        result["email_sent"] = False
        self.assertEqual(cloud.recover_bodies(group, self.store.db_path, download), 0)
        result["email_sent"] = True
        self.assertEqual(cloud.recover_bodies(group, self.store.db_path, download), 1)
        self.assertEqual(cloud.recover_bodies(group, self.store.db_path, download), 0)
        self.assertEqual(self.store.get_report_job(job.delivery_key).report_content, expected)

    async def test_partial_smtp_refusal_preserves_the_outbox(self):
        import main
        from paradigms.weekly_delivery import prepare_weekly_delivery
        process = self.process(accepted=True)
        stats = await process.run(reference_time=fixture.NOW)
        generator = self.generator()
        selected, stats, drafts = await prepare_weekly_delivery(self.store, generator, process.pending_delivery,
                                                                stats, report_date=stats["report_date"])
        job = self.store.enqueue_report(selected, stats, report_date=stats["report_date"])
        for key, body in drafts.items():
            self.store.save_report_fragment(job.delivery_key, key, body)
        with patch.multiple(config, EMAIL_PUSH_ENABLED=True, EMAIL_PUSH_REQUIRED=True, SMTP_USE_SSL=True,
                SMTP_USERNAME="sender@offline.invalid", SMTP_PASSWORD="fixture", SMTP_HOST="smtp.offline.invalid",
                SMTP_TO=["one@offline.invalid","two@offline.invalid"]), patch.object(mailer.smtplib, "SMTP_SSL") as smtp, \
                patch.object(weekly.run_audit, "write", return_value={"audit_markdown_path":"offline.md"}):
            smtp.return_value.__enter__.return_value.send_message.return_value = {"two@offline.invalid": (550,b"refused")}
            with self.assertRaisesRegex(RuntimeError, "recipients"):
                await main._deliver_paradigm_job(self.store, generator, job, recovered=False)
        self.assertEqual(self.store.load_pending_report_job().delivery_key, job.delivery_key)
        self.assertEqual(cloud.inventory(self.store.db_path)["report_deliveries"], 0)


class DataMail(archive.ArchiveFixture, unittest.TestCase):
    def test_multipart_bytes_and_failure_before_merge(self):
        from research_archive import read_mail_attachment, ArchiveError
        self.call()
        original = self.root/"review.zip"
        self.store.export(original)
        with patch.object(config, "EMAIL_MAX_ATTACHMENT_BYTES", 2048), patch.object(mailer, "_deliver_message") as send:
            mailer._send_review_archive_sync(original, {})
        self.assertGreater(send.call_count, 1)
        for call in send.call_args_list:
            attachment, = call.args[0].iter_attachments()
            target = self.root/attachment.get_filename()
            payload = attachment.get_payload(decode=True)
            self.assertLessEqual(len(payload), 2048)
            target.write_bytes(payload)
        self.assertEqual(read_mail_attachment(target), original.read_bytes())
        target.write_bytes(b"wrong bytes")
        with self.assertRaisesRegex(ArchiveError, "checksum"):
            read_mail_attachment(target)
        target.unlink()
        with self.assertRaises(ArchiveError):
            read_mail_attachment(self.root/next(send.call_args_list[0].args[0].iter_attachments()).get_filename())
