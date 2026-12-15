"""Offline counterfactual: frozen batches + as-of identity cache, no provider calls."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def outcomes(db, campaign, delivery_key, past, term):
    """Historical evidence, NOT predictions of alternate model outputs."""
    from paradigms.models import ORIGIN_EVIDENCE_TYPES
    if not term:
        return {}
    def match(raw):
        return any(i.get("evidence_type") in {t.value for t in ORIGIN_EVIDENCE_TYPES}
                   and term.casefold() in (i.get("title", "")+" "+i.get("url", "")).casefold()
                   for i in raw.get("evidence", []))
    routes = {}
    for key, kind, status, payload in db.execute(
            "SELECT object_key,kind,status,payload_json FROM campaign_work WHERE campaign_id=? "
            "AND kind IN ('deep','refresh')", (campaign,)):
        obj = json.loads(payload)
        if match(obj):
            routes[key] = {"stage":kind, "status":status,
                "editor_excluded":key in (past.get("publication_excluded") or {}),
                "delivered":False}
    for key, payload in db.execute(
            "SELECT paradigm_key,payload_json FROM report_deliveries WHERE delivery_key=?", (delivery_key,)):
        if match(json.loads(payload)):
            routes.setdefault(key, {})["delivered"] = True
    return routes


async def replay(db, args):
    import httpx
    from database.research_campaign import _batch_from_payload
    from paradigms.paper_author_gate import PaperAuthorGate
    from paradigms.research_agenda import Agenda
    from runtime_clock import research_window

    class HistoricalCache:
        def cache_get_many(self, stage, signatures):
            keys = set(signatures)
            return {key: json.loads(value) for key, value in db.execute(
                "SELECT input_signature,result_json FROM research_stage_cache WHERE stage=? AND created_at<?",
                (stage, stamp)) if key in keys}

        def cache_save(self, *_):
            pass

    for stamp, days, backfill, payload, original, campaign, delivery_key in db.execute(
            "SELECT reference_time,ordinary_days,high_signal_days,discovery_json,stats_json,campaign_id,delivery_key "
            "FROM research_campaigns WHERE status='delivered' ORDER BY reference_time DESC LIMIT ?", (args.batches,)):
        now = datetime.fromisoformat(stamp)
        batch = _batch_from_payload(json.loads(payload))
        past = json.loads(original)
        with research_window(now, lookback_days=days):
            calls = []
            def respond(request):
                calls.append(request.url.path)
                if args.headers and request.url.host == "arxiv.org":
                    import re
                    name = request.url.path.split("/")[-1]
                    if re.fullmatch(r"\d{4}\.\d{4,5}(?:v\d+)?", name):
                        path = args.headers / (name + ".html")
                        if path.is_file() and not path.is_symlink():
                            with path.open("rb") as stream:
                                return httpx.Response(200, content=stream.read(256 * 1024))
                raise LookupError("header_not_archived")  # No provider request took place.
            options = dict(reference_time=now, days=backfill, ordinary_days=days,
                           include_recent_arxiv_revisions=True)
            agenda = Agenda(batch.origins, options=options, supporting=batch.supporting)
            gate = PaperAuthorGate(HistoricalCache(), transport=httpx.MockTransport(respond))
            await gate.check(agenda.rank(agenda.order), time.monotonic()+45, identity_plan=agenda.identity_plan)
            agenda.record_identities(gate)
            order = agenda.rank(agenda.order, verified=True)
            import config
            queries = agenda.opportunities(order, config.PARADIGM_RESEARCH_ORIGIN_LIMIT)
            query_keys = {item.fingerprint for item in queries}
            positions = {item.fingerprint:n for n,item in enumerate(order,1)}
            print(json.dumps({"reference_time":stamp, "metadata_census":len(agenda.rows),
                "historical_scope":len(past.get("origin_scope", [])), "simulated_gets":len(calls),
                "verified_from_available_records":len(order),
                "allocation":agenda.budget,
                "mode":"offline_identity_only_no_history_rotation_or_model",
                "observed_routes":outcomes(db, campaign, delivery_key, past, args.find),
                "trace":[{"url":item.url, "historical_selected":item.fingerprint in past.get("origin_scope", []),
                          "original_focus":item.raw.get("research_focus", {}).get("decision"),
                          "legacy_order":index, "identity":("header_not_archived"
                              if agenda.rows[item.fingerprint]["identity"] == "LookupError"
                              else agenda.rows[item.fingerprint]["identity"]),
                          "scheduling":agenda.rows[item.fingerprint]["reasons"],
                          "identity_order":agenda.rows[item.fingerprint]["identity_rank"],
                          "planned_query":item.fingerprint in query_keys,
                          "opportunity_order":positions.get(item.fingerprint)}
                         for index,item in enumerate(agenda.order,1)
                         if args.find and args.find.casefold() in (item.title+" "+item.url).casefold()][:30]},
                ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    parser.add_argument("--headers", type=Path)
    parser.add_argument("--find")
    parser.add_argument("--batches", type=int, default=3)
    parser.add_argument("--isolated", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.isolated:
        from scripts.offline_checks import _safe_environment
        raise SystemExit(subprocess.call([sys.executable, str(Path(__file__).resolve()), "--isolated",
                                          *sys.argv[1:]], env=_safe_environment()))
    if not 1 <= args.batches <= 100 or os.environ.get("AI_RADAR_SKIP_DOTENV") != "true":
        parser.error("requires isolation and 1..100 batches")
    with sqlite3.connect(args.state.resolve().as_uri()+"?mode=ro&immutable=1", uri=True) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        asyncio.run(replay(db, args))
