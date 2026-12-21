"""OpenAlex Works API：论文发现与引用信号。"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from runtime_clock import research_now

import httpx

import config
from paradigms.landscape import (
    classify_frontier_domains,
    openalex_search_plan,
)
from paradigms.models import EvidenceType, TechnicalEvidence
from sources.request_policy import retry_after_seconds, MAX_RETRY_AFTER_SECONDS

logger = logging.getLogger(__name__)

OPENALEX_WORKS_API = "https://api.openalex.org/works"
DEFAULT_SEARCHES = openalex_search_plan()


class OpenAlexSource:
    source_name = "openalex"

    def __init__(
        self,
        lookback_days: int = 7,
        per_query: int = 100,
        searches: list[str] | None = None,
        concurrency: int = 2,
        max_pages: int | None = None,
    ):
        self.lookback_days = max(lookback_days, 1)
        self.per_query = min(max(per_query, 1), 100)
        self.searches = searches or DEFAULT_SEARCHES
        self.concurrency = max(concurrency, 1)
        self.max_pages = max_pages
        self.request_count = 0
        self.rate_limited_requests = 0
        self.transient_retries = 0
        self.failed_queries = 0
        self.completed_queries = 0
        self.result_count = 0

    async def safe_fetch(self) -> list[TechnicalEvidence]:
        if not config.OPENALEX_API_KEY:
            self.fetch_status = "not_configured"
            self.fetch_error = ""
            logger.info("[openalex] 未配置 OPENALEX_API_KEY，跳过增强论文发现")
            return []
        try:
            results = await self.fetch()
            self.fetch_status = "partial" if self.failed_queries else "completed"
            self.fetch_error = "PartialQueryFailure" if self.failed_queries else ""
            return results
        except Exception as exc:
            self.fetch_status = "query_failed"
            self.fetch_error = type(exc).__name__
            logger.exception("[openalex] 获取失败")
            return []

    async def fetch(self) -> list[TechnicalEvidence]:
        self.request_count = 0
        self.rate_limited_requests = 0
        self.transient_retries = 0
        self.failed_queries = 0
        self.completed_queries = 0
        self.result_count = 0
        cutoff = research_now() - timedelta(days=self.lookback_days)
        date_filter = f"from_publication_date:{cutoff.date().isoformat()}"
        headers = {"User-Agent": "AI-Paradigm-Radar/3.2", "Authorization": f"Bearer {config.OPENALEX_API_KEY}"}
        semaphore = asyncio.Semaphore(self.concurrency)

        async def search_one(client: httpx.AsyncClient, query: str) -> list[dict]:
            async with semaphore:
                cursor = "*"
                works: list[dict] = []
                consecutive_irrelevant_pages = 0
                pages = 0
                while cursor:
                    response = await self._get_with_backoff(
                        client,
                        {
                            "search": query,
                            "filter": date_filter,
                            # 时间窗已经由 filter 限定，先按检索相关性排序。
                            "sort": "relevance_score:desc,publication_date:desc",
                            # per_query 是传输页大小，不是每周候选上限。
                            "per-page": self.per_query,
                            "cursor": cursor,
                        },
                    )
                    payload = response.json()
                    pages += 1
                    if (not isinstance(payload, dict) or not isinstance(payload.get("results"), list)
                            or not isinstance(payload.get("meta"), dict)
                            or any(not isinstance(work, dict) or not isinstance(work.get("display_name"), str) for work in payload["results"])):
                        raise ValueError("Invalid OpenAlex results page")
                    page = payload["results"]
                    relevant_page = [
                        work
                        for work in page
                        if _work_strongly_matches_query(work, query)
                    ]
                    works.extend(relevant_page)
                    consecutive_irrelevant_pages = (
                        0
                        if relevant_page
                        else consecutive_irrelevant_pages + 1
                    )
                    next_cursor = str(
                        (payload.get("meta") or {}).get("next_cursor") or ""
                    )
                    if page and next_cursor == cursor:
                        raise ValueError("OpenAlex cursor made no progress")
                    # OpenAlex search 可能把摘要弱命中分页到很深。这里不是固定
                    # Top-K：只有在按相关性排序后连续两页都没有标题/主题强命中
                    # 时才认为该已知路线的有效证据耗尽。
                    if (
                        not page
                        or not next_cursor
                        or next_cursor == cursor
                        or consecutive_irrelevant_pages >= 2
                        or self.max_pages is not None and pages >= self.max_pages
                    ):
                        break
                    cursor = next_cursor
                return works

        async with httpx.AsyncClient(timeout=30, headers=headers) as client:
            tasks = [
                search_one(client, query)
                for query in self.searches
            ]
            responses = await asyncio.gather(*tasks, return_exceptions=True)

        evidence: list[TechnicalEvidence] = []
        failed = 0
        for query, response in zip(self.searches, responses):
            if isinstance(response, Exception):
                failed += 1
                logger.warning("OpenAlex 单个查询失败 [%s]: %s", query, type(response).__name__)
                continue
            self.completed_queries += 1
            evidence.extend(self._parse(response))
        self.failed_queries = failed
        if failed == len(self.searches):
            raise RuntimeError("OpenAlex 所有查询均失败")
        deduped = _dedupe(evidence)
        self.result_count = len(deduped)
        return deduped

    async def _get_with_backoff(
        self,
        client: httpx.AsyncClient,
        params: dict,
    ) -> httpx.Response:
        last_response: httpx.Response | None = None
        for attempt in range(4):
            self.request_count += 1
            try:
                response = await client.get(OPENALEX_WORKS_API, params=params)
            except httpx.TransportError:
                if attempt >= 3:
                    raise
                self.transient_retries += 1
                await asyncio.sleep(min(float(2**attempt), 10.0))
                continue
            last_response = response
            retryable = response.status_code == 429 or response.status_code in {
                408,
                425,
                500,
                502,
                503,
                504,
            }
            if not retryable:
                response.raise_for_status()
                return response
            if response.status_code == 429:
                self.rate_limited_requests += 1
            else:
                self.transient_retries += 1
            if attempt < 3:
                retry_after = response.headers.get("Retry-After", "")
                delay = retry_after_seconds(retry_after)
                if delay is not None and delay > MAX_RETRY_AFTER_SECONDS:
                    break  # Never turn a long supplier cooldown into an early retry.
                await asyncio.sleep(max(0.5, delay if delay is not None else float(2**attempt)))
        assert last_response is not None
        last_response.raise_for_status()
        return last_response

    def coverage(self) -> dict[str, object]:
        return {
            "status": (
                "not_executed"
                if not self.completed_queries and not self.failed_queries
                else "query_failed"
                if self.failed_queries and not self.completed_queries
                else "partial"
                if self.failed_queries
                else "completed_after_retry"
                if self.rate_limited_requests or self.transient_retries
                else "completed"
            ),
            "queries": len(self.searches),
            "completed_queries": self.completed_queries,
            "failed_queries": self.failed_queries,
            "requests": self.request_count,
            "rate_limited_requests": self.rate_limited_requests,
            "transient_retries": self.transient_retries,
            "results": self.result_count,
            "max_pages_per_query": self.max_pages,
            "exhaustive": self.max_pages is None,
        }

    def _parse(self, works: list[dict]) -> list[TechnicalEvidence]:
        results = []
        for work in works:
            title = work.get("display_name", "")
            if not title:
                continue
            authorships = work.get("authorships") or []
            authors = [
                item.get("author", {}).get("display_name", "")
                for item in authorships
                if item.get("author", {}).get("display_name")
            ]
            author_ids = [
                item.get("author", {}).get("id", "")
                for item in authorships
                if item.get("author", {}).get("id")
            ]
            author_openalex_map = {
                str(item.get("author", {}).get("display_name", "")): str(
                    item.get("author", {}).get("id", "")
                )
                for item in authorships
                if item.get("author", {}).get("display_name")
                and item.get("author", {}).get("id")
            }
            author_affiliations = {
                str(item.get("author", {}).get("display_name", "")): [
                    str(institution.get("display_name", ""))
                    for institution in (item.get("institutions") or [])
                    if institution.get("display_name")
                ]
                for item in authorships
                if item.get("author", {}).get("display_name")
            }
            # A name-keyed map cannot distinguish two authors with the same
            # name. Do not combine the ID of one with the other's institution.
            from collections import Counter
            from paradigms.researcher_identity import normalized_person_name
            counts = Counter(map(normalized_person_name, authors))
            for name in authors:
                if counts[normalized_person_name(name)] != 1:
                    author_openalex_map.pop(name, None)
                    author_affiliations.pop(name, None)
            corresponding = [name for entry in authorships if entry.get("is_corresponding") is True
                             and (name := entry.get("author", {}).get("display_name")) in author_openalex_map]
            topic = work.get("primary_topic") or {}
            abstract = _restore_abstract(work.get("abstract_inverted_index"))
            frontier_domains = _work_frontier_domains(work)
            if not frontier_domains:
                continue
            identifiers = {
                "openalex": work.get("id", ""),
                "doi": (work.get("doi") or "").removeprefix("https://doi.org/"),
            }
            identifiers = {k: v for k, v in identifiers.items() if v}
            doi_url = (
                f"https://doi.org/{identifiers['doi']}"
                if identifiers.get("doi")
                else ""
            )
            results.append(
                TechnicalEvidence(
                    source=self.source_name,
                    evidence_type=EvidenceType.PRIMARY_PAPER,
                    title=title,
                    url=doi_url
                    or (work.get("primary_location") or {}).get("landing_page_url")
                    or work.get("id", ""),
                    summary=abstract,
                    # OpenAlex may include publication_date with JSON null;
                    # dict.get(..., "") does not replace an explicit null.
                    published_at=str(work.get("publication_date") or ""),
                    authors=authors,
                    organization=_first_institution(authorships),
                    metrics={
                        "citations": work.get("cited_by_count", 0) or 0,
                        "is_oa": bool((work.get("open_access") or {}).get("is_oa")),
                    },
                    identifiers=identifiers,
                    keywords=[topic.get("display_name", "")] if topic.get("display_name") else [],
                    raw={
                        "author_openalex_ids": author_ids,
                        "author_openalex_map": author_openalex_map,
                        "author_affiliations": author_affiliations,
                        **({"author_roles": {name: "通讯作者" for name in corresponding}}
                           if corresponding else {}),
                        "frontier_domains": frontier_domains,
                    },
                )
            )
        return results


def _restore_abstract(index: dict | None) -> str:
    if not index:
        return ""
    positions = [(position, word) for word, values in index.items() for position in values]
    return " ".join(word for _, word in sorted(positions))


def _work_frontier_domains(work: dict) -> list[str]:
    topic = work.get("primary_topic") or {}
    return classify_frontier_domains(
        str(work.get("display_name", "")),
        _restore_abstract(work.get("abstract_inverted_index")),
        str(topic.get("display_name", "")),
        " ".join(
            str(value.get("display_name", ""))
            for value in (work.get("topics") or [])
            if isinstance(value, dict)
        ),
    )


def _work_strongly_matches_query(work: dict, query: str) -> bool:
    """把 OpenAlex 限定为已知路线的高精度补充车道。

    OpenAlex 全文 search 的相关性尾部会保留大量仅在摘要中弱命中的工作。
    将它们全部送进 LLM 不等于提高召回，只会淹没真正的新工作。这里用标题
    与 OpenAlex 主题的明确短语命中判断相关性是否耗尽；未知术语由独立的
    重点研究者、官方研究页、正式报告和人工 seed 车道负责。
    """

    phrases = [
        re.sub(
            r"\s+",
            " ",
            re.sub(r"[-_/]+", " ", value),
        ).strip().casefold()
        for value in re.findall(r'"([^"]+)"', query)
        if value.strip()
    ]
    if not phrases:
        return bool(_work_frontier_domains(work))
    primary_topic = work.get("primary_topic") or {}
    haystack = " ".join(
        [
            str(work.get("display_name", "")),
            str(primary_topic.get("display_name", "")),
            *[
                str(value.get("display_name", ""))
                for value in (work.get("topics") or [])
                if isinstance(value, dict)
            ],
        ]
    ).casefold()
    normalized = re.sub(r"[-_/]+", " ", haystack)
    return any(phrase in normalized for phrase in phrases)


def _first_institution(authorships: list[dict]) -> str:
    for authorship in authorships:
        institutions = authorship.get("institutions") or []
        if institutions:
            return institutions[0].get("display_name", "")
    return ""


def _dedupe(items: list[TechnicalEvidence]) -> list[TechnicalEvidence]:
    return list({item.fingerprint: item for item in items}.values())
