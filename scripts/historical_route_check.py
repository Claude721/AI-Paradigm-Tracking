"""One bounded MAIN judgment of a paper/report pair in a read-only cloud snapshot."""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
import sqlite3
import sys
import time
from contextlib import nullcontext
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# This entry point never loads local credentials or archives prompts.
if __name__ == "__main__":
    os.environ.update(AI_RADAR_SKIP_DOTENV="true", RESEARCH_ARCHIVE_ENABLED="false",
                      EMAIL_PUSH_ENABLED="false", PARADIGM_AUTO_RESUME_ENABLED="false")

import httpx
from agents.llm_utils import build_client, resolve_model
from agents.sample_budget import SampleBudgetClient
from database.paradigm_store import ParadigmStore
from database.research_campaign import CampaignStore
from paradigms.analyzer import ParadigmSynthesizer, _bounded_synthesis_evidence
from paradigms.evidence_association import countable_evidence
from paradigms.models import assess_candidate_freshness, candidate_from_dict, primary_material_url
from paradigms.paper_author_gate import PaperAuthorGate
from paradigms.report_paper_history import prior_paper_indices
from run_audit import run_audit


class ReadOnlyCache(CampaignStore):
    def cache_save(self, *_args, **_kwargs):
        pass  # Identity re-use must never change the borrowed snapshot.


def parse_selection(text):
    value = json.loads(text)
    if (not isinstance(value, dict) or set(value) != {"run_id", "key"}
            or type(value["run_id"]) is not int or not 0 < value["run_id"] < 10**16
            or not isinstance(value["key"], str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,199}", value["key"])):
        raise ValueError("历史复核只接受一个运行编号和一条路线标识")
    return value["run_id"], value["key"]


def open_snapshot(directory, run_id):
    meta = json.loads((directory / "state" / "state-meta.json").read_text())
    audit = json.loads((directory / "audit" / "run_audit_latest.json").read_text())
    sha = meta["commit_sha"]
    if (str(meta["run_id"]) != str(run_id) or not re.fullmatch(r"[0-9a-f]{40}", sha)
            or audit["runtime"]["commit_sha"] != sha):
        raise ValueError("状态制品与审计身份不匹配")
    stats = audit["pipeline_stats"]
    reference = datetime.fromisoformat(stats["reference_time"])
    window = stats["ordinary_discovery_lookback_days"]
    if reference.tzinfo is None or type(window) is not int or not 1 <= window <= 7:
        raise ValueError("历史时钟或窗口缺失")
    database = directory / "state" / "paradigm_radar.db"
    return sqlite3.connect(database.absolute().as_uri() + "?mode=ro&immutable=1", uri=True), reference, window


def _reject_http(_request):
    raise RuntimeError("历史复核禁止查询身份或外部信源")


async def prepare(store, conn, key):
    rows = store.load_candidate_snapshots({key})
    if len(rows) != 1 or rows[0].key != key or not store.candidate_inputs_current(rows[0]):
        raise ValueError("路线不存在或冻结来源版本已改变")
    route = rows[0]
    store._restore_report_paper_support(conn, route)
    gate = PaperAuthorGate(ReadOnlyCache(store), request_limit=0, transport=httpx.MockTransport(_reject_http))
    await gate.check(route.evidence, time.monotonic() + 5, request_limit=0)
    admitted = copy.deepcopy(route)
    gate.project(admitted)
    papers = [admitted.evidence[index] for index in prior_paper_indices(admitted)]
    reports = [item for item in admitted.evidence if item.raw.get("origin_kind") == "technical_report"]
    if len(papers) != 1 or len(reports) != 1 or papers[0].fingerprint == reports[0].fingerprint:
        raise ValueError("仅接受一份已核验的历史论文和一份正式报告；不猜测证据关系")
    route.evidence = [reports[0], papers[0]]
    route.excluded_evidence = []
    records = _bounded_synthesis_evidence(route.evidence, candidate=route)["records"]
    if (not all(primary_material_url(item) for item in route.evidence)
            or len(records) != 2 or any(item.get("detail_deferred_due_to_context")
                                 or not item.get("document_excerpt") for item in records)):
        raise ValueError("两份原文均须在已有快照中可读；不重新取材")
    return route, gate


async def review_route(store, route, gate, client, model, reference, window):
    paper = route.evidence[1]
    papers_before = bool(route.prior_paper_support)
    before = assess_candidate_freshness(route, reference_time=reference, window_days=window)
    synthesizer = ParadigmSynthesizer(
        concurrency=1, client=client, model=model, paper_author_gate=gate, allow_partial_sources=True,
    )
    synthesizer.defer_retries = True  # No repair visit in a one-request experiment.
    await synthesizer.run([route])
    verdict = route.rubric_assessment.get("decision")
    if verdict not in {"report", "observe", "reject"}:
        return {"status": "judgment_incomplete", "prior_receipt_present": papers_before}
    retained = [item for item in route.evidence if countable_evidence(route, item)]
    assessment = assess_candidate_freshness(route, reference_time=reference, window_days=window)
    route.freshness_assessment = assessment
    shortlisted = verdict == "report" and assessment["decision"] == "include"
    return {
        "status": "judgment_closed", "technical_verdict": verdict,
        "original_paper_supported": any(item.fingerprint == paper.fingerprint for item in retained),
        "prior_receipt_present": papers_before,
        "accepted_primary_urls": [primary_material_url(item) for item in retained],
        "historical_window_before": before["classification"],
        "historical_window_after": assessment["classification"],
        "historical_window_primary_urls": assessment["recent_primary_urls"],
        "would_enter_report_before_dedup": shortlisted,
        "would_enter_report_after_dedup": shortlisted and bool(store.prepare_report([route])),
        "mechanism": route.mechanism[:1400],
    }


async def execute(directory, result):
    run_id, key = parse_selection(os.environ["SAMPLE_HISTORICAL_ROUTE"])
    result.update(source_run_id=run_id, route_key=key)
    conn, reference, window = open_snapshot(directory, run_id)
    store = ParadigmStore.__new__(ParadigmStore)
    store._connect = lambda: nullcontext(conn)
    client = guard = None
    try:
        route, gate = await prepare(store, conn, key)
        profile = resolve_model("main")
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=90) as transport:
            client, model = build_client("main", timeout_seconds=90, http_client=transport)
            prices = json.loads(os.environ["SAMPLE_PRICE_CONTRACTS"])
            if not isinstance(prices, dict) or set(prices) != {"main"}:
                raise ValueError("历史复核只允许 MAIN 费用契约")
            guard = SampleBudgetClient(client, path=directory / "cost.json",
                budget_cny=os.environ["SAMPLE_BUDGET_CNY"], verified_on=date.fromisoformat(os.environ["SAMPLE_PRICING_DATE"]),
                price_contract=prices["main"], model=model, base_url=profile.base_url, initial_role="main", max_requests=1)
            result.update(await review_route(store, route, gate, guard, model, reference, window))
        result["reference_time"] = reference.isoformat()
    finally:
        if guard:
            result["cost"] = guard.summary()
        if client:
            await client.close()
        conn.close()


if __name__ == "__main__":
    logging.getLogger("paradigms.analyzer").setLevel(logging.ERROR)  # No response fragments in Runner logs.
    output = Path("logs/historical_route")
    output.mkdir(parents=True, exist_ok=True)
    result = {"status": "failed", "snapshot_read_only": True, "would_send": False, "provider_request_limit": 1}
    try:
        if os.environ.get("HISTORY_LIVE_AUTHORIZED") != "true":
            raise ValueError("本次验收未授权")
        asyncio.run(execute(Path(os.environ["HISTORY_SNAPSHOT_DIR"]), result))
    except Exception as exc:
        result["status"] = "failed"
        result["error_type"] = type(exc).__name__
    finally:
        result["confirmed_main_calls"] = sum(item.get("status") == "confirmed"
            for item in result.get("cost", {}).get("requests", []))
        result["llm_statuses"] = [item["status"] for item in run_audit.llm_calls]
        (output / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({key: result.get(key) for key in ("status", "error_type", "confirmed_main_calls")}, ensure_ascii=False))
    sys.exit(0 if result["status"] == "judgment_closed" else 1)
