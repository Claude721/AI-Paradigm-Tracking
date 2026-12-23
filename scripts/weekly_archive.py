"""Verify one weekly attempt against the originals, independent of research and SMTP."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import tempfile

from scripts import cloud_state
from scripts.replay_agenda import review_records


@dataclass(frozen=True)
class Attempt:
    run: str
    number: int
    commit: str

    def __post_init__(self):
        if (not re.fullmatch(r"[1-9][0-9]*", self.run) or self.number < 1
                or not re.fullmatch("[0-9a-f]{40}", self.commit)):
            raise ValueError("Invalid archive identity")

    def name(self, kind):
        if kind == "reviews":
            return f"research-reviews-{self.run}-{self.number}.zip"
        suffix = f"-attempt-{self.number}" if self.number > 1 or kind == "rescue" else ""
        return f"paradigm-radar-{kind}-{self.run}{suffix}.zip"


def verify_reviews(attempt, data, receipt):
    from research_archive import read_bundle

    if (len(data) != receipt["archive_bytes"]
            or hashlib.sha256(data).hexdigest() != receipt["archive_sha256"]):
        raise ValueError("Review digest mismatch")
    files = read_bundle(data)
    prefix = f"{attempt.run}:{attempt.number}:"
    runs = files["capture-status.json"]["runs"]
    rows = [row for key, row in files.items() if key.startswith("replay/")]
    stages = sorted(row["stage"] for row in rows)
    if (not runs or any(not k.startswith(prefix) or v["errors"] for k, v in runs.items())
            or receipt["capture_status_known"] is not True or receipt["capture_errors"] != 0
            or stages != receipt["replay_stages"]
            or any(row["run_id"] not in runs for row in rows)
            or any(sum(k.startswith(kind + "/") for k in files) != receipt[kind]
                   for kind in ("origins", "calls", "judgments"))):
        raise ValueError("Review capture incomplete or wrong attempt")
    return files, rows


def verify(attempt, paths):
    """Only a matching state, audit, report and capture can close a research run."""
    audit = paths["audit"]

    def record(name):
        return json.loads(cloud_state.read_member(audit, name, 64 * 1024**2))

    runtime = record("runtime_provenance.json")
    pipeline = record("pipeline_result.json")
    report = record("run_audit_latest.json")
    stats = report["pipeline_stats"]
    if any(row["commit_sha"] != attempt.commit or row["source_fingerprint"] != runtime["source_fingerprint"]
           for row in (runtime, pipeline["runtime"], report["runtime"])):
        raise ValueError("Inconsistent runtime")
    name = Path(pipeline["report_path"]).name
    if not re.fullmatch(r"paradigm_radar_\d{4}-\d{2}-\d{2}\.md", name):
        raise ValueError("Missing report name")
    body = cloud_state.read_member(paths["report"], name, 16 * 1024**2).decode()
    if not body.strip() or not pipeline["email_sent"]:
        raise ValueError("Delivery unconfirmed")
    delivery_key = stats["delivery_key"]
    with tempfile.TemporaryDirectory() as scratch:
        info = cloud_state.extract_state(paths["v0-state"], Path(scratch),
                                         (attempt.run, attempt.number, attempt.commit))
        if (not info.get("database_sha256") or not info.get("replay_inventory")
                or info["source_fingerprint"] != runtime["source_fingerprint"]):
            raise ValueError("State inventory missing or mismatched")
        uri = (Path(scratch) / cloud_state.DB).resolve().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            row = db.execute("SELECT status,report_content FROM report_outbox WHERE delivery_key=?",
                             (delivery_key,)).fetchone()
            if row != ("delivered", body):
                raise ValueError("Outbox mismatch")
    summary = dict(report=name, health=pipeline["research_health"], routes=pipeline["published_route_count"],
                   delivery_key=delivery_key, runtime=runtime["source_fingerprint"])
    if pipeline["recovered_delivery_only"]:
        return dict(summary, kind="delivery_only")
    files, rows = verify_reviews(attempt, paths["reviews"].read_bytes(), record("review-mail-receipt.json"))
    stages = sorted(row["stage"] for row in rows)
    campaign = pipeline["research_campaign"]["campaign_id"]
    snapshot = review_records(files)[-1]
    if (any(row["campaign_id"] != campaign for row in rows)
            or len({row["run_id"] for row in rows}) != 1
            or stages not in (["intake", "rendered", "selection"], ["rendered", "selection"])
            or (pipeline["fresh_research_executed"] and "intake" not in stages)):
        raise ValueError("Incomplete replay stages")
    rendered = next(row for row in rows if row["stage"] == "rendered")
    payload = rendered["payload"]
    if (payload["content"] != body or payload["delivery_key"] != delivery_key
            or len(payload["ordered_keys"]) != summary["routes"]
            or payload["delivery_scope"]["routes"] != pipeline["delivery_scope"]["routes"]
            or snapshot["rendered"]["status"] not in {"verified", "receipt_only"}):
        raise ValueError("Report or route verification failed")
    return dict(summary, kind="research" if pipeline["fresh_research_executed"] else "resume",
                stages=stages, campaign=campaign)
