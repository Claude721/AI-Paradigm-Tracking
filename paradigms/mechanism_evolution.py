"""Source-bound comparisons for editors. They never confer eligibility or freshness."""
from __future__ import annotations

import hashlib
import re

from runtime_clock import research_now
from .evidence_association import countable_evidence, distinct_origins, supported_origins
from .models import _evidence_datetime, primary_material_url

DIMENSIONS = ("operation", "signal", "scope", "tradeoff", "counterexample", "same_mechanism")


def _source(item, field):
    if field == "summary":
        return item.summary
    if field == "document_excerpt":
        return re.sub(r"\s+", " ", str(item.raw.get(field, ""))).strip()
    return ""


def _separate(candidate, first, second):
    # Include bridge records: a DOI and an arXiv entry may turn out to
    # describe the same work even when neither directly identifies the other.
    originals = distinct_origins([first, second, *candidate.input_evidence])
    return first.fingerprint != second.fingerprint and any(item is second for item in originals)


def comparison_receipt(candidate, value, records, support):
    """Bind two literal spans to expanded records. Do not persist more article text."""
    if not isinstance(value, dict) or value.get("dimension") not in DIMENSIONS:
        return {}
    rows = value.get("passages")
    if not isinstance(rows, list) or len(rows) != 2:
        return {}
    visible = {r["index"]: r for r in records if not r.get("detail_deferred_due_to_context")}
    sources, spans = [], {}
    for row in rows:
        if not isinstance(row, dict):
            return {}
        index, quote = row.get("index"), row.get("quote")
        if (type(index) is not int or index not in support or index not in visible
                or not isinstance(quote, str) or not 12 <= len(quote.strip()) <= 240
                or re.search(r"https?://|\[…\]|\[distributed excerpt", quote, re.I)):
            return {}
        item = candidate.evidence[index]
        if not countable_evidence(candidate, item) or not primary_material_url(item):
            return {}
        record = visible[index]
        for field in ("summary", "document_excerpt"):
            if quote in record.get(field, "") and (start := _source(item, field).find(quote)) >= 0:
                spans[item.fingerprint] = {"field": field, "start": start, "length": len(quote),
                                           "digest": hashlib.sha256(quote.encode()).hexdigest()}
                break
        else:
            return {}
        sources.append(item)
    if not _separate(candidate, *sources) or rows[0]["quote"].strip() == rows[1]["quote"].strip():
        return {}
    return {"dimension": value["dimension"], "spans": spans}


def publication_day(source):
    stamp = _evidence_datetime(source.published_at)
    if (stamp and stamp <= research_now()
            and not str(source.raw.get("publication_date_status", "")).startswith("unresolved")
            and str(source.raw.get("date_basis", "")).casefold() not in
            {"report_date_unknown", "datemodified", "date_modified", "updated_at"}):
        return stamp.date().isoformat()
    return ""


def comparison_for_editor(candidate, visible_urls):
    """Replay a positive, version-bound judgment only for the cited sources."""
    receipt = candidate.mechanism_origin_support
    comparison = receipt.get("comparison")
    if not isinstance(comparison, dict) or comparison.get("dimension") not in DIMENSIONS:
        return {}
    spans = comparison.get("spans")
    if not isinstance(spans, dict) or len(spans) != 2:
        return {}
    sources = [item for item in supported_origins(candidate) if item.fingerprint in spans]
    if len(sources) != 2 or not _separate(candidate, *sources):
        return {}
    rows = []
    for item in sources:
        span = spans[item.fingerprint]
        url = primary_material_url(item)
        if not url or url not in visible_urls or not isinstance(span, dict):
            return {}
        start, length = span.get("start"), span.get("length")
        if type(start) is not int or start < 0 or type(length) is not int or not 12 <= length <= 240:
            return {}
        quote = _source(item, span.get("field"))[start:start+length]
        if not quote or hashlib.sha256(quote.encode()).hexdigest() != span.get("digest"):
            return {}
        rows.append({"url": url, "published_day": publication_day(item), "quote": quote})
    ordered = all(r["published_day"] for r in rows) and rows[0]["published_day"] != rows[1]["published_day"]
    rows.sort(key=lambda row: (row["published_day"] if ordered else "", row["url"]))
    return {"dimension_to_check": comparison["dimension"], "publication_order_known": ordered,
            "passages": rows}
