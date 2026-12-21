"""高优先级官方研究入口：补足无 RSS、尚未进入 arXiv 的重要发布。"""

from __future__ import annotations

import asyncio
import html as html_lib
import io
import json
import hashlib
import logging
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from runtime_clock import research_now
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse, parse_qsl

import httpx

import config
from paradigms.models import EvidenceType, TechnicalEvidence, plausible_researcher_name
from paradigms.publication import (
    classify_publication,
    looks_like_linked_research_document,
    nonresearch_page_reason,
)
from paradigms.reputation import source_identity, source_link_allowed
from research_watchlist import source_record
from sources.bibliography_resolver import BibliographyResolver, author_aligned, normalized_title
from sources.official_detail_queue import OfficialDetailQueue, DETAIL_QUEUE_VERSION
from sources.document_limits import bounded_document_get

logger = logging.getLogger(__name__)

_REPORT_LABEL = re.compile(r"technical\s+report|system\s+report|技术报告", re.I)
_REPORT_RELEASE = re.compile(
    r"\b(?:we\s+(?:(?:are|also|today|officially|now)\s+)*(?:release|publish|releasing|publishing)"
    r"|today\s+we\s+(?:released|published))\b|(?:我们|今日|今天|正式).{0,12}(?:发布|公布)", re.I)
_PAST_REPORT = re.compile(r"\b(?:previous(?:ly)?|earlier|last year|prior|originally)\b|此前|先前|往期|旧版", re.I)


def _announces_report_file(label, body):
    """A link alone or a citation to an old report is not a release claim."""
    matches = list(re.finditer(re.escape(label), body, re.I))
    if len(matches) != 1:
        return False
    match = matches[0]
    prefix = re.split(r"[.!?](?=\s)|[。！？；;]", body[max(0, match.start() - 160):match.start()])[-1]
    phrase = prefix + label
    return bool(_REPORT_LABEL.search(phrase) and _REPORT_RELEASE.search(phrase)
                and not _PAST_REPORT.search(phrase))


@dataclass
class _ResearchLink:
    title: str
    url: str
    published_at: str = ""
    body_hint: str = ""
    original_url: str = ""
    fetch_url: str = ""


class PriorityResearchPageSource:
    """抓取重点研究入口；召回优先级与发布者背书是两件独立的事。"""

    source_name = "priority-research-page"

    def __init__(
        self,
        lookback_days: int = 7,
        per_page: int | None = None,
        pages: list[str] | None = None,
        concurrency: int | None = None,
        client_factory=None,
        stage_cache=None,
        catalog_sleeper=None,
        catalog_page_limit=None,
        bibliography_resolver=None,
    ):
        self.lookback_days = max(lookback_days, 1)
        configured = config.PRIORITY_RESEARCH_LINK_SAFETY_LIMIT
        self.per_page = max(
            per_page if per_page is not None else configured, 0
        )
        self.limit_origin = (
            "caller_sample"
            if per_page is not None
            else "configured_safety_limit"
            if configured > 0
            else "unlimited"
        )
        self.pages = config.PRIORITY_RESEARCH_PAGES if pages is None else pages
        self.concurrency = max(
            concurrency
            if concurrency is not None
            else config.PRIORITY_RESEARCH_CONCURRENCY,
            1,
        )
        self.page_coverage: dict[str, dict[str, object]] = {}
        self.client_factory = client_factory
        self.stage_cache = stage_cache
        self.catalog_sleeper = catalog_sleeper or asyncio.sleep
        self.catalog_page_limit = catalog_page_limit
        self.bibliography_resolver = bibliography_resolver or BibliographyResolver(
            stage_cache=stage_cache, enabled=config.PRIORITY_BIBLIOGRAPHY_RESOLUTION_ENABLED,
            max_requests=config.PRIORITY_BIBLIOGRAPHY_REQUEST_LIMIT,
        )

    async def safe_fetch(self) -> list[TechnicalEvidence]:
        if not self.pages:
            self.fetch_status = "not_configured"
            self.fetch_error = ""
            return []
        try:
            results = await self.fetch()
            coverage = self.coverage()
            root_failures = int(coverage.get("request_failed", 0) or 0) + int(
                coverage.get("parse_zero_links", 0) or 0
            )
            detail_failures = int(coverage.get("detail_failures", 0) or 0) + int(coverage.get("unresolved_citations", 0) or 0)
            pending_details = int(coverage.get("detail_pending", 0) or 0)
            checked = int(coverage.get("checked_pages", 0) or 0)
            total = int(coverage.get("total_pages", 0) or 0)
            if total and root_failures >= total:
                self.fetch_status = "query_failed"
                self.fetch_error = "AllIndexPagesFailed"
            elif checked < total or root_failures or detail_failures or pending_details:
                self.fetch_status = "partial"
                self.fetch_error = "PartialPageFailure"
            else:
                self.fetch_status = "completed"
                self.fetch_error = ""
            return results
        except Exception as exc:
            self.fetch_status = "query_failed"
            self.fetch_error = type(exc).__name__
            logger.exception("[priority-research-page] 获取失败")
            return []

    async def fetch(self) -> list[TechnicalEvidence]:
        self.page_coverage = {}
        detail_queues, cached_results = {}, []
        self.partial_results = cached_results
        headers = {"User-Agent": "AI-Paradigm-Radar/3.1"}
        cutoff = research_now() - timedelta(days=self.lookback_days)
        semaphore = asyncio.Semaphore(self.concurrency)

        async def bounded_get(client: httpx.AsyncClient, url: str):
            async with semaphore:
                return await bounded_document_get(client, url)

        async with (self.client_factory or httpx.AsyncClient)(
            timeout=30, follow_redirects=True, headers=headers
        ) as client:
            index_responses = await asyncio.gather(
                *(bounded_get(client, urljoin(url, (source_record(url) or {}).get("index_path", ""))) for url in self.pages),
                return_exceptions=True,
            )
            discovered: list[tuple[str, _ResearchLink]] = []
            bibliography_rows = {}

            async def read_detail(link):
                if link.fetch_url:
                    landing = await bounded_get(client, link.url)
                    landing.raise_for_status()
                    if str(landing.url) != link.url:
                        raise ValueError("Registered article landing redirected")
                return await bounded_get(client, link.fetch_url or _download_url(link.url))

            async def complete_detail(index_url, link):
                page = self.page_coverage[index_url]
                try:
                    reason = nonresearch_page_reason(link.url, title=link.title)
                    if reason and reason != "access_challenge":
                        detail_queues[index_url].complete(link, None, outside=False, exclusion_reason=reason)
                        page["detail_exclusions"] = detail_queues[index_url].exclusions
                        return
                    response = await read_detail(link)
                    outside_before = page["detail_outside_window"]
                    verifications = []
                    evidence = self._parse_detail(index_url, link, response, cutoff, bibliography_rows,
                                                  bibliography_verifications=verifications)
                    if evidence is not None:
                        detail_queues[index_url].complete(link, evidence, outside=False)
                        cached_results.append(evidence)
                        page["evidence"] += 1
                    elif page["detail_outside_window"] > outside_before:
                        detail_queues[index_url].complete(link, None, outside=True)
                    elif page.get("detail_exclusion_reason"):
                        reason = page.pop("detail_exclusion_reason")
                        detail_queues[index_url].complete(link, None, outside=False, exclusion_reason=reason)
                    page["detail_exclusions"] = detail_queues[index_url].exclusions
                    for row, published_at in verifications:
                        self.bibliography_resolver.verified(row, published_at, detail_contract=detail_queues[index_url].contract)
                except Exception as exc:
                    page["detail_failures"] += 1
                    logger.warning("官方详情执行失败 %s: %s", link.url, type(exc).__name__)
                finally:
                    page["detail_pending"] = detail_queues[index_url].pending_count

            # Seed normal detail queues before a potentially large finite
            # catalogue walk. Cancellation must not starve unrelated indexes
            # of their durable downstream tasks.
            indexed = sorted(zip(self.pages,index_responses), key=lambda item:
                (source_record(item[0]) or {}).get("public_catalog") == "meta_publications_v1")
            for index_url, response in indexed:
                metadata = source_record(index_url) or {}
                index_attempts = []
                if metadata.get("public_catalog") == "meta_publications_v1":
                    # Finish already queued ordinary details before walking a
                    # large catalogue. A later cancellation must not repeatedly
                    # starve all other official entries of their actual HTTP.
                    await asyncio.gather(*(complete_detail(page, link) for page, link in discovered))
                    discovered.clear()
                    # Keep the declared entry and its failure receipt. This is
                    # a registered same-owner catalogue, not a search mirror,
                    # known-paper seed or access-control workaround.
                    from sources.meta_catalog import CATALOG_URL
                    index_attempts.append({"url": index_url,
                        "status": response.status_code if not isinstance(response, Exception) else None,
                        "reason": "legacy_index_not_catalogue" if not isinstance(response, Exception) else type(response).__name__})
                    try:
                        response = await bounded_get(client, CATALOG_URL)
                    except Exception as exc:
                        response = exc
                if isinstance(response, Exception):
                    self.page_coverage[index_url] = {
                        "status": "request_failed",
                        "error": type(response).__name__,
                        "discovered_links": 0,
                        "evidence": 0,
                        "index_attempts": index_attempts,
                    }
                    logger.warning("官方研究入口读取失败 %s: %s", index_url, response)
                    continue
                try:
                    response.raise_for_status()
                except Exception as exc:
                    self.page_coverage[index_url] = {
                        "status": "request_failed",
                        "error": f"HTTP {response.status_code}",
                        "discovered_links": 0,
                        "evidence": 0,
                        "index_attempts": index_attempts,
                    }
                    logger.warning("官方研究入口返回失败 %s: %s", index_url, exc)
                    continue
                reason = nonresearch_page_reason(str(response.url), response.text)
                if (response.headers.get("cf-mitigated", "").casefold() == "challenge"
                        or response.headers.get("x-vercel-mitigated", "").casefold() == "challenge"):
                    reason = "access_challenge"
                if reason:
                    self.page_coverage[index_url] = {"status": "request_failed", "error": reason,
                                                     "discovered_links": 0, "evidence": 0}
                    continue
                index_exclusions = []
                try:
                    links = ([] if metadata.get("public_catalog") == "meta_publications_v1" else
                             _discover_index_links(response.text, str(response.url), source_url=index_url,
                                                   exclusions=index_exclusions))
                except Exception as exc:
                    self.page_coverage[index_url] = {"status": "parse_zero_links", "error": type(exc).__name__,
                                                     "discovered_links": 0, "evidence": 0}
                    continue
                unresolved_citations = 0
                bibliography_diagnostics = {}
                if metadata.get("bibliography_arxiv"):
                    citation_links, unresolved_citations = _discover_bibliographic_publications(response.text, cutoff=cutoff, diagnostics=bibliography_diagnostics)
                    links.extend(citation_links)
                    try:
                        rows = await self.bibliography_resolver.resolve(client, index_url,
                            bibliography_diagnostics["pending_records"], lookback_days=self.lookback_days,
                            explicit_records=bibliography_diagnostics.pop("explicit_records", []))
                    except Exception as exc:
                        rows = [{"key": hashlib.sha256(index_url.encode()).hexdigest(), "title": "",
                                 "status": "pending", "reason": type(exc).__name__}]
                    bibliography_rows[index_url] = rows
                    bibliography_diagnostics["resolution_tasks"] = rows
                    for row in rows:
                        if row["status"] in {"resolved_url", "primary_verified"}:
                            links.append(_ResearchLink(title=row["title"], url=row["url"]))
                    unresolved_citations = sum(row["status"] != "primary_verified" for row in rows)
                script_urls = _publication_script_urls(response.text, str(response.url), metadata)
                script_failures = 0
                catalog_diagnostics = {}
                if metadata.get("public_catalog") == "meta_publications_v1":
                    from sources.meta_catalog import fetch_catalog
                    try:
                        catalog_links, catalog_diagnostics = await fetch_catalog(
                            lambda url: bounded_get(client, url), index_url=index_url,
                            lookback_days=self.lookback_days, stage_cache=self.stage_cache,
                            sleeper=self.catalog_sleeper, first_response=response, max_pages=self.catalog_page_limit)
                        links.extend(_ResearchLink(**item) for item in catalog_links)
                        script_failures += catalog_diagnostics["pagination_pending"]
                    except Exception as exc:
                        script_failures += 1
                        catalog_diagnostics = {"status": "invalid_registered_catalog", "error": type(exc).__name__}
                if metadata.get("public_catalog") == "qwen_public_collections_v1":
                    from sources.qwen_catalog import fetch_catalog
                    try:
                        catalog_links, catalog_diagnostics = await fetch_catalog(
                            lambda url: bounded_get(client, url), cutoff=cutoff, reference_time=research_now())
                        links.extend(_ResearchLink(**item) for item in catalog_links)
                        script_failures += len(catalog_diagnostics["pending_records"])
                    except Exception as exc:
                        script_failures += 1
                        catalog_diagnostics = {"status": "invalid_registered_catalog", "error": type(exc).__name__}
                if metadata.get("embedded_nuxt_catalog") == "modelbest_news_v1":
                    try:
                        first_pages = {}
                        catalog_links, catalog_diagnostics = _discover_modelbest_catalog(response.text, cutoff=cutoff, page_payloads=first_pages)
                        links.extend(catalog_links)
                        extra_links = await self._complete_modelbest_catalog(client, index_url, first_pages, catalog_diagnostics, cutoff)
                        links.extend(extra_links)
                        script_failures += catalog_diagnostics["pagination_pending"] + len(catalog_diagnostics["pending_records"])
                    except (ValueError, TypeError, RecursionError):
                        script_failures += 1
                        catalog_diagnostics = {"status": "invalid_registered_catalog"}
                for script_url in script_urls:
                    try:
                        script = await bounded_get(client, script_url)
                        script.raise_for_status()
                        if urlparse(str(script.url)).netloc != urlparse(str(response.url)).netloc:
                            raise ValueError("Publication data script redirected off origin")
                        if len(script.content) > 2_000_000:
                            raise ValueError("Publication data script exceeds adapter size limit")
                        if metadata.get("publication_module_pattern"):
                            modules = _publication_module_urls(script.text, str(response.url), metadata)
                            if len(modules) != 1:
                                raise ValueError("Registered publication module identity is missing or ambiguous")
                            module = await bounded_get(client, modules[0])
                            module.raise_for_status()
                            if urlparse(str(module.url)).netloc != urlparse(str(response.url)).netloc or len(module.content) > 2_000_000:
                                raise ValueError("Publication module violates origin/size contract")
                            script_links = _discover_literal_publications(module.text, str(response.url), schema=metadata.get("publication_script_schema", "gear"))
                        else:
                            script_links = _discover_literal_publications(script.text, str(response.url))
                        if not script_links:
                            raise ValueError("Publication data script has no valid publication cards")
                        links.extend(script_links)
                    except Exception as exc:
                        script_failures += 1
                        logger.warning("官方索引数据未闭合 %s: %s", index_url, type(exc).__name__)
                if metadata.get("index_script_pattern") and not script_urls:
                    script_failures += 1
                links = list({link.url: link for link in links}.values())
                if metadata.get("page_mode") == "article":
                    article = _ArticleParser(str(response.url))
                    article.feed(response.text)
                    links = [_ResearchLink(title=article.title, url=index_url, published_at=article.published_at)] if article.title and len(article.text) >= 120 else []
                if metadata.get("page_mode") == "changelog":
                    latest = _discover_latest_changelog_entry(
                        response.text,
                        index_url,
                        cutoff,
                    )
                    # Changelog pages often use headings rather than detail links.
                    # Treat the newest dated section as one official release origin,
                    # not the whole multi-year page and not a parse failure.
                    links = [latest] if latest else []
                excluded_links = [*index_exclusions, *[{"url": link.url, "reason": reason} for link in links
                                  if (reason := nonresearch_page_reason(link.url, title=link.title))]]
                allowed_links = [link for link in links if source_link_allowed(index_url, link.url)
                                 and not nonresearch_page_reason(link.url, title=link.title)]
                recent_links = [
                    link
                    for link in allowed_links
                    if link.url not in catalog_diagnostics.get('outside_window_conflicting_publications', [])
                    and (not link.published_at
                    or not _parse_date(link.published_at)
                    or _parse_date(link.published_at) >= cutoff)
                ]
                try:
                    queue = OfficialDetailQueue(index_url, self.lookback_days, self.stage_cache)
                    queue.merge(recent_links)
                    self._bind_bibliography_queue(bibliography_rows.get(index_url, []), queue, cutoff)
                    if index_url in bibliography_rows:
                        unresolved_citations = sum(row["status"] != "primary_verified" for row in bibliography_rows[index_url])
                    cached, cached_outside, cached_parsed = queue.cached()
                except Exception as exc:
                    self.page_coverage[index_url] = {"status": "request_failed", "error": type(exc).__name__,
                                                     "discovered_links": len(links), "evidence": 0}
                    continue
                detail_queues[index_url] = queue
                cached_results.extend(cached)
                pending_links = queue.pending_links()
                selected_links = (
                    pending_links[: self.per_page]
                    if self.per_page > 0
                    else pending_links
                )
                started_links, checkpoint_failures = [], 0
                for link in selected_links:
                    try:
                        queue.begin_attempt(link)
                        started_links.append(link)
                    except Exception as exc:
                        checkpoint_failures += 1
                        logger.warning("官方详情尝试检查点失败 %s: %s", link.url, type(exc).__name__)
                selected_links = started_links
                self.page_coverage[index_url] = {
                    "status": (
                        "parsed"
                        if selected_links or cached_parsed
                        else "detail_checkpoint_failed" if checkpoint_failures
                        else "catalog_pending" if catalog_diagnostics and not catalog_diagnostics.get("complete")
                        else "bibliography_pending" if unresolved_citations
                        else ("no_recent_links" if links or catalog_diagnostics.get("complete") else "parse_zero_links")
                    ),
                    "discovered_links": len(links),
                    "allowed_links": len(allowed_links),
                    "index_exclusions": excluded_links,
                    "recent_links": len(recent_links),
                    "selected_links": len(selected_links),
                    "detail_pending": queue.pending_count,
                    "detail_cached": cached_parsed,
                    "detail_exclusions": queue.exclusions,
                    "detail_queue_version": DETAIL_QUEUE_VERSION,
                    "selection_limit_origin": self.limit_origin,
                    "detail_failures": script_failures + checkpoint_failures,
                    "detail_checkpoint_failures": checkpoint_failures,
                    "index_data_urls": script_urls,
                    "index_data_failures": script_failures,
                    "detail_outside_window": cached_outside,
                    "detail_parsed": cached_parsed,
                    "evidence": len(cached),
                    "unresolved_citations": unresolved_citations,
                    "bibliography_diagnostics": bibliography_diagnostics,
                    "catalog_diagnostics": catalog_diagnostics,
                    "resolved_index_url": str(response.url),
                    "index_attempts": index_attempts,
                }
                if self.per_page > 0 and len(pending_links) > self.per_page:
                    message = (
                        "官方研究入口 %s 触发%s：%s → %s"
                    )
                    arguments = (
                        index_url,
                        (
                            "调用方最小取样预算"
                            if self.limit_origin == "caller_sample"
                            else "用户显式 link safety limit"
                        ),
                        len(pending_links),
                        self.per_page,
                    )
                    if self.limit_origin == "caller_sample":
                        logger.info(message, *arguments)
                    else:
                        logger.warning(message, *arguments)
                for link in selected_links:
                    discovered.append((index_url, link))

            # Each healthy detail commits before a slow/cancelled peer; no
            # all-response barrier ahead of the downstream source checkpoint.
            await asyncio.gather(*(complete_detail(index_url, link) for index_url, link in discovered))
        for index_url, rows in bibliography_rows.items():
            self.page_coverage[index_url]["unresolved_citations"] = sum(row["status"] != "primary_verified" for row in rows)
        return list({item.fingerprint: item for item in cached_results}.values())


    def _bind_bibliography_queue(self, rows, queue, cutoff):
        """A bibliography identity alone cannot prove primary-detail closure."""
        for row in rows:
            url = row.get("url")
            if not url:
                continue
            receipt = queue.completed_detail(url)
            if receipt is not None:
                evidence, outside = receipt
                date = _parse_date(evidence.published_at if evidence else row.get("primary_published_at", ""))
                paired = (row.get("status") == "primary_verified"
                          and row.get("primary_detail_contract") == queue.contract
                          and date and _parse_date(row.get("primary_published_at", "")) == date)
                if (evidence is not None and not outside and date and cutoff <= date <= research_now()
                        and normalized_title(evidence.title) == normalized_title(row["title"])
                        and author_aligned(row["author_text"], evidence.authors)):
                    if not paired:
                        self.bibliography_resolver.verified(row, date.isoformat(), detail_contract=queue.contract)
                    continue
                if evidence is None and outside and paired and (date < cutoff or date > research_now()):
                    continue
                queue.reopen(url)
            self.bibliography_resolver.require_primary(row)

    def _parse_detail(self, index_url, link, response, cutoff, bibliography_rows, *, bibliography_verifications=None):
        report_repositories: list[str] = []
        release_urls = ()
        published_report_files: list[str] = []
        if isinstance(response, Exception):
            self.page_coverage[index_url]["detail_failures"] = int(
                self.page_coverage[index_url].get("detail_failures", 0)
            ) + 1
            return None
        try:
            response.raise_for_status()
        except Exception:
            self.page_coverage[index_url]["detail_failures"] = int(
                self.page_coverage[index_url].get("detail_failures", 0)
            ) + 1
            return None
        reason = nonresearch_page_reason(str(response.url),
                                        "" if _is_pdf_response(response, str(response.url)) else response.text)
        if (response.headers.get("cf-mitigated", "").casefold() == "challenge"
                or response.headers.get("x-vercel-mitigated", "").casefold() == "challenge"):
            reason = "access_challenge"
        if reason:
            if reason == "access_challenge":
                self.page_coverage[index_url]["detail_failures"] += 1
                self.page_coverage[index_url].setdefault("detail_access_issues", []).append(
                    {"url": link.url, "reason": reason})
            else:
                self.page_coverage[index_url]["detail_exclusion_reason"] = reason
            return None
        if (
            (urlparse(link.url).path.casefold().endswith(".pdf")
             or "application/pdf" in response.headers.get("content-type", "").casefold())
            and not _is_pdf_response(response, str(response.url))
        ):
            self.page_coverage[index_url]["detail_failures"] = int(
                self.page_coverage[index_url].get("detail_failures", 0)
            ) + 1
            logger.warning("官方报告链接未返回 PDF 文件: %s", link.url)
            return None
        if link.body_hint:
            article = _ArticleParser(str(response.url))
            article.feed(response.text)
            title = link.title or article.title
            body = link.body_hint
            authors = article.authors
            site_name = article.site_name
            published = link.published_at
            modified = article.modified_at
            linked_documents = []
        elif _is_pdf_response(response, str(response.url)):
            try:
                title, body, authors = _extract_pdf_document(response.content)
            except Exception as exc:
                logger.warning("官方 Technical Report PDF 解析失败 %s: %s", link.url, exc)
                self.page_coverage[index_url]["detail_failures"] += 1
                return None
            site_name = ""
            published = link.published_at
            modified = ""
            linked_documents: list[dict[str, str]] = []
        else:
            html_text, article_date = response.text, ""
            if link.fetch_url:
                from sources.qwen_catalog import decode_article
                try:
                    html_text, article_date = decode_article(response, link)
                except Exception:
                    self.page_coverage[index_url]["detail_failures"] += 1
                    return None
            article = _ArticleParser(link.url if link.fetch_url else str(response.url))
            article.feed(html_text)
            title = article.title
            body = _compact_text(article.text)
            from paradigms.work_identity import release_links
            release_urls = release_links(title or link.title, article.links)
            authors = article.authors
            site_name = article.site_name
            # dateModified 只表示网页最近被编辑，不能把一年前发布的工作
            # 伪装成本周新技术。原始发布日期与修改时间必须分栏保留。
            published = article_date or article.published_at or link.published_at
            modified = article.modified_at
            linked_documents = [
                {"title": label or "linked research document", "url": url}
                for label, url in article.links
                if source_link_allowed(index_url, url)
                and looks_like_linked_research_document(label, url)
                and url.rstrip("/") != str(response.url).rstrip("/")
            ]
            linked_documents = list(
                {
                    item["url"].rstrip("/"): item
                    for item in linked_documents
                }.values()
            )
            from sources.official_repository_release_source import official_report_repository, repository_pdf_identity
            owner_id = str((source_record(index_url) or {}).get("owner", ""))
            compact_body = _compact_text(body)
            for label, url in article.links:
                label = _compact_text(label)
                pdf = repository_pdf_identity(url)
                root = official_report_repository(owner_id, url if not pdf else
                                                  f"https://github.com/{pdf[0]}/{pdf[1]}")
                if root and label and (
                    classify_publication(title=label, url=url if pdf else "").origin_kind == "technical_report"
                    or re.search(r"(?:technical report|system report|技术报告)\s*(?::|：|at)?\s*"
                                 + re.escape(label), compact_body, re.I)
                ):
                    report_repositories.append(root)
                    if pdf and _announces_report_file(label, compact_body):
                        published_report_files.append(url)
        title = title or link.title
        if not title or len(body) < 120:
            self.page_coverage[index_url]["detail_failures"] += 1
            return None
        self.page_coverage[index_url]["detail_parsed"] += 1
        published_dt = _parse_date(published)
        if (source_record(index_url) or {}).get("bibliography_arxiv"):
            rows = [row for row in bibliography_rows.get(index_url, []) if row.get("url") == link.url]
            aligned = all(normalized_title(title) == normalized_title(row.get("title", ""))
                          and author_aligned(row.get("author_text", ""), authors) for row in rows)
            if (not published_dt or normalized_title(title) != normalized_title(link.title) or not aligned):
                self.page_coverage[index_url]["detail_failures"] += 1
                return None
            if bibliography_verifications is not None:
                bibliography_verifications.extend((row, published_dt.isoformat()) for row in rows)
        if published_dt and (published_dt < cutoff or published_dt > research_now()):
            self.page_coverage[index_url]["detail_outside_window"] += 1
            return None
        modified_dt = _parse_date(modified)
        # PDF 元数据标题有时只写模型名；保留索引页锚文本，避免把明确标注的
        # “Technical Report”误判成普通模型发布。
        classification = classify_publication(
            title=f"{title} {link.title}",
            url=link.url,
            summary=body,
            metadata=" ".join(
                [
                    site_name,
                    *[
                        f"{item['title']} {item['url']}"
                        for item in linked_documents
                    ],
                ]
            ),
            official=True,
        )
        origin_kind = classification.origin_kind
        host = urlparse(index_url).netloc
        source_meta, owner, publisher_tier = source_identity(index_url)
        owner_name = str(owner.get("name", "")) if owner else ""
        if source_meta:
            publisher_evidence = f"内置研究入口（{publisher_tier}）：{index_url}"
        else:
            publisher_evidence = f"用户追加的重点入口，尚无内置 owner 核验：{index_url}"
        summary_limit = 60_000 if origin_kind == "technical_report" else 16_000
        # A prefix-only excerpt can omit a study's limitations/conclusion and
        # turn separately successful experiments into a false complete system.
        from .arxiv_document_source import _distributed_text_excerpt
        excerpt = _distributed_text_excerpt(body, limit=summary_limit)
        return TechnicalEvidence(
                source=self.source_name,
                evidence_type=EvidenceType.TECHNICAL_BLOG,
                title=title,
                # 永久保留索引发现的稳定 URL；HTTP 跳转终点可能是带
                # Expires/Signature 的临时 CDN 下载地址。
                url=link.url,
                summary=excerpt,
                published_at=(published_dt.isoformat() if published_dt else ""),
                authors=list(dict.fromkeys(authors)),
                # 内置入口使用已核验 owner；用户自定义入口只保留域名，避免
                # 网页伪造 og:site_name 后继承知名机构身份。
                organization=owner_name or host,
                raw={
                    "origin_kind": origin_kind,
                    "origin_classification_reason": classification.reason,
                    "document_format": classification.document_format,
                    "system_layer_count": classification.system_layer_count,
                    "origin_priority": 3 if origin_kind == "technical_report" else 2,
                    "publisher_tier": publisher_tier,
                    "publisher_evidence": publisher_evidence,
                    "research_index_url": index_url,
                    "canonical_source_url": link.url,
                    "document_fetch_url": link.fetch_url,
                    "embedded_published_at": article.published_at if link.fetch_url else "",
                    "index_discovered_url": link.original_url or link.url,
                    "source_published_at": published,
                    "source_modified_at": modified,
                    "date_basis": (
                        "published"
                        if published_dt
                        else "modified_only"
                        if modified_dt
                        else "unknown"
                    ),
                    "resolved_fetch_host": urlparse(str(response.url)).netloc,
                    "linked_research_documents": linked_documents,
                    "linked_report_repositories": list(dict.fromkeys(report_repositories)),
                    **({"declared_release_urls": list(release_urls)} if release_urls else {}),
                    "published_report_files": list(dict.fromkeys(published_report_files)),
                    "source_owner_id": str(source_meta.get("owner", "")) if source_meta else "",
                    "document_excerpt_basis": "distributed" if len(body) > summary_limit else "complete",
                    "document_body_characters": len(body),
                },
        )

    async def _complete_modelbest_catalog(self, client, index_url, first_pages, diagnostics, cutoff):
        """Walk the registered public news API; checkpoint each decoded page."""
        metadata = source_record(index_url) or {}
        endpoint = metadata.get("catalog_endpoint")
        expected = set(metadata.get("catalog_categories", ()))
        missing = expected - set(first_pages)
        unexpected = set(first_pages) - expected
        diagnostics["missing_categories"] = sorted(missing)
        diagnostics["unexpected_categories"] = sorted(unexpected)
        tasks, extra_links, request_count = [], [], 0
        diagnostics["pagination_tasks"] = tasks
        if not endpoint:
            diagnostics["complete"] = False
            return []
        api_url = urljoin(index_url, endpoint)
        if urlparse(api_url).netloc != urlparse(index_url).netloc:
            raise ValueError("Catalog endpoint must remain on registered origin")
        for category, first in first_pages.items():
            if category not in expected:
                continue
            if not first["data"]["hasMore"]:
                continue
            signature = hashlib.sha256(json.dumps([1, index_url, category, first,
                research_now().isoformat(), self.lookback_days, endpoint], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            stage = "modelbest_catalog_pages"
            cache = self.stage_cache.cache_get(stage, signature) if self.stage_cache else None
            if cache is not None and not isinstance(cache, dict):
                raise ValueError("Invalid catalog page checkpoint")
            pages = [] if cache is None else cache.get("pages")
            if not isinstance(pages, list):
                raise ValueError("Invalid catalog page checkpoint")
            task = {"category_id": category, "next_page": 2, "status": "pending", "pages_completed": 1}
            tasks.append(task)
            seen = {hashlib.sha256(json.dumps(first["data"]["list"], sort_keys=True, ensure_ascii=False).encode()).hexdigest()}
            for number, page in enumerate(pages, 2):
                if (not isinstance(page, dict) or page.get("number") != number
                        or type(page.get("has_more")) is not bool or not isinstance(page.get("links"), list)
                        or not isinstance(page.get("diagnostics"), dict)
                        or not isinstance(page.get("payload_signature"), str)
                        or (number > 2 and not pages[number - 3]["has_more"])):
                    raise ValueError("Invalid catalog page checkpoint identity")
                _merge_catalog_diagnostics(diagnostics, page["diagnostics"])
                extra_links.extend(_ResearchLink(**value) for value in page["links"])
                seen.add(page["payload_signature"])
                task.update(next_page=number + 1, pages_completed=number)
            more = not pages or pages[-1]["has_more"]
            while more and request_count < 20:
                try:
                    await self.catalog_sleeper(1.0)
                    request_count += 1
                    response = await client.post(api_url, json={"cateId": category,
                        "pageNum": task["next_page"], "pageSize": 30}, headers={"Content-Language": "zh"})
                    response.raise_for_status()
                    if urlparse(str(response.url)).netloc != urlparse(api_url).netloc or len(response.content) > 2_000_000:
                        raise ValueError("Catalog response violates origin/size contract")
                    payload = response.json()
                    links, detail = _discover_modelbest_page(payload, str(category), cutoff=cutoff)
                    digest = hashlib.sha256(json.dumps(payload["data"]["list"], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                    if digest in seen:
                        raise ValueError("Catalog pagination repeated a page")
                    seen.add(digest)
                    next_more = payload["data"]["hasMore"]
                    page = {"number": task["next_page"], "has_more": next_more,
                            "links": [asdict(link) for link in links], "diagnostics": detail,
                            "payload_signature": digest}
                    if self.stage_cache:
                        self.stage_cache.cache_save(stage, signature, {"pages": [*pages, page]})
                    pages.append(page)
                    more = next_more
                    _merge_catalog_diagnostics(diagnostics, detail)
                    extra_links.extend(links)
                    task.update(next_page=task["next_page"] + 1, pages_completed=task["pages_completed"] + 1)
                except Exception as exc:
                    task["reason"] = type(exc).__name__
                    break
            task["status"] = "pending" if more else "completed"
            if more and request_count >= 20:
                task["reason"] = "catalog_request_safety_limit"
        diagnostics["pagination_requests"] = request_count
        diagnostics["pagination_pending"] = len(missing) + len(unexpected) + sum(task["status"] != "completed" for task in tasks)
        diagnostics["complete"] = not diagnostics["pagination_pending"] and not diagnostics["pending_records"]
        return extra_links

    def coverage(self) -> dict[str, object]:
        statuses = list(self.page_coverage.values())
        return {
            "total_pages": len(self.pages),
            "checked_pages": len(statuses),
            "request_failed": sum(
                item.get("status") == "request_failed" for item in statuses
            ),
            "parse_zero_links": sum(
                item.get("status") == "parse_zero_links" for item in statuses
            ),
            "no_recent_links": sum(
                item.get("status") == "no_recent_links" for item in statuses
            ),
            "detail_failures": sum(
                int(item.get("detail_failures", 0) or 0) for item in statuses
            ),
            "unresolved_citations": sum(int(item.get("unresolved_citations", 0)) for item in statuses),
            "detail_pending": sum(int(item.get("detail_pending", 0)) for item in statuses),
            "nonresearch_excluded": sum(len(item.get("index_exclusions", [])) + len(item.get("detail_exclusions", []))
                                        for item in statuses),
            "evidence": sum(int(item.get("evidence", 0) or 0) for item in statuses),
            "pages": self.page_coverage,
        }


def _auxiliary_html(tag, attributes, *, in_body=False):
    """Only structural UI chrome; never remove text based on research terms."""
    names = set((attributes.get("class", "") + " " + attributes.get("id", "")).casefold().split())
    auxiliary = tag not in {"body", "main", "article"} and any(
        name == marker or name.startswith(marker + "-") or name.startswith(marker + "_")
        for name in names for marker in {"related", "recommendations", "recommended", "sidebar",
                                        "navbar", "navigation", "cookie-banner", "cookie-consent"}
    )
    style = re.sub(r"\s+", "", attributes.get("style", "")).casefold()
    return (tag in {"script", "style", "svg", "nav", "aside", "noscript", "button", "select", "form"}
            or tag in {"header", "footer"} and not in_body or auxiliary
            or "hidden" in attributes or attributes.get("aria-hidden", "").casefold() == "true"
            or "display:none" in style or "visibility:hidden" in style
            or attributes.get("role", "").casefold() in {
                "navigation", "complementary", "contentinfo", "menubar", "banner", "dialog", "alertdialog"})


class _AnchorParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.anchors: list[tuple[str, str]] = []
        self._href = ""
        self._label = ""
        self._text: list[str] = []
        self._elements: list[tuple[str, bool]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key.casefold(): value or "" for key, value in attrs}
        lowered = tag.casefold()
        excluded = (any(value for _, value in self._elements)
                    or _auxiliary_html(lowered, attributes))
        if lowered not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
            self._elements.append((lowered, excluded))
        if lowered == "img" and self._href and attributes.get("alt"):
            self._text.append(attributes["alt"])
        if lowered != "a" or excluded:
            return
        self._href = attributes.get("href") or ""
        self._label = attributes.get("aria-label") or attributes.get("title") or ""
        self._text = []

    def handle_data(self, data: str) -> None:
        if self._href:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.casefold() == "a" and self._href:
            title = _compact_text(" ".join(self._text)) or _compact_text(self._label)
            self.anchors.append((title, self._href))
            self._href = ""
            self._label = ""
            self._text = []
        for index in range(len(self._elements) - 1, -1, -1):
            if self._elements[index][0] == tag.casefold():
                del self._elements[index:]
                break


class _ArticleParser(HTMLParser):
    def __init__(self, base_url: str = ""):
        super().__init__()
        self.base_url = base_url
        self.title = ""
        self._citation_title = ""
        self._published_metadata = ""
        self._fallback_date = ""
        self._body_date = ""
        self._article_date = ""
        self.modified_at = ""
        self.authors: list[str] = []
        self.site_name = ""
        self._link_records: list[tuple[str, str, bool, bool, bool]] = []
        self._title_parts: list[str] = []
        self._text_parts: list[str] = []
        self._body_parts: list[str] = []
        self._article_parts: list[str] = []
        self._elements: list[tuple[str, bool, bool]] = []
        self._has_article_body = False
        self._in_title = False
        self._href = ""
        self._link_label: list[str] = []
        self._byline_root_depth = 0
        self._byline_paragraph_seen = False
        self._byline_depth = 0
        self._byline_parts: list[str] = []
        self._byline_em = False

    @property
    def published_at(self) -> str:
        return self._published_metadata or self._article_date or self._body_date or self._fallback_date

    @property
    def text(self) -> str:
        # Previously only links were scoped to main/article; page chrome still
        # entered the model as prose. Prefer the narrowest explicit body, with
        # a fallback for simple academic pages without semantic containers.
        return " ".join(self._article_parts or self._body_parts or self._text_parts)

    @property
    def links(self) -> list[tuple[str, str]]:
        return [
            (label, url)
            for label, url, in_body, metadata, in_article in self._link_records
            if metadata or (in_article if self._article_parts else not self._has_article_body or in_body)
        ]

    def _excluded(self) -> bool:
        return any(item[1] for item in self._elements)

    def _in_body(self) -> bool:
        return any(item[2] for item in self._elements)

    def _in_article(self) -> bool:
        return any(tag == "article" and not excluded for tag, excluded, _ in self._elements)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.casefold()
        attributes = {key.casefold(): value or "" for key, value in attrs}
        container_names = set((attributes.get("class", "") + " " + attributes.get("id", "")).casefold().split())
        excluded = self._excluded() or _auxiliary_html(lowered, attributes, in_body=self._in_body())
        # Related-post cards can be <article> elements outside the actual post
        # (IBM uses data-testid=blog-post-card). They are navigation, not the
        # narrowest article body. Do not apply this to index-link discovery.
        test_id = attributes.get("data-testid", "").casefold()
        if lowered == "article" and test_id.endswith(("post-card", "article-card", "publication-card")):
            excluded = True
        in_body = not excluded and (
            lowered in {"main", "article"} or attributes.get("role", "").casefold() == "main" or self._in_body()
        )
        if in_body:
            self._has_article_body = True
        if lowered not in {"area", "base", "br", "col", "embed", "hr", "img",
                           "input", "link", "meta", "param", "source", "track", "wbr"}:
            self._elements.append((lowered, excluded, in_body))
        # This registered layout has an italic signature in the FIRST body
        # paragraph, not author meta tags. Prose/other footnotes are not authors.
        if (not excluded and lowered == "div"
                and urlparse(self.base_url).hostname in {"anthropic.com", "www.anthropic.com"}
                and urlparse(self.base_url).path.startswith("/research/")
                and any(name.startswith("articledetail-") and name.endswith("__body-container")
                        for name in container_names)):
            self._byline_root_depth = len(self._elements)
        if (not excluded and lowered == "p" and self._byline_root_depth
                and not self._byline_paragraph_seen):
            self._byline_paragraph_seen = True
            if "post-footnote" in container_names:
                self._byline_depth = len(self._elements)
        if lowered == "em" and self._byline_depth:
            self._byline_em = True
        if lowered == "title":
            self._in_title = True
        if not excluded and lowered == "time" and attributes.get("datetime"):
            self._fallback_date = self._fallback_date or attributes["datetime"]
            if in_body:
                self._body_date = self._body_date or attributes["datetime"]
            if self._in_article():
                self._article_date = self._article_date or attributes["datetime"]
        if not excluded and lowered == "a" and attributes.get("href"):
            self._href = urljoin(self.base_url, attributes["href"])
            self._link_label = []
        if not excluded and lowered == "link":
            rel = attributes.get("rel", "").casefold()
            href = attributes.get("href", "")
            if href and (
                "alternate" in rel
                or "canonical" in rel
                or attributes.get("type", "").casefold() == "application/pdf"
            ):
                self._link_records.append(
                    (
                        attributes.get("title", "") or rel,
                        urljoin(self.base_url, href),
                        False,
                        True,
                        False,
                    )
                )
        if not excluded and lowered == "meta":
            key = (attributes.get("property") or attributes.get("name") or "").casefold()
            if key in {
                "article:published_time",
                "date",
                "datepublished",
                "citation_publication_date",
                "citation_date",
            }:
                self._published_metadata = self._published_metadata or attributes.get("content", "")
            if key in {"article:modified_time", "datemodified", "last-modified"}:
                self.modified_at = self.modified_at or attributes.get("content", "")
            if key in {"author", "citation_author"}:
                author = _compact_text(attributes.get("content", ""))
                # arXiv's citation_author is explicitly family, given. Keep
                # all name tokens, but present the same given-family form as
                # its scholarly API; never reinterpret generic author lists.
                if key == 'citation_author' and urlparse(self.base_url).hostname == 'arxiv.org':
                    from .publication_dates import arxiv_author_name
                    author = arxiv_author_name(author)
                if author and not author.startswith(("http://", "https://")):
                    self.authors.append(author)
            if key == "og:site_name":
                self.site_name = self.site_name or _compact_text(
                    attributes.get("content", "")
                )
            if key == 'citation_title':
                value = _compact_text(attributes.get('content', ''))
                if value:
                    if self._citation_title and normalized_title(value) != normalized_title(self._citation_title):
                        raise ValueError('Conflicting scholarly document titles')
                    self._citation_title = value
                    self.title = value
            elif key in {"og:title", "twitter:title"}:
                self.title = self.title or _compact_text(
                    attributes.get("content", "")
                )
            if key in {"citation_pdf_url", "pdf_url"} and attributes.get("content"):
                self._link_records.append(
                    (
                        "citation PDF",
                        urljoin(self.base_url, attributes["content"]),
                        False,
                        True,
                        False,
                    )
                )

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.casefold()
        if lowered == "p" and self._byline_depth == len(self._elements):
            names = [value.strip() for value in re.split(r",\s*|\s+and\s+", _compact_text(" ".join(self._byline_parts)))]
            pattern = r"(?:[A-ZÀ-ÖØ-Þ][\w.'’\-]*(?:\s+[A-ZÀ-ÖØ-Þ][\w.'’\-]*){1,5}|[\u4e00-\u9fff]{2,10})"
            if (self._byline_em and 1 <= len(names) <= 12
                    and all(plausible_researcher_name(name) and re.fullmatch(pattern, name)
                            and not name.startswith(("Read ", "See ", "Note ", "Source ")) for name in names)):
                self.authors.extend(name for name in names if name not in self.authors)
            self._byline_depth = 0
        if lowered == "title":
            self._in_title = False
            self.title = self.title or _compact_text(
                " ".join(self._title_parts)
            ).split(" | ", 1)[0]
        if lowered == "a" and self._href:
            self._link_records.append(
                (_compact_text(" ".join(self._link_label)), self._href,
                 self._in_body(), False, self._in_article())
            )
            self._href = ""
            self._link_label = []
        for index in range(len(self._elements) - 1, -1, -1):
            if self._elements[index][0] == lowered:
                if self._byline_root_depth > index:
                    self._byline_root_depth = 0
                del self._elements[index:]
                break

    def handle_data(self, data: str) -> None:
        if self._byline_depth and not self._excluded():
            self._byline_parts.append(data)
        if self._in_title:
            self._title_parts.append(data)
        if self._href:
            self._link_label.append(data)
        if not self._excluded() and not self._in_title and data.strip():
            self._text_parts.append(data.strip())
            if self._in_body():
                self._body_parts.append(data.strip())
            if self._in_article():
                self._article_parts.append(data.strip())


class _StructuredDataParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.blocks: list[str] = []
        self._capture = False
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key.casefold(): value or "" for key, value in attrs}
        if (
            tag.casefold() == "script"
            and attributes.get("type", "").casefold() == "application/ld+json"
        ):
            self._capture = True
            self._parts = []

    def handle_data(self, data: str) -> None:
        if self._capture:
            self._parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.casefold() == "script" and self._capture:
            self.blocks.append("".join(self._parts))
            self._capture = False
            self._parts = []


class _BibliographicParser(_ArticleParser):
    """Only collect explicit citation paragraphs, honoring body exclusions."""
    def __init__(self):
        super().__init__()
        self.paragraphs = []
        self._citation = None

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if tag.casefold() == "p" and not self._excluded():
            self._citation = []

    def handle_data(self, data):
        super().handle_data(data)
        if self._citation is not None and not self._excluded():
            self._citation.append(data)

    def handle_endtag(self, tag):
        if tag.casefold() == "p" and self._citation is not None:
            self.paragraphs.append(_compact_text(" ".join(self._citation)))
            self._citation = None
        super().handle_endtag(tag)


def _citation_title(text, year_end):
    # Anchor to the title immediately after the citation year. A quote inside
    # the title is not its end; NYU contains e.g. “ ”AI Watermarking”: … ”.
    # Multiple plausible closing delimiters stay ambiguous rather than sending
    # a truncated prefix to exact-title identity lookup.
    tail = text[year_end:].lstrip(" .,;")
    if not tail or tail[0] not in {'“', '"'}:
        return ""
    closing = '”' if tail[0] == '“' else '"'
    ends = list(re.finditer(re.escape(closing) + r"(?=\s*(?:[,;.]|$))", tail[1:]))
    if len(ends) != 1:
        return ""
    title = _compact_text(tail[1:ends[0].start() + 1])
    return title if 5 <= len(title) <= 800 else ""


def _discover_bibliographic_publications(html_text, *, cutoff=None, diagnostics=None):
    parser = _BibliographicParser()
    parser.feed(html_text)
    links, unresolved, total, outside_years = {}, 0, 0, 0
    pending_records, explicit_records = [], []
    for text in parser.paragraphs:
        # A citation year is not a publication timestamp. Resolve the explicit
        # arXiv ID through its canonical landing page and normal detail parser.
        year = re.search(r"\((20\d{2})\)", text)
        if not year or not re.search(r'[“"]', text):
            continue
        total += 1
        # A known earlier calendar year cannot overlap this fixed window.
        # This is an exclusion bound, NOT a guessed publication date. Keep
        # same-year/undated inputs unknown and verify their primary metadata.
        if cutoff is not None and int(year.group(1)) < cutoff.year:
            outside_years += 1
            continue
        identifier = re.search(r"\barXiv\s*:\s*(\d{4}\.\d{4,5}(?:v\d+)?)\b", text, re.I)
        title = _citation_title(text, year.end())
        # Only explicit identifiers qualify; a journal/conference name or a
        # paper title is not permission to synthesize a primary URL.
        doi = re.search(r"(?:https?://doi\.org/|\bdoi\s*:\s*)(10\.\d{4,9}/[^\s<>\"”]+)", text, re.I)
        if not title or not (identifier or doi):
            unresolved += 1
            pending_records.append({
                "key": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "title": title,
                "citation_year": int(year.group(1)),
                "author_text": _compact_text(text[:year.start()]).strip(" .,;"),
                "status": "pending_primary_metadata",
                "date_basis": "year_only_not_publication_date",
            })
            continue
        url = ("https://arxiv.org/abs/" + identifier.group(1) if identifier
               else "https://doi.org/" + doi.group(1).rstrip(".,;"))
        links[url] = _ResearchLink(title=title, url=url)
        explicit_records.append({"key": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "title": title, "citation_year": int(year.group(1)),
            "author_text": _compact_text(text[:year.start()]).strip(" .,;"), "explicit_url": url})
    if diagnostics is not None:
        diagnostics.update(citation_records=total, outside_window_by_year=outside_years,
                           resolved_arxiv_urls=sum(url.startswith("https://arxiv.org/") for url in links),
                           resolved_doi_urls=sum(url.startswith("https://doi.org/") for url in links),
                           unresolved_in_window=unresolved,
                           unresolved_boundary="window_year_candidates_not_verified_recent_publications",
                           pending_records=pending_records, explicit_records=explicit_records)
    return list(links.values()), unresolved


def _discover_modelbest_catalog(html_text, *, cutoff=None, page_payloads=None):
    """Decode only registered public Nuxt news data, never JavaScript.

    URLs and publishTime must be explicit card fields. No route construction
    from numeric IDs, no dateModified/createTime fallback, no model-card or
    image URLs. Unresolved cards and truncated category pages block coverage.
    """
    match = re.search(r'<script\b[^>]*\bid=["\']__NUXT_DATA__["\'][^>]*>(.*?)</script>', html_text, re.S | re.I)
    if not match or len(match.group(1)) > 2_000_000:
        raise ValueError("Registered Nuxt catalog is missing or too large")
    heap = json.loads(match.group(1))
    if not isinstance(heap, list) or not heap or len(heap) > 20000:
        raise ValueError("Invalid Nuxt data heap")
    visiting, memo = set(), {}

    def raw(index):
        if type(index) is not int or not 0 <= index < len(heap):
            raise ValueError("Invalid Nuxt data reference")
        value = heap[index]
        wrappers = set()
        while isinstance(value, list) and value and isinstance(value[0], str):
            if len(value) != 2 or value[0] not in {"Reactive", "ShallowReactive", "Ref", "ShallowRef"}:
                raise ValueError("Unsupported Nuxt data wrapper")
            reference = value[1]
            if type(reference) is not int or not 0 <= reference < len(heap) or reference in wrappers:
                raise ValueError("Invalid Nuxt wrapper reference")
            wrappers.add(reference)
            value = heap[reference]
        return value

    def decode(index, depth=0):
        if type(index) is not int:
            raise ValueError("Invalid Nuxt data reference type")
        if index == -1:
            return None  # devalue's declared undefined sentinel
        if not 0 <= index < len(heap):
            raise ValueError("Invalid Nuxt data reference range")
        if depth > 50 or index in visiting:
            raise ValueError("Cyclic/deep Nuxt catalog")
        if index in memo:
            return memo[index]
        visiting.add(index)
        try:
            value = raw(index)
            if isinstance(value, dict):
                result = {key: decode(reference, depth + 1) for key, reference in value.items()}
            elif isinstance(value, list):
                result = [decode(reference, depth + 1) for reference in value]
            elif value is None or isinstance(value, (str, bool, int, float)):
                result = value
            else:
                raise ValueError("Invalid Nuxt catalog value")
            memo[index] = result
            return result
        finally:
            visiting.remove(index)

    root = raw(0)
    if not isinstance(root, dict) or "data" not in root:
        raise ValueError("Nuxt catalog root data is missing")
    data = raw(root["data"])
    if not isinstance(data, dict):
        raise ValueError("Nuxt catalog data is invalid")
    categories = [(name, reference) for name, reference in data.items()
                  if re.fullmatch(r"news-cate-\d+-1-30", name)]
    if not categories:
        raise ValueError("Registered news categories are missing")
    links, pending = {}, []
    records, outside, pagination = 0, 0, 0
    for category, reference in categories:
        payload = decode(reference)
        category_id = int(category.split("-")[2])
        page_links, detail = _discover_modelbest_page(payload, str(category_id), cutoff=cutoff)
        if page_payloads is not None:
            page_payloads[category_id] = payload
        pagination += int(payload["data"]["hasMore"])
        records += detail["records"]
        outside += detail["outside_window"]
        pending.extend(detail["pending_records"])
        links.update((link.url, link) for link in page_links)
    return list(links.values()), {"categories": len(categories), "records": records,
                                "outside_window": outside, "pagination_pending": pagination,
                                "pending_records": pending, "resolved_links": len(links)}


def _discover_modelbest_page(payload, category, *, cutoff=None):
    if not isinstance(payload, dict) or type(payload.get("code")) is not int or payload["code"] != 1:
        raise ValueError("News category returned a non-success payload")
    page = payload.get("data")
    if not isinstance(page, dict) or type(page.get("hasMore")) is not bool:
        raise ValueError("News category pagination contract is missing")
    cards = page.get("list")
    # The public endpoint explicitly returns null for exhausted empty pages.
    if cards is None and not page["hasMore"]:
        cards = []
    if not isinstance(cards, list) or (not cards and page["hasMore"]):
        raise ValueError("News category list is invalid or makes no progress")
    links, pending, outside = {}, [], 0
    for card in cards:
        if not isinstance(card, dict) or not isinstance(card.get("title"), str) or not card["title"].strip():
            raise ValueError("News card identity is missing")
        published = card.get("publishTime") if isinstance(card.get("publishTime"), str) else ""
        date = _parse_date(published)
        if date and date.year == 1:
            date = None
        if date and cutoff is not None and date < cutoff:
            outside += 1
            continue
        url = card.get("link") if isinstance(card.get("link"), str) else ""
        parsed = urlparse(url)
        temporary = any(key.casefold() in {"expires", "signature"} or key.casefold().startswith("x-amz-")
                        for key, _ in parse_qsl(parsed.query))
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or temporary:
            pending.append({"key": hashlib.sha256(json.dumps([category, card.get("id"), card["title"]], ensure_ascii=False).encode()).hexdigest(),
                            "title": card["title"], "status": "pending_primary_url"})
            continue
        links.setdefault(url, _ResearchLink(title=card["title"].strip(), url=url, published_at=date.isoformat() if date else ""))
    return list(links.values()), {"records": len(cards), "outside_window": outside,
                                "pending_records": pending, "resolved_links": len(links)}


def _merge_catalog_diagnostics(target, page):
    for field in ("records", "outside_window", "resolved_links"):
        target[field] += page[field]
    target["pending_records"].extend(page["pending_records"])


def _discover_index_links(html_text: str, base_url: str, *, source_url: str | None = None,
                          exclusions: list | None = None) -> list[_ResearchLink]:
    parser = _AnchorParser()
    parser.feed(html_text)
    by_url: dict[str, _ResearchLink] = {}
    metadata = source_record(source_url or base_url) or {}
    raw_links = list(parser.anchors)
    # Next.js 等站点常把发布日期放在卡片外部，只在 hydration 数据里保留
    # title/href/date。读取这份公开结构化数据，避免“链接抓到了但日期丢失”。
    raw_links.extend(
        (item.title, item.url, item.published_at)
        for item in _discover_embedded_publications(html_text, base_url, path_cards=metadata.get("embedded_path_cards", False))
    )
    detail_pattern = metadata.get("detail_path_pattern", "")
    for raw_link in raw_links:
        if len(raw_link) == 2:
            title, href = raw_link
            embedded_date = ""
        else:
            title, href, embedded_date = raw_link
        url = urljoin(base_url, href)
        if reason := nonresearch_page_reason(url, title=title):
            if exclusions is not None:
                exclusions.append({"url": url, "reason": reason})
            continue
        if url.rstrip("/") == base_url.rstrip("/") or href.startswith("#"):
            continue
        if _generic_index_label(title):
            continue
        # Empty Webflow image anchors still carry a real article URL. Use its
        # explicit slug only as a discovery label; detail parsing verifies the
        # actual article title/body before a candidate can be created.
        if not title and re.search(r"/(?:research|articles?|news)/[^/]+/?$", urlparse(url).path):
            title = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1].replace("-", " ")
        known_catalog_detail = bool(detail_pattern and urlparse(url).hostname == urlparse(base_url).hostname
                                    and re.fullmatch(detail_pattern, urlparse(url).path) and len(title) >= 8)
        if not _looks_like_research_link(title, url) and not known_catalog_detail:
            continue
        date = embedded_date or _date_from_text(title)
        cleaned_title = re.sub(
            r"^\s*\d{4}[-/.]\d{2}[-/.]\d{2}\s*",
            "",
            title,
        ).strip()
        key = url.rstrip("/")
        previous = by_url.get(key)
        candidate = _ResearchLink(
            title=cleaned_title or title,
            url=url,
            published_at=date,
        )
        if (
            previous is None
            or (candidate.published_at and not previous.published_at)
            or len(candidate.title) > len(previous.title)
        ):
            by_url[key] = candidate
    return sorted(
        by_url.values(),
        key=lambda item: (bool(item.published_at), item.published_at),
        reverse=True,
    )


def _publication_script_urls(html_text: str, base_url: str, metadata: dict) -> list[str]:
    """Only fetch a registered, same-origin publication data script, not JS bundles in general."""
    pattern = metadata.get("index_script_pattern")
    if not pattern:
        return []
    urls = []
    for href in re.findall(r'<script[^>]+src=["\']([^"\']+)', html_text, re.I):
        url = urljoin(base_url, html_lib.unescape(href))
        parsed = urlparse(url)
        if (parsed.scheme in {"https", "http"} and parsed.netloc == urlparse(base_url).netloc
                and re.fullmatch(pattern, parsed.path) and not parsed.query):
            if url not in urls:
                urls.append(url)
    if len(urls) > 1:
        # The caller records the missing registered data source as a failure.
        # One changed index must not discard healthy peers in the same fetch.
        return []
    return urls


def _publication_module_urls(script_text: str, base_url: str, metadata: dict) -> list[str]:
    """Registered public lazy module only; no evaluation or general JS crawling."""
    pattern = metadata.get("publication_module_pattern")
    if not pattern:
        return []
    urls = set()
    for literal in re.findall(r'"((?:\\.|[^"\\])*)"', script_text):
        try:
            path = json.loads('"' + literal + '"')
        except ValueError:
            continue
        # Vite's dependency map uses root-relative "assets/..." literals.
        path = "/" + path if path.startswith("assets/") else path
        if re.fullmatch(pattern, path):
            urls.add(urljoin(base_url, path))
    return sorted(urls)


def _discover_literal_publications(script_text: str, base_url: str, *, schema: str = "gear") -> list[_ResearchLink]:
    """Read explicit publication-card string literals; NEVER execute/eval remote JS.

    NVIDIA GEAR embeds title/paperLink/projectLink cards in its page bundle.
    Conference dates are not publication dates. A card only discovers a URL;
    its first-party project detail must still pass the normal body/date parser.
    """
    results = {}
    fields = {"title": "title", "paperLink": "paperLink", "projectLink": "projectLink"}
    if schema == "tencent_arc":
        fields = {"paper_title": "title", "paper_titleEn": "title", "paper_pdf": "paperLink"}
    elif schema != "gear":
        raise ValueError("Unregistered publication script schema")
    for chunk in re.findall(r"\{[^{}]{0,20000}\}", script_text):
        values = {}
        for key, target in fields.items():
            match = re.search(r'(?:^|[,{])\s*(?:"' + key + r'"|' + key + r')\s*:\s*("(?:\\.|[^"\\])*")', chunk)
            if match:
                try:
                    values[target] = json.loads(match.group(1))
                except ValueError:
                    continue
        title = _compact_text(values.get("title", ""))
        project_url = urljoin(base_url, values.get("projectLink", ""))
        # A project on an unverified outside host must not swallow the card's
        # accessible primary paper. Existing source-owner rules still apply.
        href = values.get("projectLink") if values.get("projectLink") and source_link_allowed(base_url, project_url) else values.get("paperLink")
        if title and href:
            url = urljoin(base_url, href)
            if urlparse(url).scheme in {"http", "https"}:
                original_url = url
                # Explicit arXiv identifiers have a stable canonical landing
                # page. Verify metadata/abstract first instead of downloading
                # a large PDF just to learn its date. Preserve the discovered
                # URL; full report hydration remains a separate research stage.
                parsed = urlparse(url)
                identifier = re.fullmatch(r"/pdf/(\d{4}\.\d{4,5}(?:v\d+)?)(?:\.pdf)?/?", parsed.path)
                if schema == "tencent_arc" and parsed.hostname == "arxiv.org" and identifier and not parsed.query:
                    url = "https://arxiv.org/abs/" + identifier.group(1)
                results[url] = _ResearchLink(title=title, url=url, original_url=original_url)
    return list(results.values())


def _discover_latest_changelog_entry(
    html_text: str,
    page_url: str,
    cutoff: datetime,
) -> _ResearchLink | None:
    """Extract the newest dated section from a first-party changelog page."""

    # Registered changelogs can render a publication-date badge as a button.
    # Preserve ONLY exact date labels, not arbitrary UI/button prose globally.
    def date_label(match):
        value = _compact_text(re.sub(r"<[^>]+>", " ", html_lib.unescape(match.group(1))))
        return "<time>" + value + "</time>" if re.fullmatch(r"20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}", value) else match.group(0)
    parser = _ArticleParser(page_url)
    parser.feed(re.sub(r"<button\b[^>]*>(.*?)</button>", date_label, html_text, flags=re.I | re.S))
    text = _compact_text(parser.text)
    matches = list(
        re.finditer(r"\b(20\d{2}[-/.]\d{1,2}[-/.]\d{1,2})\b", text)
    )
    dated: list[tuple[datetime, re.Match[str]]] = []
    for match in matches:
        published = _parse_date(match.group(1))
        if published and cutoff <= published <= research_now():
            dated.append((published, match))
    if not dated:
        return None
    published, match = max(dated, key=lambda value: value[0])
    next_start = next(
        (value.start() for value in matches if value.start() > match.start()),
        min(match.end() + 5000, len(text)),
    )
    section = _compact_text(text[match.end() : next_start])[:5000]
    if len(section) < 80:
        section = _compact_text(text[match.start() : match.end() + 5000])[:5000]
    title = re.split(r"(?<=[.!?。！？])\s+", section, maxsplit=1)[0][:220]
    if len(title) < 5:
        title = parser.title or f"Official update {published.date().isoformat()}"
    return _ResearchLink(
        title=title,
        url=page_url,
        published_at=published.date().isoformat(),
        body_hint=section,
    )


def _discover_embedded_publications(
    html_text: str,
    base_url: str,
    *, path_cards: bool = False,
) -> list[_ResearchLink]:
    """从 JSON-LD 与公开 hydration 数据提取 title/href/date 卡片。"""
    normalized = html_lib.unescape(html_text)
    normalized = re.sub(r"\\+/", "/", normalized)
    normalized = re.sub(r'\\+"', '"', normalized)
    results: dict[str, _ResearchLink] = {}
    structured = _StructuredDataParser()
    structured.feed(html_text)
    for block in structured.blocks:
        try:
            payload = json.loads(block)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        for item in _walk_structured_publications(payload, base_url):
            results[item.url.rstrip("/")] = item
    # Cards may contain nested image/author objects. A flat-brace regex drops
    # exactly those cards (e.g. current Anthropic research). Decode JSON data,
    # never execute the surrounding hydration JavaScript.
    decoder, offset, objects = json.JSONDecoder(), 0, 0
    while objects < 20000:
        start = normalized.find("{", offset)
        if start < 0:
            break
        try:
            payload, end = decoder.raw_decode(normalized, start)
        except (ValueError, RecursionError):
            offset = start + 1
            continue
        offset, objects = end, objects + 1
        for item in _walk_structured_publications(payload, base_url):
            if not path_cards or re.fullmatch(r"/research/(?:en|zh)/[^/]+/?", urlparse(item.url).path):
                results[item.url.rstrip("/")] = item
    for chunk in re.findall(r"\{[^{}]{0,5000}\}", normalized):
        title_match = re.search(
            r'"(?:title|name)"\s*:\s*"((?:\\.|[^"])*)"',
            chunk,
            flags=re.IGNORECASE,
        )
        href_match = re.search(
            r'"(?:href|url|link' + ('|path' if path_cards else '') + r')"\s*:\s*"((?:\\.|[^"])*)"',
            chunk,
            flags=re.IGNORECASE,
        )
        date_match = re.search(
            r'"(?:date|published_at|publishedAt|datePublished)"\s*:\s*"([^"]+)"',
            chunk,
            flags=re.IGNORECASE,
        )
        if not title_match or not href_match:
            continue
        title = _compact_text(title_match.group(1))
        url = urljoin(base_url, href_match.group(1))
        if path_cards and not re.fullmatch(r"/research/(?:en|zh)/[^/]+/?", urlparse(url).path):
            continue
        date = (_date_from_text(date_match.group(1)) or _normalize_date(date_match.group(1))) if date_match else ""
        if not title or not url.startswith(("http://", "https://")):
            continue
        results[url.rstrip("/")] = _ResearchLink(
            title=title,
            url=url,
            published_at=date,
        )
    return list(results.values())


def _walk_structured_publications(
    payload: object,
    base_url: str,
    _depth: int = 0,
) -> list[_ResearchLink]:
    results: list[_ResearchLink] = []
    if _depth > 50:
        return results
    if isinstance(payload, list):
        for item in payload:
            results.extend(_walk_structured_publications(item, base_url, _depth + 1))
        return results
    if not isinstance(payload, dict):
        return results

    title = _structured_scalar(
        payload.get("headline")
        or payload.get("name")
        or payload.get("title")
    )
    url_value = (
        payload.get("url")
        or payload.get("href")
        or payload.get("contentUrl")
        or payload.get("mainEntityOfPage")
    )
    if isinstance(url_value, dict):
        url_value = url_value.get("@id") or url_value.get("url")
    url = urljoin(base_url, _structured_scalar(url_value))
    published = _structured_scalar(
        payload.get("datePublished")
        or payload.get("dateCreated")
        or payload.get("uploadDate")
        or payload.get("date")
    )
    if title and _structured_scalar(url_value) and url.startswith(("http://", "https://")):
        results.append(
            _ResearchLink(
                title=title,
                url=url,
                published_at=_date_from_text(published) or _normalize_date(published),
            )
        )
    for value in payload.values():
        if isinstance(value, (dict, list)):
            results.extend(_walk_structured_publications(value, base_url, _depth + 1))
    return results


def _structured_scalar(value: object) -> str:
    return _compact_text(str(value)) if isinstance(value, (str, int, float)) else ""


def _looks_like_research_link(title: str, url: str) -> bool:
    if not title or len(title) < 5 or not url.startswith(("http://", "https://")):
        return False
    if nonresearch_page_reason(url, title=title):
        return False
    lowered_title = title.casefold()
    lowered_path = urlparse(url).path.casefold()
    if _generic_index_label(title):
        return False
    if re.search(r"/research/(?:tools|academic-programs|events-conferences|focus-area|research-area|lab|people)(?:/|$)", lowered_path):
        return False
    if re.search(r"/(?:abs|pdf)/\d{4}\.\d{4,5}(?:v\d+)?(?:\.pdf)?/?$", lowered_path) and urlparse(url).hostname in {"arxiv.org", "export.arxiv.org"}:
        return True
    if urlparse(url).hostname == "openreview.net" and lowered_path == "/forum" and "id=" in urlparse(url).query:
        return True
    title_signal = bool(
        re.search(r"\d{4}-\d{2}-\d{2}", title)
        or any(
            value in lowered_title
            for value in (
                "technical report",
                "introducing",
                "model",
                "architecture",
                "reasoning",
                "agent",
                "multimodal",
                "world",
                "技术报告",
                "研究报告",
                "模型",
                "架构",
                "推理",
                "智能体",
                "多模态",
                "世界模型",
                "具身",
                "机器人",
            )
        )
    )
    path_signal = any(
        marker in lowered_path
        for marker in (
            "/blog/",
            "/research/",
            "/publication",
            "/pubs/",
            "/paper",
            "/report",
            "/news/",
            "/article/",
            "/articles/",
            "/detail/",
            "/achievement/",
            ".pdf",
        )
    )
    publication_path = any(
        marker in lowered_path
        for marker in ("/publication/", "/publications/", "/pubs/", "/paper/", "/report/", ".pdf")
    )
    blog_detail = bool(re.search(r"/blog/[^/]+/?$", lowered_path))
    structured_detail = bool(
        re.search(
            r"/(?:research|news|article|articles|detail|achievement|pubs)/[^/]+/?$",
            lowered_path,
        )
    )
    return path_signal and (
        title_signal or publication_path or blog_detail or structured_detail
    )


def _generic_index_label(title: str) -> bool:
    return title.casefold().strip() in {
        "research", "blog", "news", "get more", "learn more", "publications",
        "all publications", "view all publications", "research publications",
        "technical reports", "privacy policy", "terms of service",
        "microsoft research blog", "privacy", "terms", "contact us",
    }


def _origin_kind(title: str, url: str) -> str:
    return classify_publication(
        title=title,
        url=url,
        official=True,
    ).origin_kind


def _date_from_text(value: str) -> str:
    match = re.search(r"\b(20\d{2}[-/.]\d{2}[-/.]\d{2})\b", value)
    if match:
        return _normalize_date(match.group(1))
    # Publication cards can contain an explicit day/month/year (e.g. TRI).
    # A conference year or a bare year remains unknown. No locale dependency.
    months = {name: i for i, name in enumerate(("january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"), 1)}
    months.update({name[:3]: number for name, number in list(months.items())})
    names = "|".join(sorted(months, key=len, reverse=True))
    match = re.search(r"\b(\d{1,2})\s+(" + names + r")\s+(20\d{2})\b", value, re.I)
    if match:
        day, month, year = match.groups()
    else:
        match = re.search(r"\b(" + names + r")\s+(\d{1,2}),?\s+(20\d{2})\b", value, re.I)
        if not match:
            return ""
        month, day, year = match.groups()
    try:
        return datetime(int(year), months[month.casefold()], int(day)).date().isoformat()
    except ValueError:
        return ""


def _normalize_date(value: str) -> str:
    match = re.search(r"\b(20\d{2})[-/.](\d{2})[-/.](\d{2})\b", value)
    if not match:
        return value
    return f"{value[:match.start()]}{'-'.join(match.groups())}{value[match.end():]}"


def _parse_date(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(_normalize_date(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def _compact_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _is_pdf_response(response: httpx.Response, url: str) -> bool:
    # Extension and Content-Type are hints. Download pages and proxies often
    # return HTML from .pdf URLs; only a PDF file signature enables PDF parsing.
    return response.content[:1024].lstrip().startswith(b"%PDF-")


def _download_url(url: str) -> str:
    """把 Hugging Face 的 HTML blob 页面改成真实文件下载地址。"""
    parsed = urlparse(url)
    if parsed.hostname == "huggingface.co" and "/blob/" in parsed.path:
        return url.replace("/blob/", "/resolve/", 1)
    return url


def _extract_pdf_document(content: bytes) -> tuple[str, str, list[str]]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(content))
    metadata = reader.metadata
    title = _compact_text(str(getattr(metadata, "title", "") or ""))
    author_text = _compact_text(str(getattr(metadata, "author", "") or ""))
    authors = [
        value.strip()
        for value in re.split(r"\s*(?:;|\band\b)\s*", author_text)
        if value.strip()
    ]
    text_parts: list[str] = []
    text_length = 0
    for page in reader.pages[:100]:
        value = page.extract_text() or ""
        if not value:
            continue
        text_parts.append(value)
        text_length += len(value)
        if text_length >= 80_000:
            break
    return title, _compact_text("\n".join(text_parts))[:80_000], authors
