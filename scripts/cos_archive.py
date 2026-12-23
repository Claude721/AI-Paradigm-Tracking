"""Private Tencent COS archive. No production models, SMTP, Git writes or deletion."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
import zipfile

from scripts.cloud_state import sha256
from scripts.weekly_archive import Attempt, verify

PREFIX = "paradigm-radar/v1"
SIZES = {"v0-state": 4096, "rescue": 4096, "reviews": 1024, "audit": 128, "report": 32}


class ArchiveCheck(ValueError):
    """Only static, non-sensitive messages may be printed in public CI."""


def check(condition, reason):
    if not condition:
        raise ArchiveCheck(reason)


def diagnostic(error):
    if isinstance(error, ArchiveCheck):
        return str(error)
    status = getattr(error, "get_status_code", lambda: None)()
    return type(error).__name__ + (f" HTTP {status}" if isinstance(status, int) else "")


def key(attempt, filename):
    return f"{PREFIX}/{attempt.run}/{attempt.number}/{filename}"


def encoded(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2).encode()


class COS:
    def __init__(self, client, bucket):
        self.client, self.bucket = client, bucket
        acl = client.get_bucket_acl(Bucket=bucket)
        grants = (acl.get("AccessControlList") or {}).get("Grant", [])
        owner = acl.get("Owner", {}).get("ID")
        check(acl.get("CannedACL") == "private" and owner and grants and all(
            g["Grantee"].get("ID") == owner and "URI" not in g["Grantee"] for g in grants),
            "Private bucket ACL required")
        # COS ignores ForbidOverwrite on versioned buckets, even when suspended.
        version = client.get_bucket_versioning(Bucket=bucket)
        check(version in ({}, {"VersioningConfiguration": None}), "Use a new unversioned bucket")
        # A bucket policy can make a private ACL public. This dedicated bucket
        # uses CAM user permissions only. Deny unknown policy/permission errors.
        try:
            client.get_bucket_policy(Bucket=bucket)
        except Exception as exc:
            if getattr(exc, "get_status_code", lambda: None)() != 404:
                raise
        else:
            raise ArchiveCheck("Use a dedicated bucket without bucket policies")

    @classmethod
    def configured(cls, *, short=False):
        from qcloud_cos import CosConfig, CosS3Client
        logging.getLogger("qcloud_cos").setLevel(logging.CRITICAL)
        region = os.getenv("COS_ARCHIVE_REGION") or "ap-shanghai"
        bucket = os.getenv("COS_ARCHIVE_BUCKET", "")
        check(re.fullmatch(r"[a-z0-9][a-z0-9-]*-[0-9]+", bucket)
              and re.fullmatch("[a-z]+-[a-z0-9-]+", region), "Invalid bucket or region")
        sid, secret = os.getenv("COS_ARCHIVE_SECRET_ID"), os.getenv("COS_ARCHIVE_SECRET_KEY")
        check(sid and secret, "Missing storage credential")
        config = CosConfig(Region=region, SecretId=sid, SecretKey=secret,
                           Scheme="https", Timeout=25 if short else 90, VerifySSL=True)
        return cls(CosS3Client(config, retry=0 if short else 2), bucket)

    def size(self, name):
        try:
            info = self.client.head_object(Bucket=self.bucket, Key=name)
        except Exception as exc:
            if getattr(exc, "get_status_code", lambda: None)() == 404:
                return None
            raise
        return int(info["Content-Length"])

    def fetch(self, name, limit, target=None):
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=name)
        except Exception as exc:
            if getattr(exc, "get_status_code", lambda: None)() == 404:
                return None
            raise
        body = response["Body"]
        with closing(body.get_raw_stream()), (target.open("xb") if target else io.BytesIO()) as out:
            for chunk in body.get_stream(1024 * 1024):
                check(out.tell() + len(chunk) <= limit, "Remote object too large")
                out.write(chunk)
            return out.tell() if target else out.getvalue()

    def save(self, name, payload):
        """Create only. Even a prior successful write followed by a timeout is safe."""
        raw = isinstance(payload, bytes)
        size = len(payload) if raw else payload.stat().st_size
        digest = hashlib.sha256(payload).hexdigest() if raw else sha256(payload)
        with (io.BytesIO(payload) if raw else payload.open("rb")) as stream:
            try:
                self.client.put_object(Bucket=self.bucket, Key=name, Body=stream,
                                       ForbidOverwrite="true", EnableMD5=True)
            except Exception as exc:
                if getattr(exc, "get_status_code", lambda: None)() not in (409, 412):
                    raise
        with tempfile.TemporaryDirectory() as temp:
            copy = Path(temp) / "readback"
            check(self.fetch(name, size, copy) == size and sha256(copy) == digest,
                  "Object conflict or failed readback")
        return {"size": size, "sha256": digest}


def store_reviews(path):
    attempt = Attempt(os.environ["GITHUB_RUN_ID"], int(os.environ["GITHUB_RUN_ATTEMPT"]),
                      os.environ["GITHUB_SHA"])
    for delay in (0, 3, 12):
        time.sleep(delay)
        try:
            COS.configured(short=True).save(key(attempt, attempt.name("reviews")), path)
            return
        except Exception:
            if delay == 12:
                raise


def read_manifest(store, attempt):
    data = store.fetch(key(attempt, "COMPLETE.json"), 1024**2)
    if data is None:
        return None
    manifest = json.loads(data)
    check(manifest["attempt"] == vars(attempt), "Archive identity conflict")
    kinds = set(manifest["files"])
    check({"v0-state", "audit", "report"} <= kinds <= SIZES.keys() - {"rescue"}
          and ("reviews" in kinds or manifest["summary"]["kind"] == "delivery_only"), "Invalid inventory")
    return manifest


def restore(store, attempt, directory):
    """Read back a whole verified attempt to a new local folder, never a live DB."""
    manifest = read_manifest(store, attempt)
    check(manifest is not None, "No verified manifest")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    final = directory / f"{attempt.run}-{attempt.number}"
    check(not final.exists(), "Destination exists")
    with tempfile.TemporaryDirectory(dir=directory) as temp:
        work = Path(temp) / "run"
        work.mkdir(mode=0o700)
        paths = {}
        for kind, entry in manifest["files"].items():
            check(kind in SIZES, "Unknown object type")
            target = work / attempt.name(kind)
            check(store.fetch(key(attempt, target.name), SIZES[kind] * 1024**2, target) == entry["size"]
                  and sha256(target) == entry["sha256"], "Restore digest mismatch")
            paths[kind] = target
        check(verify(attempt, paths) == manifest["summary"], "Restore validation failed")
        (work / "COMPLETE.json").write_bytes(encoded(manifest))
        work.rename(final)


def finish(store, attempt, paths):
    """Keep available evidence on partial failures. The final manifest is written last."""
    entries = {}
    for kind, path in paths.items():
        check(path.stat().st_size <= SIZES[kind] * 1024**2, "File exceeds restore limit")
        entries[kind] = store.save(key(attempt, attempt.name(kind)), path)
    check("rescue" not in paths, "Rescue state requires investigation")
    check("audit" in paths and "report" in paths and "v0-state" in paths, "Missing GitHub artifacts")
    with tempfile.TemporaryDirectory() as temp:
        reviews = Path(temp) / attempt.name("reviews")
        if store.fetch(key(attempt, reviews.name), SIZES["reviews"] * 1024**2, reviews) is not None:
            entries["reviews"] = {"sha256": sha256(reviews), "size": reviews.stat().st_size}
            paths = dict(paths, reviews=reviews)
        else:
            from scripts.cloud_state import read_member
            pipeline = json.loads(read_member(paths["audit"], "pipeline_result.json", 64 * 1024**2))
            check(pipeline.get("recovered_delivery_only") is True, "Missing review ZIP. Check fallback email")
        summary = verify(attempt, paths)
    manifest = dict(attempt=vars(attempt), summary=summary, files=entries)
    store.save(key(attempt, "COMPLETE.json"), encoded(manifest))
    return summary


def collect(store, github, attempt, group, *, required=False):
    """Source ZIPs are immutable GitHub artifacts. Private reviews never use that channel."""
    manifest = read_manifest(store, attempt)
    if manifest and all(store.size(key(attempt, attempt.name(kind))) == entry["size"]
                        for kind, entry in manifest["files"].items()):
        return "verified"
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        paths = {}
        for kind in ("audit", "v0-state", "rescue", "report"):
            if kind not in group:
                continue
            target = root / attempt.name(kind)
            row = group[kind]
            check(row["name"] + ".zip" == target.name and row.get("digest"), "Invalid artifact")
            github.download(row, target)
            check("sha256:" + sha256(target) == row["digest"], "Download digest mismatch")
            paths[kind] = target
            if kind == "audit":
                with zipfile.ZipFile(target) as z:
                    if "weekly-archive-request.json" not in z.namelist():
                        check(not required, "Missing weekly archive request")
                        return "prior_or_smoke"
                    check(json.loads(z.read("weekly-archive-request.json")) == {"version": 1},
                          "Unknown archive request")
        # Copy whatever survived, even when the review mail or state seal failed.
        finish(store, attempt, paths)
        return "archived"


def reconcile(store, github, run_id=None):
    from scripts.cloud_state import catalog
    repo_id = int(os.environ["GITHUB_REPOSITORY_ID"])
    branch = os.environ["DEFAULT_BRANCH"]
    if run_id:
        runs = [github.get(f"/actions/runs/{int(run_id)}")]
    else:
        runs = github.runs(100)
    problems = 0
    for run in runs:
        if (run.get("head_branch") != branch or run["event"] not in {"schedule", "workflow_dispatch"}
                or run["repository"]["id"] != repo_id or (run.get("head_repository") or {}).get("id") != repo_id
                or run["path"] != ".github/workflows/weekly-radar.yml"):
            continue
        rid = str(int(run["id"]))
        try:
            entries = github.artifacts(rid)
        except Exception as error:
            problems += 1
            print(f"::error::无法列出制品 {rid} ({type(error).__name__})")
            continue
        groups = dict(catalog(entries, branch, repo_id))
        for row in entries:
            match = re.fullmatch(r"paradigm-radar-rescue-(\d+)-attempt-(\d+)", row["name"])
            if match and match[1] == rid and not row["expired"]:
                groups.setdefault((rid, int(match[2]), run["head_sha"]), {})["rescue"] = row
        # Scheduled runs are always research. A dispatch may be a smoke check.
        if run_id and run["event"] == "schedule":
            groups.setdefault((rid, int(run["run_attempt"]), run["head_sha"]), {})
        for identity, group in groups.items():
            check(identity[0] == rid and identity[2] == run["head_sha"], "Unexpected source run")
            attempt = Attempt(*identity)
            required = bool(run_id and attempt.number == run["run_attempt"]
                            and (run["event"] == "schedule" or "v0-state" in group or "report" in group))
            if not required and "audit" not in group:
                continue
            try:
                status = collect(store, github, attempt, group, required=required)
                if status != "prior_or_smoke":
                    print(f"{attempt.run}/{attempt.number} {status}")
            except Exception as error:
                problems += 1
                print(f"::error::归档未闭合 {attempt.run}/{attempt.number} ({diagnostic(error)})")
    check(not problems, "Unfinished attempts")


def recover_reviews(store, run, number, attachment):
    """Recover a private ZIP from the fallback mail only against an archived receipt."""
    from research_archive import read_mail_attachment
    from scripts.cloud_state import read_member
    from scripts.weekly_archive import verify_reviews
    identity = Attempt(str(run), number, "0"*40)
    with tempfile.TemporaryDirectory() as temp:
        audit = Path(temp) / identity.name("audit")
        check(store.fetch(key(identity, audit.name), SIZES["audit"] * 1024**2, audit), "Missing audit")
        receipt = json.loads(read_member(audit, "review-mail-receipt.json", 1024**2))
        data = read_mail_attachment(attachment)
        verify_reviews(identity, data, receipt)
        store.save(key(identity, identity.name("reviews")), data)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("probe")
    sub.add_parser("sync").add_argument("--run", type=int)
    recover = sub.add_parser("recover-reviews")
    recover.add_argument("run", type=int)
    recover.add_argument("attempt", type=int)
    recover.add_argument("attachment", type=Path)
    pull = sub.add_parser("restore")
    pull.add_argument("run", type=int)
    pull.add_argument("attempt", type=int)
    pull.add_argument("--directory", type=Path, default=Path(".private/weekly-archive/runs"))
    args = parser.parse_args()
    try:
        store = COS.configured()
        if args.command == "probe":
            name = PREFIX + "/storage-check-v1.txt"
            result = store.save(name, b"paradigm-radar archive v1\n")
            check(store.size(name) == result["size"], "HEAD check failed")
            check(store.fetch(PREFIX + "/missing-check-v1.txt", 128) is None, "Expected missing object")
            print("Private bucket access and readback OK")
        elif args.command == "sync":
            from scripts.force_artifacts import GitHubArtifacts
            reconcile(store, GitHubArtifacts(os.environ["GITHUB_REPOSITORY"]), args.run)
        elif args.command == "recover-reviews":
            recover_reviews(store, args.run, args.attempt, args.attachment)
            print("Review ZIP verified. Run sync to close the archive.")
        else:
            ident = Attempt(str(args.run), args.attempt, "0"*40)
            marker = store.fetch(key(ident, "COMPLETE.json"), 1024**2)
            check(marker, "No complete archive")
            restore(store, Attempt(ident.run, ident.number, json.loads(marker)["attempt"]["commit"]), args.directory)
            print("Restore verified")
    except Exception as error:
        # Never leak signed URLs, provider responses or credentials to public logs.
        print(f"归档检查失败 ({diagnostic(error)})。请核对私有桶、CAM 权限与本次制品。")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
