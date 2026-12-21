"""用 Tavily 网页搜索发现社区页面与独立技术解读线索。"""

from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import urlparse

import httpx

import config
from database.provider_budget import billing_period
from tavily_protocol import read_account_usage
from paradigms.search_receipts import record_search
from paradigms.models import (
    ORIGIN_EVIDENCE_TYPES,
    EvidenceType,
    ParadigmCandidate,
    TechnicalEvidence,
    _canonical_material_url,
    nonnegative_number,
)

logger = logging.getLogger(__name__)
TAVILY_SEARCH_API = "https://api.tavily.com/search"
SEARCH_IDENTITY_VERSION = 6


class SocialWebSearchClient:
    """搜索公开索引；结果是讨论线索，不是平台全量声量统计。"""

    def __init__(self, max_requests: int | None = None, *, budget_store=None):
        self.max_requests = (
            config.TAVILY_REQUEST_SAFETY_LIMIT
            if max_requests is None
            else max(max_requests, 0)
        )
        self.requests_used = 0
        self._budget_lock = asyncio.Lock()
        self._budget_warning_emitted = False
        self.budget_store = budget_store
        self.monthly_limit = config.TAVILY_MONTHLY_CREDIT_LIMIT
        self._verified_month = ""
        self._usage_failure = ""

    async def search(
        self,
        client: httpx.AsyncClient,
        candidate: ParadigmCandidate,
    ) -> list[TechnicalEvidence]:
        if (
            not config.TAVILY_SOCIAL_SEARCH_ENABLED
            or not config.TAVILY_API_KEY
        ):
            record_search(candidate, "tavily_social_web", "not_configured" if config.TAVILY_SOCIAL_SEARCH_ENABLED else "disabled", reason="no_key" if config.TAVILY_SOCIAL_SEARCH_ENABLED else "disabled_by_config")
            candidate.community_coverage["tavily_social_web"] = (
                "Tavily 已关闭，未执行跨站公开索引搜索"
                if not config.TAVILY_SOCIAL_SEARCH_ENABLED
                else "Tavily 已开启但未配置 Key，社区查询保留待办"
            )
            return []
        title, identifier = _search_identity(candidate)
        if not title:
            record_search(candidate, "tavily_social_web", "failed", reason="missing_search_identity")
            return []
        allowed, reservation, period, reason = await self._reserve_request(client)
        if not allowed:
            record_search(candidate, "tavily_social_web", "not_executed", reason=reason)
            candidate.community_coverage["tavily_social_web"] = (
                f"Tavily 额度检查未通过：{reason}；本候选未执行搜索，不代表零讨论"
            )
            return []
        # Search the actual work, not its model-invented route name or the
        # generic text before a colon. Still one basic request per candidate.
        news = _news_query(candidate, title)
        query = news or _work_query(candidate, title, identifier)
        search_days = max(
            [
                config.SOURCING_LOOKBACK_DAYS,
                *[
                    int(
                        nonnegative_number(
                            item.raw.get("discovery_lookback_days", 0)
                        )
                    )
                    for item in candidate.evidence
                ],
            ]
        )
        request_payload = {
            "query": query,
            "search_depth": "basic",
            "max_results": config.TAVILY_SOCIAL_MAX_RESULTS,
            "topic": "general",
            "time_range": _time_range(search_days),
            "include_answer": False,
            "include_raw_content": False,
            "auto_parameters": False,
            "exact_match": False,
            "include_usage": True,
        }
        domains = config.TAVILY_DISCOVERY_DOMAINS
        if domains:
            request_payload["include_domains"] = domains
        elif any(e.evidence_type == EvidenceType.PRIMARY_PAPER for e in candidate.evidence):
            # Dedicate the one paid search to material beyond the paper index.
            # Mixed platforms (e.g. papers AND original blogs) stay searchable.
            request_payload["exclude_domains"] = ["arxiv.org", "scholar.google.com", "doi.org"]
        payload, confirmed = None, False
        try:
            response = await client.post(
                TAVILY_SEARCH_API,
                headers={"Authorization": f"Bearer {config.TAVILY_API_KEY}", "Content-Type": "application/json"},
                json=request_payload, follow_redirects=False,
            )
            try:
                payload = response.json()
            except ValueError:
                pass
            if response.status_code >= 400:
                record_search(candidate, "tavily_social_web", "failed", reason=f"http_{response.status_code}")
                candidate.community_coverage["tavily_social_web"] = f"已发起 Tavily 搜索，但返回 HTTP {response.status_code}"
            if reservation is not None:
                credits = (payload.get("usage") or {}).get("credits") if isinstance(payload, dict) and isinstance(payload.get("usage"), dict) else None
                if type(credits) is int and credits >= 0:
                    self.budget_store.settle(reservation, credits=credits)
                    confirmed = True
                    if credits > 1:
                        self._usage_failure = "unexpected_credit_cost"
                        raise ValueError("Unexpected Tavily basic search credit cost")
                else:
                    if response.status_code >= 400:
                        return []  # finally keeps the unconfirmed reservation.
                    raise ValueError("Tavily search credit usage is unconfirmed")
        finally:
            if reservation is not None and not confirmed:
                self.budget_store.settle(reservation)
                self._usage_failure = "unconfirmed_request_usage"
        if response.status_code >= 400:
            candidate.community_coverage["tavily_social_web"] = (
                f"已发起 Tavily 搜索，但返回 HTTP {response.status_code}"
            )
            logger.warning("Tavily 社交网页搜索失败: HTTP %s", response.status_code)
            record_search(candidate, "tavily_social_web", "failed", reason=f"http_{response.status_code}")
            return []
        candidate.community_coverage["tavily_social_web"] = (
            "已执行社区与独立技术博客的公开网页索引搜索；结果非平台全量，"
            "未直接读取的页面只作为发现线索"
        )
        if not isinstance(payload, dict) or payload.get("error") or not isinstance(payload.get("results"), list):
            raise ValueError("Invalid Tavily search response")
        results = _parse_results(payload, candidate, title)
        diagnostics = {
            "raw_result_count": len(payload["results"]),
            "retained_result_count": len(results),
            "filtered_result_count": len(payload["results"]) - len(results),
            "request_id": str(payload.get("request_id") or "")[:200],
            "query_kind": f"work_news_pair_v{SEARCH_IDENTITY_VERSION}" if news else f"work_identity_bound_v{SEARCH_IDENTITY_VERSION}",
        }
        usage = payload.get("usage")
        if isinstance(usage, dict) and type(usage.get("credits")) is int and usage["credits"] >= 0:
            diagnostics["confirmed_credits"] = usage["credits"]
        record_search(candidate, "tavily_social_web", "completed", count=len(results), diagnostics=diagnostics)
        return results

    async def _reserve_request(self, client):
        async with self._budget_lock:
            if self.max_requests > 0 and self.requests_used >= self.max_requests:
                if not self._budget_warning_emitted:
                    logger.warning(
                        "Tavily 本轮请求预算已用完 (%s)，其余候选不再消耗 credits",
                        self.max_requests,
                    )
                    self._budget_warning_emitted = True
                return False, None, "", "request_safety_limit"
            period, reservation = billing_period(), None
            if self.monthly_limit > 0:
                if self.budget_store is None:
                    return False, None, period, "durable_budget_store_missing"
                if self._verified_month != period:
                    self._usage_failure = ""
                    self._verified_month = period
                    through = self.budget_store.watermark("tavily", period)
                    try:
                        account_usage = await read_account_usage(client, config.TAVILY_API_KEY)
                        # Never map remote usage to the frozen campaign month.
                        if billing_period() != period:
                            self._verified_month = ""
                            return False, None, period, "billing_period_changed"
                        self.budget_store.observe("tavily", period, account_usage, through=through)
                    except asyncio.CancelledError:
                        self._verified_month = ""
                        raise
                    except httpx.HTTPStatusError as exc:
                        self._usage_failure = f"usage_http_{exc.response.status_code}"
                    except Exception as exc:
                        self._usage_failure = "usage_check_" + type(exc).__name__
                if self._usage_failure:
                    return False, None, period, self._usage_failure
                reservation = self.budget_store.reserve("tavily", period, limit=self.monthly_limit)
                if reservation is None:
                    return False, None, period, "monthly_credit_limit"
            self.requests_used += 1
            return True, reservation, period, ""


def _parse_results(
    payload: dict,
    candidate: ParadigmCandidate,
    work_title: str,
) -> list[TechnicalEvidence]:
    from paradigms.publication import nonresearch_page_reason

    results: list[TechnicalEvidence] = []
    for item in payload.get("results", []):
        if not isinstance(item, dict):
            continue
        url = str(item.get("url", "")).strip()
        if not _canonical_material_url(url):
            continue  # Never checkpoint userinfo, expiring links or malformed URLs.
        platform = _platform_from_url(url) or "web"
        title = str(item.get("title", "")).strip() or f"{platform} 公开讨论"
        summary = str(item.get("content", "")).strip()
        if nonresearch_page_reason(url, title=title):
            continue
        if not _result_is_related(candidate, work_title, f"{title} {summary} {url}"):
            continue
        evidence_type = (
            EvidenceType.COMMUNITY_DISCUSSION
            if platform == "reddit"
            else EvidenceType.SECONDARY_INTERPRETATION
        )
        social_name, profile_url = _public_profile_hint(platform, title, url)
        results.append(
            TechnicalEvidence(
                source=f"tavily-{platform}",
                evidence_type=evidence_type,
                title=title,
                url=url,
                summary=summary[:3000],
                published_at=str(item.get("published_date") or ""),
                metrics={"search_relevance": nonnegative_number(item.get("score", 0))},
                raw={
                    "relationship": (
                        "indexed_secondary_candidate"
                        if platform == "web"
                        else "web_index_exact_work_search"
                    ),
                    "indexed_discovery_only": True,
                    "metrics_unavailable": True,
                    "coverage": "partial_web_index",
                    "ephemeral_content": True,
                    "social_platform": platform,
                    "social_author_name": social_name,
                    "social_profile_url": profile_url,
                    "tavily_request_id": str(payload.get("request_id", "")),
                },
            )
        )
    return results


def _search_identity(candidate: ParadigmCandidate) -> tuple[str, str]:
    for evidence in candidate.evidence:
        if evidence.evidence_type not in ORIGIN_EVIDENCE_TYPES:
            continue
        identifier = evidence.identifiers.get("arxiv") or evidence.identifiers.get(
            "doi", ""
        )
        return evidence.title.strip(), str(identifier).strip()
    return candidate.name.strip(), ""


def _platform_from_url(url: str) -> str:
    host = (urlparse(url).hostname or "").casefold().removeprefix("www.")
    if host in {"x.com", "twitter.com", "mobile.twitter.com"}:
        return "x"
    if host == "reddit.com" or host.endswith(".reddit.com"):
        return "reddit"
    if host == "xiaohongshu.com" or host.endswith(".xiaohongshu.com"):
        return "xiaohongshu"
    return ""


def _public_profile_hint(platform: str, title: str, url: str) -> tuple[str, str]:
    if platform == "x":
        parts = [value for value in urlparse(url).path.split("/") if value]
        handle = parts[0] if parts and parts[0] not in {"i", "search", "home"} else ""
        display_match = re.match(r"\s*([^(@|]+?)\s*(?:\(@?[^)]+\)|\|)", title)
        display_name = display_match.group(1).strip() if display_match else ""
        return display_name, f"https://x.com/{handle}" if handle else ""
    if platform == "xiaohongshu" and "/user/profile/" in url:
        display_name = re.split(r"[-|—]", title, maxsplit=1)[0].strip()
        return display_name, url.split("?", 1)[0]
    return "", ""


def _result_is_related(
    candidate: ParadigmCandidate,
    work_title: str,
    text: str,
) -> bool:
    from paradigms.work_identity import alias_reason
    return bool(work_reference_reason(candidate, text)) or any(
        alias_reason(o, text) == "project_name_lead" for o in candidate.evidence
        if o.evidence_type in ORIGIN_EVIDENCE_TYPES)


_GENERIC_TITLE_WORDS = frozenset({"a", "an", "the", "and", "or", "for", "of", "to", "in", "on",
    "with", "from", "using", "use", "how", "new", "towards", "toward", "model", "models",
    "language", "large", "learning", "framework", "system", "systems", "ai", "llm", "llms"})


def work_reference_reason(candidate, text):
    """Bind index leads to a real origin; never two generic route keywords.

    This is discovery relevance, NOT a substantive/independent uptake receipt.
    It can also screen legacy cached leads without rewriting their originals.
    """
    folded, normalized = text.casefold(), _normalize(text)
    for origin in candidate.evidence:
        if origin.evidence_type not in ORIGIN_EVIDENCE_TYPES:
            continue
        title = _normalize(origin.title)
        title_words = re.findall(r"[^\W_]+", origin.title, re.UNICODE)
        exact_title = r"(?<!\w)" + r"[\W_]*".join(re.escape(word) for word in title_words) + r"(?!\w)"
        if len(title) >= 16 and title_words and re.search(exact_title, text, re.I):
            return "exact_work_title"
        if origin.url and re.search(re.escape(origin.url.rstrip("/"))
                + r'''/?(?=$|[\s?#<>()\[\]{}"']|\.(?=\s|$))''', text, re.I):
            return "canonical_work_url"
        for key, value in origin.identifiers.items():
            value = str(value)
            if key == "arxiv":
                value = re.sub(r"v\d+$", "", value)
                if re.search(r"(?<![\w.])" + re.escape(value) + r"(?:v\d+)?(?![\w.])", text, re.I):
                    return "stable_work_id"
            elif key in {"doi", "openreview"} and len(value) >= 6 and re.search(
                    r"(?<![\w])" + re.escape(value) + r"(?![\w])", text, re.I):
                return "stable_work_id"
        terms = {token.casefold() for token in re.findall(r"[A-Za-z][A-Za-z0-9-]{2,}", origin.title)
                 if token.casefold() not in _GENERIC_TITLE_WORDS}
        # Require the real author's full name AND at least two discriminating
        # title terms. An author match by itself is still not work identity.
        if (sum(bool(re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", folded)) for term in terms) >= 2
                and any(len(_normalize(name)) >= 8 and _normalize(name) in normalized
                        for name in origin.authors)):
            return "author_and_work_terms"
        from paradigms.work_identity import alias_reason, release_reference
        if release_reference(origin, text):
            return "release_names"
        if (reason := alias_reason(origin, text)) == "declared_project_url":
            return reason
    return ""


def _news_query(candidate, title):
    """One supplementary search, not a second purchase. Avoid mirror-only terms."""
    from collections import Counter
    from runtime_clock import research_now, research_days
    from datetime import timedelta
    from paradigms.work_identity import declared, named_components
    for origin in candidate.evidence:
        if origin.evidence_type != EvidenceType.PRIMARY_PAPER or origin.title != title:
            continue
        pages, name = declared(origin)
        if name and "https://" + name + ".github.io" in pages:
            return f'"{title[:len(name)]}" "{name}.github.io" news'
        coined, components = named_components(origin)
        repeated = [token for token, count in Counter(components).items() if count >= 2]
        if len(repeated) == 1 and coined in origin.summary:
            now = research_now()
            year = str(now.year) + " " if (now - timedelta(days=research_days())).year == now.year else ""
            return f'"{coined}" "{repeated[0]}" {year}news'
    return ""


def _work_query(candidate, title, identifier):
    from paradigms.work_identity import declared
    for item in candidate.evidence:
        if item.evidence_type in ORIGIN_EVIDENCE_TYPES and item.title == title:
            pages, name = declared(item)
            if name:
                return _clean_query(f"{name} {identifier} {pages[0]}")
    if identifier:
        return _clean_query(f"{identifier} {title[:160]}")
    origin = next((item for item in candidate.evidence if item.evidence_type in ORIGIN_EVIDENCE_TYPES), None)
    author = origin.authors[0] if origin and origin.authors else ""
    # Full descriptive title retains identity for essays whose short prefix is
    # generic (e.g. "Decision Models:"). No provider-specific OR assumptions.
    return _clean_query(f"{title} {author}")


def _time_range(days: int) -> str:
    if days <= 1:
        return "day"
    if days <= 7:
        return "week"
    if days <= 31:
        return "month"
    return "year"


def _clean_query(value: str) -> str:
    return re.sub(r'["\r\n]+', " ", value).strip()[:300]


def _normalize(value: str) -> str:
    return "".join(character for character in value.casefold() if character.isalnum())
