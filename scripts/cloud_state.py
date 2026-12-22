"""Trusted, rolling weekly state and exact historical reports. No research or mail."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import zipfile

DB = "paradigm_radar.db"
META = "state-meta.json"
STATE_LIMIT = 4 * 1024**3
ARTIFACT = re.compile(r"paradigm-radar-(v0-state|report|audit)-(\d+)(?:-attempt-([1-9]\d*))?")
TABLES = ("research_campaigns", "campaign_work", "research_attempts", "work_reviews",
          "research_stage_cache", "report_outbox", "report_deliveries", "origin_research_state",
          "evidence_state", "paradigms", "provider_credit_requests")


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inventory(path):
    """A missing table in an existing snapshot must not migrate to an empty one unnoticed."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        counts = {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in TABLES}
        counts["delivered"], counts["retained_bodies"] = db.execute("""
            SELECT count(*), count(nullif(report_content,'')) FROM report_outbox WHERE status='delivered'
        """).fetchone()
        for stage, n in db.execute("""SELECT stage,count(*) FROM research_stage_cache
                WHERE stage IN ('mechanism-history-v1','direction-review-v1') GROUP BY stage"""):
            counts[stage] = n
        return counts


def metadata(path, **extra):
    import config
    from runtime_provenance import runtime_provenance
    if not path.is_file() or path.stat().st_size > STATE_LIMIT:
        raise ValueError("状态数据库缺失或超出可恢复大小")
    with closing(sqlite3.connect(path)) as db:
        if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise ValueError("数据库仍有活动写入，不能上传不完整状态")
    version = runtime_provenance()
    return dict(extra, schema_version=config.PARADIGM_STATE_SCHEMA_VERSION,
                landscape_version=json.loads(Path("taxonomy/frontier_landscape.json").read_text())["version"],
                run_id=os.getenv("GITHUB_RUN_ID", "local"), run_attempt=int(os.getenv("GITHUB_RUN_ATTEMPT", "1")),
                commit_sha=os.getenv("GITHUB_SHA", version["commit_sha"]), source_fingerprint=version["source_fingerprint"],
                replay_inventory=inventory(path), database_sha256=sha256(path))


def rescue(directory):
    """Preserve a consistent SQLite copy even if domain validation cannot run.

    Never emit a state-meta.json or a name accepted by the automatic restore.
    """
    path = directory / DB
    folder = directory / "rescue"
    folder.mkdir(exist_ok=True)
    copy = folder / DB
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source, \
            closing(sqlite3.connect(copy)) as dest:
        source.backup(dest)
    info = dict(run_id=os.environ["GITHUB_RUN_ID"], run_attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
                commit_sha=os.environ["GITHUB_SHA"], database_sha256=sha256(copy),
                automatic_restore=False)
    (folder / "rescue.json").write_text(json.dumps(info) + "\n")


def catalog(entries, branch, repository_id):
    """Sort across pages. Never combine a rerun with a different attempt."""
    groups = {}
    for row in entries:
        match = ARTIFACT.fullmatch(row["name"])
        run = row.get("workflow_run") or {}
        if (not match or row["expired"] or str(run.get("id")) != match[2]
                or run.get("head_branch") != branch or str(run.get("repository_id")) != str(repository_id)
                or run.get("head_repository_id") != run.get("repository_id")
                or not re.fullmatch("[0-9a-f]{40}", run.get("head_sha") or "")):
            continue
        key = (match[2], int(match[3] or 1), run["head_sha"])
        group = groups.setdefault(key, {})
        if match[1] in group and group[match[1]]["id"] != row["id"]:
            raise ValueError("同一次运行有多份同名制品，无法确定来源")
        group[match[1]] = row

    def state_order(group):
        state = group[1].get("v0-state")
        return (state["created_at"], state["id"]) if state else ("", 0)
    return sorted(groups.items(), key=state_order, reverse=True)


def github_download(row, target):
    endpoint = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/artifacts/{int(row['id'])}/zip"
    with target.open("xb") as stream:
        subprocess.run(["gh", "api", endpoint], stdout=stream, check=True, timeout=240)


def checked_download(row, target, download):
    download(row, target)
    if "sha256:" + sha256(target) != row.get("digest"):
        raise ValueError("GitHub 制品摘要不一致")


def extract_state(archive, directory, identity):
    run_id, attempt, commit = identity
    with zipfile.ZipFile(archive) as z:
        if sorted(z.namelist()) != sorted([DB, META]) or z.getinfo(META).file_size > 1024**2:
            raise ValueError("状态制品缺少唯一的数据库和元数据")
        info = json.loads(z.read(META))
        if (not isinstance(info, dict) or str(info.get("run_id")) != run_id or info.get("commit_sha") != commit
                or info.get("run_attempt", 1) != attempt):
            raise ValueError("状态运行编号、重跑序号或代码版本不匹配")
        db = directory / DB
        size = z.getinfo(DB).file_size
        if not 0 < size <= STATE_LIMIT or shutil.disk_usage(directory).free < size * 2:
            raise OSError("状态需要更多磁盘空间或已超出恢复上限")
        with z.open(DB) as source, db.open("xb") as target:
            shutil.copyfileobj(source, target, 1024**2)
    if "database_sha256" in info or "replay_inventory" in info:
        if info.get("database_sha256") != sha256(db) or info.get("replay_inventory") != inventory(db):
            raise ValueError("数据库或回放清单与上传版本不符")
    return info


def restore(groups, directory, download=github_download):
    from database.state_migration import migrate_state
    directory.mkdir(parents=True, exist_ok=True)
    for identity, group in groups:
        state = group.get("v0-state")
        if not state:
            continue
        with tempfile.TemporaryDirectory(dir=directory) as location:
            scratch = Path(location)
            target = scratch / "state.zip"
            # A network or disk fault says nothing about the newest state.
            # Do not publish an older DB over it or repeat a confirmed mail.
            try:
                checked_download(state, target, download)
                info = extract_state(target, scratch, identity)
                migrate_state(scratch / DB, info["schema_version"])
            except (ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
                print(f"::warning::{state['name']} 校验失败 ({type(exc).__name__})，尝试上一份快照")
                continue
            recover_confirmations(groups, scratch / DB, state["created_at"], download)
            (scratch / DB).replace(directory / DB)
            (directory / META).write_text(json.dumps(info) + "\n")
            print(f"已恢复 {state['name']}，校验并迁移完成")
            return state["name"]
    raise ValueError("所有未过期状态快照均不可用，拒绝静默从空状态启动。仅首次部署或明确重建时手动选择 reset_state。")


def read_member(archive, name, limit):
    with zipfile.ZipFile(archive) as z:
        if z.namelist().count(name) != 1 or z.getinfo(name).file_size > limit:
            raise ValueError("历史报告或审计文件缺失、重复或过大")
        return z.read(name)


def _confirmation(identity, group, tmp, download):
    """A delivered memo can outlive its failed state upload. Require exact route identities."""
    run_id, attempt, commit = identity
    audit, report = tmp / "audit.zip", tmp / "report.zip"
    checked_download(group["audit"], audit, download)
    result = json.loads(read_member(audit, "pipeline_result.json", 8 * 1024**2))
    if result.get("email_sent") is not True or result.get("result_kind") != "weekly_memo":
        return None
    record = json.loads(read_member(audit, "run_audit_latest.json", 32 * 1024**2))
    stats = record["pipeline_stats"]
    routes = stats["delivery_scope"]["routes"]
    date = stats["report_date"]
    name = f"paradigm_radar_{date}.md"
    if (record["status"] != "completed" or record["runtime"]["commit_sha"] != commit
            or result["runtime"]["commit_sha"] != commit or not routes
            or result["delivery_scope"]["routes"] != routes
            or len(routes) != result["published_route_count"] or len(routes) != stats["published_route_count"]
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date)
            or Path(result["report_path"]).name != name or Path(stats["report_path"]).name != name):
        raise ValueError("交付范围与审计不符")
    pairs = sorted((r["key"], r["signature"]) for r in routes)
    if (len({key for key, _ in pairs}) != len(pairs)
            or any(not key or not re.fullmatch("[0-9a-f]{64}", sig) for key, sig in pairs)):
        raise ValueError("交付签名不完整")
    spec = dict(report_date=date, candidates=pairs)
    key = hashlib.sha256(json.dumps(spec, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    if key != stats["delivery_key"]:
        raise ValueError("无法用实际发表路线复算交付键")
    checked_download(group["report"], report, download)
    raw = read_member(report, name, 16 * 1024**2)
    if not raw.strip():
        raise ValueError("周报正文为空")
    return dict(run_id=run_id, attempt=attempt, commit_sha=commit, delivery_key=key,
                report_date=date, routes=routes, report_content=raw.decode("utf-8"),
                report_sha256=hashlib.sha256(raw).hexdigest(),
                report_digest=group["report"]["digest"], audit_digest=group["audit"]["digest"])


def recover_confirmations(groups, path, after, download=github_download):
    """Preserve exact deduplication only. Never manufacture candidate payloads or a completed campaign."""
    with closing(sqlite3.connect(path)) as db:
        for identity, group in groups:
            if (not {"audit", "report"} <= group.keys() or "v0-state" in group
                    or group["audit"]["created_at"] <= after):
                continue
            try:
                with tempfile.TemporaryDirectory() as location:
                    receipt = _confirmation(identity, group, Path(location), download)
            except (ValueError, TypeError, KeyError, AttributeError, OSError, zipfile.BadZipFile,
                    subprocess.SubprocessError) as exc:
                print(f"::warning::运行 {identity[0]} 缺少状态，交付回执无法核实 ({type(exc).__name__})")
                continue
            if receipt:
                with db:
                    db.execute("INSERT OR IGNORE INTO radar_meta(key,value,updated_at) VALUES (?,?,?)",
                               ("delivery-receipt:" + receipt["delivery_key"], json.dumps(receipt, ensure_ascii=False),
                                group["audit"]["created_at"]))
                print(f"::warning::运行 {identity[0]} 仅恢复周报原稿和 {len(receipt['routes'])} 条交付签名，缺少研究状态")


def recover_bodies(groups, path, download=github_download, *, seconds=100):
    """Copy only confirmed, exactly paired public reports; never infer a delivery by date."""
    stop = time.monotonic() + seconds
    with closing(sqlite3.connect(path)) as db:
        missing = dict(db.execute("""SELECT delivery_key, report_name FROM report_outbox
            WHERE status='delivered' AND report_content=''"""))
        initial = len(missing)
        for identity, group in groups:
            if not missing or time.monotonic() >= stop:
                break
            if not {"report", "audit", "v0-state"} <= group.keys():
                continue
            try:
                with tempfile.TemporaryDirectory() as location:
                    audit, report = (Path(location) / f"{name}.zip" for name in ("audit", "report"))
                    checked_download(group["audit"], audit, download)
                    result = json.loads(read_member(audit, "pipeline_result.json", 8 * 1024**2))
                    stats = json.loads(read_member(audit, "run_audit_latest.json", 32 * 1024**2))["pipeline_stats"]
                    key = stats.get("delivery_key")
                    if result.get("email_sent") is not True or key not in missing:
                        continue
                    name = missing[key]
                    if (not re.fullmatch(r"paradigm_radar_\d{4}-\d{2}-\d{2}\.md", name)
                            or Path(stats["report_path"]).name != name):
                        continue
                    checked_download(group["report"], report, download)
                    body = read_member(report, name, 16 * 1024**2).decode("utf-8")
                    if not body.strip():
                        continue
            except (ValueError, KeyError, TypeError, OSError, zipfile.BadZipFile, subprocess.SubprocessError) as exc:
                print(f"::warning::历史正文 {identity[0]} 暂不可核验 ({type(exc).__name__})")
                continue
            with db:
                db.execute("""UPDATE report_outbox SET report_content=? WHERE delivery_key=?
                    AND report_name=? AND status='delivered' AND report_content=''""", (body, key, name))
            missing.pop(key)
    if missing:
        print("::warning::部分已交付正文缺少可核验的原稿，未用其他运行或模型重写补齐")
    print(f"找回已交付正文 {initial - len(missing)} 份，仍缺 {len(missing)} 份")
    return initial - len(missing)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["restore", "seal", "recover-bodies", "rescue"])
    parser.add_argument("--catalog", type=Path, default=Path("logs/state-artifacts.jsonl"))
    parser.add_argument("--directory", type=Path, default=Path("database"))
    args = parser.parse_args()
    path = args.directory / DB
    if args.action == "rescue":
        rescue(args.directory)
        return
    if args.action == "seal":
        info = metadata(path)
        (args.directory / META).write_text(json.dumps(info, sort_keys=True) + "\n")
        print("回放清单", info["replay_inventory"])
        return
    groups = catalog((json.loads(line) for line in args.catalog.read_text().splitlines() if line.strip()),
                     os.environ["DEFAULT_BRANCH"], os.environ["GITHUB_REPOSITORY_ID"])
    if args.action == "restore":
        restore(groups, args.directory)
    else:
        recover_bodies(groups, path)


if __name__ == "__main__":
    main()
