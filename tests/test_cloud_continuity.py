"""Exercise the actual SQLite/ZIP boundaries with no network, model or email."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import config
from database.paradigm_store import ParadigmStore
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
