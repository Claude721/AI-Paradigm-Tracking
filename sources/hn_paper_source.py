"""One window of HN link submissions, verified against the native item API.

Only canonical links to papers already in scope can produce observations.
The search index is a routing table. No story text, comments or scores from
a later lookup are needed to establish a dated share.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
import math
import re
import time

import httpx

from paradigms.evidence_association import countable_evidence
from paradigms.evidence_validation import _same_actor_as_origin
from paradigms.models import EvidenceType, TechnicalEvidence
from paradigms.paper_author_gate import _work_keys
from runtime_clock import research_days, research_now
from sources.document_limits import bounded_document_get

MAX_ITEMS = 16
STORY = "https://hacker-news.firebaseio.com/v0/item/{}.json"
_LINK = re.compile(r"https://arxiv\.org/(?P<kind>abs|html|pdf)/(?P<id>\d{4}\.\d{4,5})"
                   r"(?:v[1-9]\d*)?(?P<suffix>\.pdf)?/?")


def paper_link_id(url):
    match = _LINK.fullmatch(url) if isinstance(url, str) else None
    return match["id"] if match and (not match["suffix"] or match["kind"] == "pdf") else ""


def index_url():
    end = research_now()
    start = end - timedelta(days=research_days())
    return ("https://hn.algolia.com/api/v1/search_by_date?tags=story&query=arxiv.org"
            "&restrictSearchableAttributes=url&numericFilters=created_at_i%3E%3D"
            f"{math.ceil(start.timestamp())}%2Ccreated_at_i%3C%3D{int(end.timestamp())}&hitsPerPage=1000")


def _papers(candidate):
    for origin in candidate.evidence:
        if origin.evidence_type == EvidenceType.PRIMARY_PAPER and countable_evidence(candidate, origin):
            if key := _work_keys(origin).get("arxiv"):
                yield key


def _leads(payload, stats):
    if not isinstance(payload, dict) or not isinstance(payload.get("hits"), list):
        raise ValueError("invalid story index")
    hits = payload["hits"]
    stats["index_rows"] = len(hits)
    if (payload.get("exhaustiveNbHits") is not True or payload.get("nbHits") != len(hits)
            or payload.get("page") != 0 or payload.get("nbPages") not in (0, 1)):
        stats["index_incomplete"] = 1
    result, conflicts = {}, set()
    end = research_now().timestamp()
    start = (research_now() - timedelta(days=research_days())).timestamp()
    for hit in hits:
        if not isinstance(hit, dict) or not isinstance(hit.get("url"), str):
            stats["invalid"] += 1
            continue
        work = paper_link_id(hit["url"])
        if not work:
            continue
        key, stamp, actor = hit.get("objectID"), hit.get("created_at_i"), hit.get("author")
        if (not isinstance(key, str) or not re.fullmatch(r"[1-9]\d{0,15}", key)
                or type(stamp) is not int or not start <= stamp <= end
                or not isinstance(actor, str) or not actor.strip()
                or not isinstance(hit.get("_tags"), list) or "story" not in hit["_tags"]):
            stats["invalid"] += 1
            continue
        lead = work, hit["url"], stamp, actor
        if key in result and result[key] != lead:
            conflicts.add(key)
        result[key] = lead
    for key in conflicts:
        del result[key]
        stats["conflicts"] += 1
    return result


def _verified(key, lead, data):
    work, url, stamp, actor = lead
    if (not isinstance(data, dict) or data.get("type") != "story" or data.get("dead") or data.get("deleted")
            or type(data.get("id")) is not int or data["id"] != int(key)
            or type(data.get("time")) is not int or data["time"] != stamp
            or data.get("url") != url or data.get("by") != actor):
        return False
    # A conflicting paper in a headline must not be resolved by truncating it.
    ids = set(re.findall(r"(?<!\d)(\d{4}\.\d{4,5})(?!\d)", str(data.get("title") or "")))
    return not ids - {work}


class PaperStories:
    """A short-lived, bounded supplement to the existing per-title search."""

    def __init__(self, *, transport=None):
        self.transport = transport
        self._lock = asyncio.Lock()
        self._scope = None

    async def index_works(self, deadline):
        """Only a scheduling hint before byline verification. Do not read any items."""
        await self._collect(set(), deadline)
        return {lead[0] for lead in (self._leads or {}).values()}

    async def collect(self, candidates, deadline):
        works = {work for candidate in candidates for work in _papers(candidate)}
        if not works:
            return dict(self._stats) if self._scope == (research_now(), research_days()) else {}
        return await self._collect(works, deadline)

    async def recall_history(self, candidates, deadline, *, gate=None):
        """Use remaining lookups on unseen posts for active historical papers."""
        papers = [(candidate, item) for candidate in candidates for item in candidate.evidence
                  if item.evidence_type == EvidenceType.PRIMARY_PAPER and countable_evidence(candidate, item)]
        if not papers:
            return set(), {}
        indexed = await self.index_works(deadline)
        matches = [(candidate, item, work) for candidate, item in papers
                   if (work := _work_keys(item).get("arxiv")) in indexed]
        if gate and matches:
            # Read existing byline/graph credentials only. An index hit
            # cannot consume the request reserve for deep work.
            await gate.check([item for _, item, _ in matches], deadline, request_limit=0)
            matches = [(candidate, item, work) for candidate, item, work in matches if gate.admits(item)]
        by_work = {}
        for route, _, work in matches:
            by_work.setdefault(work, []).append(route)
        targets = {}
        for key, lead in (self._leads or {}).items():
            if lead[0] not in by_work:
                continue
            post = _post(key, lead)
            routes = {route.key for route in by_work[lead[0]] if _missing(route, post)}
            if routes:
                targets[key] = routes
        if targets:
            await self._collect(set(by_work), deadline, keys=targets)
        return ({route for key in targets if key in self._confirmed for route in targets[key]},
                dict(self._stats))

    async def _collect(self, works, deadline, *, keys=None):
        scope = research_now(), research_days()
        async with self._lock:
            if self._scope != scope:
                self._scope = scope
                self._stats = Counter()
                self._leads = None
                self._attempted = set()
                self._confirmed = {}
            stats = self._stats
            # Deep research reuses the batch lookup. Avoid opening a new
            # HTTP client for every previously checked work or empty match.
            if self._leads is not None and not any(
                    lead[0] in works and key not in self._attempted for key, lead in self._leads.items()):
                return dict(stats)
            if deadline <= time.monotonic():
                stats["deadline"] += 1
                return dict(stats)
            try:
                async with asyncio.timeout(min(10, max(0, deadline - time.monotonic()))):
                    options = {"transport": self.transport} if self.transport is not None else {}
                    async with httpx.AsyncClient(timeout=5, follow_redirects=False, **options) as client:
                        if self._leads is None:
                            self._leads = {}  # One attempt across selection, pending work and refresh.
                            stats["index_requests"] += 1
                            self._leads = _leads(await self._json(client, index_url()), stats)
                        targets = [key for key, lead in self._leads.items() if lead[0] in works
                                   and key not in self._attempted and (keys is None or key in keys)]
                        targets.sort(key=lambda key: (-self._leads[key][2], key))
                        budget = MAX_ITEMS - len(self._attempted)
                        if len(targets) > budget:
                            stats["limit_reached"] = 1
                        for offset in range(0, min(budget, len(targets)), 4):
                            async with asyncio.TaskGroup() as group:
                                for key in targets[offset:min(offset + 4, budget)]:
                                    group.create_task(self._check(client, key))
            except TimeoutError:
                stats["deadline"] += 1
            except (httpx.HTTPError, ValueError, RecursionError):
                stats["index_failed"] += 1
            return dict(stats)

    @staticmethod
    async def _json(client, url):
        response = await bounded_document_get(client, url)
        response.raise_for_status()
        return response.json()

    async def _check(self, client, key):
        self._attempted.add(key)
        self._stats["item_requests"] += 1
        try:
            data = await self._json(client, STORY.format(key))
        except asyncio.CancelledError:
            self._stats["item_interrupted"] += 1
            raise
        except (httpx.HTTPError, ValueError, RecursionError):
            self._stats["item_failed"] += 1
            return
        if not _verified(key, self._leads[key], data):
            self._stats["not_confirmed"] += 1
            return
        self._confirmed[key] = self._leads[key]
        self._stats["verified"] += 1

    def attach(self, candidate):
        if self._scope != (research_now(), research_days()) or not self._confirmed:
            return
        works = set(_papers(candidate))
        for key, lead in sorted(self._confirmed.items()):
            if lead[0] not in works:
                continue
            post = _post(key, lead)
            if not _missing(candidate, post):
                continue
            # An index copy cannot crowd out the native resource or turn
            # one URL into two posts. Never replace an audited source.
            for index, item in enumerate(candidate.evidence):
                if item.fingerprint == post.fingerprint:
                    candidate.evidence[index] = post
                    break
            else:
                candidate.evidence.append(post)
            candidate.community_coverage["hn_paper_links"] = (
                "补查公开投稿并逐条核对原文链接与时间，覆盖有限。仅证明链接分享，不证明独立采用或技术验证")


def _post(key, lead):
    _, url, stamp, actor = lead
    return TechnicalEvidence(source="hackernews", evidence_type=EvidenceType.COMMUNITY_DISCUSSION,
        title="Hacker News 论文链接分享", url=f"https://news.ycombinator.com/item?id={key}",
        summary="", published_at=datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
        authors=[actor], identifiers={"hackernews": key},
        raw={"relationship": "native_paper_share", "social_platform": "hackernews",
             "ephemeral_content": True, "referenced_url": url})


def _missing(candidate, post):
    key = post.fingerprint
    return (not any(item.fingerprint == key and not item.raw.get("indexed_discovery_only")
                    for item in candidate.evidence)
            and not any(item.fingerprint == key for item in candidate.excluded_evidence)
            and not _same_actor_as_origin(candidate, post))
