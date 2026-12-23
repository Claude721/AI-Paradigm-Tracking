"""Private archive regression tests. No cloud, SMTP or provider calls."""
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch
import zipfile

from scripts import cos_archive as archive
from scripts import review_archive
from tests.test_research_archive import ArchiveFixture


class Status(Exception):
    def get_status_code(self):
        return self.args[0]


class MemoryCOS:
    def __init__(self):
        self.data = {}

    def get_bucket_acl(self, **kwargs):
        return {"CannedACL": "private", "Owner": {"ID": "owner"},
                "AccessControlList": {"Grant": [{"Grantee": {"ID": "owner"}}]}}

    def get_bucket_versioning(self, **kwargs):
        return {"VersioningConfiguration": None}

    def head_object(self, *, Key, **kwargs):
        if Key not in self.data:
            raise Status(404)
        return {"Content-Length": str(len(self.data[Key]))}

    def get_bucket_policy(self, **kwargs):
        raise Status(404)

    def put_object(self, *, Key, Body, ForbidOverwrite, **kwargs):
        if ForbidOverwrite != "true":
            raise AssertionError
        if Key in self.data:
            raise Status(409)
        self.data[Key] = Body.read()

    def get_object(self, *, Key, **kwargs):
        if Key not in self.data:
            raise Status(404)
        raw = io.BytesIO(self.data[Key])
        return {"Body": Mock(get_raw_stream=lambda: raw, get_stream=lambda size: iter(lambda: raw.read(size), b""))}


class Retention(unittest.TestCase):
    def setUp(self):
        self.client = MemoryCOS()
        self.store = archive.COS(self.client, "private-100")
        self.a = archive.Attempt("110", 2, "a"*40)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.github = Mock()
        self.github.download.side_effect = lambda row, path: shutil.copyfile(self.root/row["name"], path)
        self.group = {}
        for kind in ("audit", "report", "v0-state"):
            name = self.a.name(kind)[:-4]
            with zipfile.ZipFile(self.root/name, "w") as z:
                z.writestr("weekly-archive-request.json", '{"version":1}')
            self.group[kind] = dict(name=name, digest="sha256:"+archive.sha256(self.root/name))

    def test_public_or_unknown_bucket_refused(self):
        self.client.get_bucket_acl = Mock(return_value={"CannedACL": "public-read"})
        with self.assertRaises(ValueError):
            archive.COS(self.client, "bucket")
        self.client.get_bucket_acl = MemoryCOS().get_bucket_acl
        self.client.get_bucket_versioning = Mock(return_value={"Status": "Enabled"})
        with self.assertRaises(ValueError):
            archive.COS(self.client, "bucket")
        self.client.get_bucket_versioning = MemoryCOS().get_bucket_versioning
        self.client.get_bucket_policy = Mock(return_value={"Policy": "{}"})
        with self.assertRaises(ValueError):
            archive.COS(self.client, "bucket")
        self.client.get_bucket_policy = Mock(side_effect=Status(403))
        with self.assertRaises(Status):
            archive.COS(self.client, "bucket")

    def test_retry_after_timeout_never_replaces_existing_object(self):
        put = self.client.put_object
        def timeout(**kwargs):
            put(**kwargs)
            raise TimeoutError
        self.client.put_object = timeout
        with self.assertRaises(TimeoutError):
            self.store.save("name", b"original")
        self.client.put_object = put
        self.store.save("name", b"original")
        with self.assertRaises(ValueError):
            self.store.save("name", b"conflict")
        self.assertEqual(self.client.data["name"], b"original")

    def test_only_close_after_readback_resume_and_restore(self):
        name = archive.key(self.a, self.a.name("reviews"))
        self.store.save(name, b"fixture")
        def verify(attempt, paths):
            self.assertEqual(set(paths), {"v0-state", "audit", "report", "reviews"})
            self.assertEqual(paths["reviews"].read_bytes(), b"fixture")
            return {"kind": "research"}
        with patch.object(archive, "verify", side_effect=ValueError):
            with self.assertRaises(ValueError):
                archive.collect(self.store, self.github, self.a, self.group)
        self.assertIsNone(archive.read_manifest(self.store, self.a))
        with patch.object(archive, "verify", side_effect=verify):
            self.assertEqual(archive.collect(self.store, self.github, self.a, self.group), "archived")
            count = self.github.download.call_count
            self.assertEqual(archive.collect(self.store, self.github, self.a, self.group), "verified")
            self.assertEqual(count, self.github.download.call_count)
            del self.client.data[archive.key(self.a, self.a.name("report"))]
            self.assertEqual(archive.collect(self.store, self.github, self.a, self.group), "archived")
            archive.restore(self.store, self.a, self.root)
            self.assertTrue((self.root/"110-2"/"COMPLETE.json").exists())
            self.assertIsNone(archive.read_manifest(self.store, archive.Attempt("110", 1, "a"*40)))
            with self.assertRaises(ValueError):
                archive.restore(self.store, self.a, self.root)
            self.client.data[name] = b"damaged"
            with self.assertRaises(ValueError):
                archive.restore(self.store, self.a, self.root/"scratch")
            self.assertFalse((self.root/"scratch"/"110-2").exists())

    def test_malformed_artifact_and_rescue_cannot_close(self):
        self.group["audit"]["digest"] = "sha256:"+"f"*64
        with self.assertRaises(ValueError):
            archive.collect(self.store, self.github, self.a, self.group)
        with self.assertRaises(ValueError):
            archive.finish(self.store, self.a, {"rescue": self.root/self.group["v0-state"]["name"]})
        self.assertIsNone(archive.read_manifest(self.store, self.a))

    def test_sync_ignores_forks_and_keeps_other_runs_on_failure(self):
        run = dict(head_branch="main", head_sha=self.a.commit, event="schedule",
                   repository=dict(id=1), head_repository=dict(id=1), run_attempt=2,
                   path=".github/workflows/weekly-radar.yml")
        self.github.runs.return_value = [dict(run, id=108, head_repository=dict(id=3)),
                                         dict(run, id=109), dict(run, id=110)]
        self.github.artifacts.side_effect = [TimeoutError("private"), [
            dict(row, id=i, created_at="2026-01-01", expired=False,
                 workflow_run=dict(id=110, head_sha=self.a.commit, repository_id=1,
                                   head_repository_id=1, head_branch="main"))
            for i, row in enumerate(self.group.values())]]
        with patch.dict(os.environ, {"DEFAULT_BRANCH": "main", "GITHUB_REPOSITORY_ID": "1"}), \
                patch.object(archive, "collect", return_value="archived") as collect, \
                patch("sys.stdout", new_callable=io.StringIO) as log:
            with self.assertRaises(archive.ArchiveCheck):
                archive.reconcile(self.store, self.github)
            self.assertNotIn("private", log.getvalue())
            self.assertEqual(collect.call_count, 1)
            self.assertEqual(collect.call_args.args[2], self.a)
            self.assertEqual(set(collect.call_args.args[3]), set(self.group))

    def test_probe_and_missing_secrets_never_print_provider_response(self):
        with patch.object(archive.COS, "configured", return_value=self.store), \
                patch("sys.argv", ["archive", "probe"]), patch("os.umask"), \
                patch("sys.stdout", new_callable=io.StringIO) as log:
            self.assertEqual(archive.main(), 0)
            self.client.head_object = Mock(side_effect=RuntimeError("secret"))
            self.assertEqual(archive.main(), 1)
            self.assertNotIn("secret", log.getvalue())

    def test_unmarked_history_does_not_enter_private_bucket(self):
        with zipfile.ZipFile(self.root/self.group["audit"]["name"], "w") as z:
            z.writestr("unrelated", "pre-configuration")
        self.group["audit"]["digest"] = "sha256:"+archive.sha256(self.root/self.group["audit"]["name"])
        self.assertEqual(archive.collect(self.store, self.github, self.a, self.group), "prior_or_smoke")
        self.assertFalse(self.client.data)
        with self.assertRaises(archive.ArchiveCheck):
            archive.collect(self.store, self.github, self.a, self.group, required=True)

    def test_review_receipt_bound_to_attempt_even_with_matching_digest(self):
        from scripts.weekly_archive import verify_reviews
        data = b"sample"
        receipt = dict(archive_sha256=hashlib.sha256(data).hexdigest(), archive_bytes=len(data),
                       calls=0, origins=0, judgments=0, capture_errors=0, capture_status_known=True,
                       replay_stages=[])
        with patch("research_archive.read_bundle", return_value={
                "capture-status.json": {"runs": {"110:1:other": {"errors": []}}}}):
            with self.assertRaises(ValueError):
                verify_reviews(self.a, data, receipt)


class Fallback(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    async def test_no_extra_email_until_storage_failed(self):
        import research_archive as ledger
        self.call()
        ledger.review_archive.checkpoint()
        for fail in (False, True):
            with patch.dict(os.environ, {"COS_ARCHIVE_BUCKET": "fixture"}, clear=True), \
                    patch.object(archive, "store_reviews", side_effect=TimeoutError if fail else None), \
                    patch("notifications.email_notifier.send_review_archive_email", new=AsyncMock()) as send, \
                    patch("sys.stdout", new_callable=io.StringIO) as output:
                await review_archive.mail_archive(self.directory, self.root / f"reviews-{fail}.zip")
                receipt = json.loads(output.getvalue())
                self.assertEqual(receipt["smtp_accepted"], fail)
                self.assertEqual(receipt["cos_verified"], not fail)
                self.assertEqual(send.await_count, int(fail))
