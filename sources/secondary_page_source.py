"""Read a bounded subset of existing web leads, without another search credit.

Reading a page proves neither independence nor substantive uptake. Synthesis
still has to select its visible index, and the normal actor/route checks apply.
Social platforms remain index-only; no login, browser automation or bypass.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import ipaddress
import json
import re
import socket
from datetime import datetime
from urllib.parse import parse_qsl, urljoin, urlsplit
from types import SimpleNamespace

import httpx

from paradigms.models import ORIGIN_EVIDENCE_TYPES, _canonical_material_url, _evidence_datetime
from paradigms.evidence_association import countable_evidence, support_revision
from paradigms.publication import nonresearch_page_reason
from paradigms.work_identity import article_project_reference, article_team_reference, declared
from sources.document_limits import bounded_document_get
from sources.priority_research_source import _ArticleParser, _StructuredDataParser
from sources.arxiv_document_source import _distributed_text_excerpt
from sources.social_web_search_source import work_reference_reason
from runtime_clock import research_now

SECONDARY_READ_LIMIT = 2
_GITHUB_THREAD = re.compile(
    r"https://github\.com/([A-Za-z0-9-]{1,39})/([A-Za-z0-9_][\w.-]{0,99})/(issues|pull)/([1-9]\d{0,9})")


def _host(url):
    try:
        return (urlsplit(url).hostname or "").removeprefix("www.")
    except ValueError:
        return ""


def _unsupported(url):
    """Reject unsupported transports before spending a slot. DNS is checked again at I/O."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (parts.scheme != "https" or parts.port not in {None, 443} or parts.username is not None
                or not _canonical_material_url(url)):
            return "unsafe_target"
    except ValueError:
        return "unsafe_target"
    if any(host == domain or host.endswith("." + domain) for domain in (
            "x.com", "twitter.com", "reddit.com", "xiaohongshu.com", "linkedin.com", "instagram.com",
            "threads.com", "threads.net", "facebook.com", "youtube.com", "youtu.be", "tiktok.com")):
        return "platform_index_only"
    return ""


def _skip_reason(url, primary):
    """Classify the resource, not the topic. Keep the index even when it cannot be a signed article."""
    if reason := _unsupported(url):
        return reason
    if _GITHUB_THREAD.fullmatch(url):
        return ""  # A different project's issue can be useful even for a GitHub origin.
    host = _host(url)
    path = urlsplit(url).path.casefold()
    if host in primary:
        return "same_publisher"
    if (host in {"arxiv.org", "export.arxiv.org", "alphaxiv.org", "arxivdaily.com",
                 "huggingface.co", "papers.cool", "semanticscholar.org", "openalex.org"}
            and re.match(r"^/(?:[a-z]{2}/)?(?:abs|html|pdf|audio|papers?|arxiv|collections|universities|works?|w\d+)(?:/|$)", path)
            or host in {"arxiv.org", "export.arxiv.org"} and path.startswith("/api/")
            or host == "openreview.net" and path in {"/forum", "/pdf", "/attachment"}
            or host == "scholar.google.com" and path in {"/citations", "/scholar"}
            or host == "news.ycombinator.com" and path == "/item"
            or host == "doi.org"):
        return "bibliographic_index"
    if host == "github.com" and path not in {"/blog", "/news"}:
        return "repository_navigation"
    if path.endswith((".pdf", ".zip", ".mp4", ".mp3", ".png", ".jpg", ".json", ".xml")):
        return "non_article_format"
    return ""


def _page_key(url):
    parts = urlsplit(url)
    # Deduplicate scheduling only. Never rewrite a source or its canonical receipt.
    params = tuple((key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
                   if not key.casefold().startswith("utm_"))
    return parts.hostname, parts.path, params


def page_audit_complete(audit, lead_count):
    """Check a single-work preflight. Skips are explicit, never inferred from absent data."""
    skipped = {"unsafe_target", "platform_index_only", "same_publisher", "bibliographic_index",
               "repository_navigation", "non_article_format", "duplicate_page"}
    read = {"unrelated_body", "future_date", "body_read_not_yet_audited", "verified_work_visibility",
            "work_bound_github_issues", "work_bound_github_pull"}
    if (not isinstance(audit, dict) or not audit.keys() <= skipped | read | {"outside_read_limit"}
            or not all(type(n) is int and n > 0 for n in audit.values())
            or sum(audit.values()) != lead_count):
        return False
    if "outside_read_limit" in audit:
        return sum(audit.get(status, 0) for status in read) == SECONDARY_READ_LIMIT
    return True


def _github_thread(url, thread, payload):
    """Validate the public issue resource behind an indexed issue or PR, never its comments."""
    owner, repo, kind, number = thread.groups()
    endpoint = f"https://api.github.com/repos/{owner}/{repo}"
    def timestamp(key):
        value = payload.get(key)
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value):
            raise ValueError("Missing GitHub UTC timestamp")
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    created = timestamp("created_at")
    modified = timestamp("updated_at")
    actor = payload.get("user") or {}
    if (payload.get("url") != f"{endpoint}/issues/{number}" or payload.get("repository_url") != endpoint
            or payload.get("number") != int(number) or payload.get("html_url") != url
            or ("pull_request" in payload) != (kind == "pull")
            or (kind == "pull" and (payload.get("pull_request") or {}).get("html_url") != url)
            or actor.get("type") != "User" or not actor.get("login")
            or not created <= modified <= research_now()
            or not isinstance(payload.get("body"), str) or not payload["body"].strip()
            or not isinstance(payload.get("title"), str) or not payload["title"].strip()):
        raise ValueError("Missing or conflicting public GitHub thread metadata")
    return dict(url=url, title=payload["title"], text=payload["body"][:6000],
                published_at=created.isoformat(), thread_kind=kind)


async def _public_host(url):
    """Validate every redirect before I/O; credentials and local nets forbidden."""
    if _unsupported(url):
        raise ValueError("Unsafe secondary URL")
    parsed = urlsplit(url)
    addresses = await asyncio.to_thread(socket.getaddrinfo, parsed.hostname, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(row[4][0]).is_global for row in addresses):
        raise ValueError("Secondary host is not public")


def _news_excerpt(text):
    """Do not cut the one paragraph containing the work link out of a report."""
    excerpt = _distributed_text_excerpt(text, limit=6000)
    if len(text) <= 6000:
        return excerpt
    anchor = re.search(r"https://(?:arxiv\.org/(?:abs|pdf)/\d{4}\.\d{4,5}|[a-z0-9-]+\.github\.io/?)", text, re.I)
    if not anchor or anchor[0] in excerpt:
        return excerpt
    context = text[max(0, anchor.start() - 140):anchor.end() + 180]
    return _distributed_text_excerpt(text, limit=5960 - len(context)) + "\n[article link context] " + context


class _NewsParser(_ArticleParser):
    """A crawl time, generic date, modification or sidebar cannot date a report."""
    def __init__(self, url):
        super().__init__(url)
        self.types, self.published = set(), set()
        self._author_link = False
        self._article_authors = set()
        self._article_times = set()
        self._articles = 0

    def handle_starttag(self, tag, attrs):
        if tag == "meta" and any(name == "head" for name, *_ in self._elements):
            values = dict(attrs)
            key = (values.get("property") or values.get("name") or "").casefold()
            content = (values.get("content") or "").strip()
            if key == "og:type":
                self.types.add(content.casefold())
            elif key in {"article:published_time", "datepublished"}:
                self.published.add(content)
        super().handle_starttag(tag, attrs)
        if self._in_article() and not self._excluded():
            values = dict(attrs)
            if tag == "article":
                self._articles += 1
            if tag == "a":
                self._author_link = "author" in (values.get("rel") or "").casefold().split()
            if tag == "time" and values.get("datetime"):
                self._article_times.add(values["datetime"])

    def handle_endtag(self, tag):
        if tag == "a" and self._author_link:
            if self._in_article() and not self._excluded() and self._href:
                self._article_authors.add(" ".join(" ".join(self._link_label).split()))
            self._author_link = False
        super().handle_endtag(tag)

    def reconcile_byline(self, html):
        """Accept an explicit zoned publication only with the same visible byline and time."""
        if (self.types != {"article"} or self._articles != 1 or len(self._article_times) != 1
                or len(self._article_authors) != 1 or len(self.published) > 1
                or {url for label, url in self.links if label == "canonical"} != {self.base_url}):
            return
        schema = _StructuredDataParser()
        schema.feed(html)
        articles = []
        for block in schema.blocks:
            try:
                root = json.loads(block)
            except (ValueError, RecursionError):
                continue
            records = root.get("@graph", [root]) if isinstance(root, dict) else root
            if isinstance(records, list):
                articles.extend(row for row in records if isinstance(row, dict)
                                and row.get("@type") in ("Article", "NewsArticle", "BlogPosting"))
        if len(articles) != 1:
            return
        data = articles[0]
        target = data.get("mainEntityOfPage")
        links = [data.get("url"), target.get("@id") if isinstance(target, dict) else target]
        author = data.get("author")
        if isinstance(author, list) and len(author) == 1:
            author = author[0]
        byline = next(iter(self._article_authors))
        if (not byline or len(byline) > 120 or self.base_url not in links
                or any(link and link != self.base_url for link in links)
                or not self.title or data.get("headline") != self.title
                or not isinstance(author, dict) or author.get("@type") != "Person"
                or author.get("name") != byline
                or any(a != byline and a.casefold() != _host(self.base_url) for a in self.authors)):
            return
        stamp = data.get("datePublished")
        try:
            date = datetime.fromisoformat(stamp)
            visible = datetime.fromisoformat(next(iter(self._article_times)))
            if date.tzinfo is None or visible != date:
                return
            for raw in self.published:
                meta = datetime.fromisoformat(raw)
                # A timezone-free meta field may agree to the second but
                # cannot be the source of a timezone or override a conflict.
                if meta.tzinfo is None:
                    if "T" not in raw or meta.replace(microsecond=0) != date.replace(tzinfo=None, microsecond=0):
                        return
                elif meta != date:
                    return
        except (ValueError, TypeError):
            return
        self._published_metadata = stamp
        self.published = {stamp}
        self.authors = [byline]

    def signed_article(self):
        canonical = {url for label, url in self.links if label == "canonical"}
        if (self.types != {"article"} or canonical != {self.base_url}
                or not self.title or not self.authors or not self._article_parts
                or self.published != {self.published_at}):
            return False
        try:
            return datetime.fromisoformat(self.published_at.replace("Z", "+00:00")).tzinfo is not None
        except ValueError:
            return False


class SecondaryPageReader:
    def __init__(self, *, client_factory=None):
        self.client_factory = client_factory or httpx.AsyncClient
        self._cache = {}
        self._locks = {}
        self._thread_lock = asyncio.Lock()
        self._threads_limited = False

    @staticmethod
    def _ranked_targets(candidate, *, skipped=None):
        """Rank existing leads, not the provider order. Verify again on the body."""
        origins = [i for i in candidate.evidence if i.evidence_type in ORIGIN_EVIDENCE_TYPES
                   and countable_evidence(candidate, i)]
        scope = SimpleNamespace(evidence=origins)
        primary = {_host(i.url) for i in origins}
        aliases = {name for i in origins if (name := declared(i)[1])}
        def priority(item):
            reason = work_reference_reason(scope, " ".join((item.url, item.title, item.summary)))
            published = _evidence_datetime(item.published_at)
            terms = set(re.findall(r"[a-z0-9]+", (item.title + " " + item.url.split("?")[0]).casefold()))
            named = any(name in terms for name in aliases)
            # Search mirrors often copy the title verbatim and crowd out
            # reporting. This priority cannot certify the article itself.
            coverage = any(not item.title.casefold().startswith(o.title.casefold())
                           and article_team_reference(o, item.title, item.summary) for o in origins)
            revisit = item.raw.get("secondary_read_status") == "previously_bound_article"
            # Prefer a stable article path over a parameter-only lookup
            # among otherwise equally well identified headlines.
            opaque = named and "?" in item.url
            return (not revisit, not coverage, reason not in {"stable_work_id", "canonical_work_url",
                    "declared_project_url", "exact_work_title", "release_names"}, not named, opaque, not reason,
                    not (published and published <= research_now()), item.url)
        eligible, ranked, seen = [], [], set()
        for item in candidate.evidence:
            if item.source != "tavily-web" or not item.raw.get("indexed_discovery_only"):
                continue
            if reason := _skip_reason(item.url, primary):
                if skipped is not None:
                    skipped.append((item, reason))
            else:
                eligible.append(item)
        for item in sorted(eligible, key=priority):
            key = _page_key(item.url)
            if key in seen:
                if skipped is not None:
                    skipped.append((item, "duplicate_page"))
                continue
            seen.add(key)
            ranked.append(item)
        if ranked:
            for index, item in enumerate(ranked[1:], 1):
                if _host(item.url) != _host(ranked[0].url) and priority(item)[:3] == priority(ranked[0])[:3]:
                    ranked.insert(1, ranked.pop(index))
                    break
        return ranked

    async def read(self, candidate):
        skipped = []
        targets = self._ranked_targets(candidate, skipped=skipped)
        for item, reason in skipped:
            item.raw["secondary_read_status"] = reason
        for rank, item in enumerate(targets):
            item.raw["secondary_read_status"] = ("not_attempted" if rank < SECONDARY_READ_LIMIT
                                                  else "outside_read_limit")
        attempted, checked, threads = 0, 0, 0
        # The whole optional phase is bounded, not multiplied by backlog size.
        try:
            async with asyncio.timeout(20):
                for item in targets[:SECONDARY_READ_LIMIT]:
                    attempted += 1
                    try:
                        page = await self._page(item.url)
                        date = _evidence_datetime(page["published_at"])
                        if date and date > research_now():
                            item.raw["secondary_read_status"] = "future_date"
                            continue
                        read_text = page["title"] + " " + page["text"]
                        if kind := page.get("thread_kind"):
                            # Different repository/username does not prove independence.
                            # Retain a routing hint only. Never feed this to article
                            # certification, mechanism uptake or publication freshness.
                            from paradigms.work_identity import article_binding
                            bound = any(article_binding(origin, page["title"], page["text"]) in {
                                "release_names", "declared_project_url", "stable_work_id",
                                "canonical_work_url", "exact_work_title"}
                                for origin in candidate.evidence if origin.evidence_type in ORIGIN_EVIDENCE_TYPES
                                and countable_evidence(candidate, origin))
                            if bound:
                                threads += 1
                                item.raw["secondary_read_status"] = "work_bound_github_" + kind
                                item.published_at = page["published_at"]
                            else:
                                item.raw["secondary_read_status"] = "unrelated_body"
                            continue
                        matched = {origin.fingerprint: support_revision(origin)
                            for origin in candidate.evidence
                            if origin.evidence_type in ORIGIN_EVIDENCE_TYPES
                            and countable_evidence(candidate, origin)
                            and (work_reference_reason(SimpleNamespace(evidence=[origin]), read_text)
                                 or article_project_reference(origin, page["title"], page["text"])
                                 or article_team_reference(origin, page["title"], page["text"]))}
                        if not matched:
                            item.raw["secondary_read_status"] = "unrelated_body"
                            continue  # The index's title must not lend false identity.
                        original_hosts = {urlsplit(origin.url).hostname for origin in candidate.evidence
                                          if origin.evidence_type in ORIGIN_EVIDENCE_TYPES}
                        if urlsplit(page["url"]).hostname in original_hosts:
                            item.raw["secondary_read_status"] = "same_publisher"
                            continue  # Same-publisher commentary is not independent.
                        item.raw["index_summary"] = item.summary
                        item.raw["index_title"] = item.title
                        item.summary = page["text"]
                        item.title = page["title"] or item.title
                        item.authors = list(page["authors"])
                        # Unknown page dates stay unknown, never borrow a search
                        # engine crawl/modified date to awaken an old route.
                        item.published_at = page["published_at"]
                        item.source = "read-web-article"
                        item.raw.pop("content_scrubbed", None)
                        item.raw.pop("diffusion_receipt", None)
                        item.raw.update(secondary_read_status="body_read_not_yet_audited", ephemeral_content=True,
                            indexed_discovery_only=False, independence="unverified",
                            relationship="read_secondary_candidate", document_source_url=page["url"],
                            secondary_read_receipt={"version": 1, "url": item.url,
                                "article_verified": page.get("signed_article") is True and page["url"] == item.url,
                                "published_at": item.published_at, "title": page["title"],
                                "byline": list(page["authors"]),
                                "route_key": candidate.key, "origins": matched,
                                "body_sha256": hashlib.sha256(item.summary.encode()).hexdigest()})
                        checked += 1
                    except Exception as exc:
                        # Retain the index object on access/parse/identity failure.
                        # No false technical negative and no raw body in the log.
                        item.raw["secondary_read_status"] = "failed_" + type(exc).__name__
                        continue
        except TimeoutError:
            for item in targets[:attempted]:
                    if item.raw.get("secondary_read_status") == "not_attempted":
                        item.raw["secondary_read_status"] = "time_budget_interrupted"
        if targets or skipped:
            candidate.community_coverage["secondary_pages"] = (
                f"已有网页索引 {len(targets)+len(skipped)} 条，按页面类型或重复地址跳过 {len(skipped)} 条，"
                f"有界读取 {attempted} 条，取得同工作具名正文 {checked} 条；"
                f"另有 {threads} 条 GitHub 议题或 PR 与工作关联，仅供复核，不证明独立承接")

    async def _page(self, url):
        lock = self._locks.setdefault(url, asyncio.Lock())
        async with lock:
            if url in self._cache:
                page = self._cache[url]
                if page is None:
                    raise ValueError("Secondary page previously unavailable")
                return copy.deepcopy(page)
            try:
                page = await self._download(url)
            except Exception:
                # Cache actual failures, never a cancellation from a caller's
                # deadline. A later stage may resume the same free page read.
                self._cache[url] = None
                raise
            self._cache[url] = page
            return copy.deepcopy(page)

    async def _download(self, url):
        current = url
        async with self.client_factory(timeout=8, follow_redirects=False,
                                       headers={"User-Agent": "AI-Paradigm-Radar/4.0"}) as client:
            if thread := _GITHUB_THREAD.fullmatch(url):
                current = f"https://api.github.com/repos/{thread[1]}/{thread[2]}/issues/{thread[4]}"
                async with self._thread_lock:
                    if self._threads_limited:
                        raise GitHubRateLimited()
                    await _public_host(current)
                    response = await bounded_document_get(client, current)
                    if response.status_code == 429 or response.headers.get("x-ratelimit-remaining") == "0":
                        self._threads_limited = True
                        if response.is_error:
                            raise GitHubRateLimited()
                response.raise_for_status()
                page = _github_thread(url, thread, response.json())
                return page
            for _ in range(3):
                await _public_host(current)
                response = await bounded_document_get(client, current)
                if response.is_redirect:
                    current = urljoin(current, response.headers.get("location", ""))
                    continue
                response.raise_for_status()
                if ("html" not in response.headers.get("content-type", "").casefold()
                        or nonresearch_page_reason(current, response.text)
                        or response.headers.get("cf-mitigated", "").casefold() == "challenge"
                        or response.headers.get("x-vercel-mitigated", "").casefold() == "challenge"):
                    raise ValueError("Secondary response is not a readable article")
                parser = _NewsParser(current)
                parser.feed(response.text)
                parser.reconcile_byline(response.text)
                body = parser.text
                text = _news_excerpt(body)
                if len(text) < 200 or not parser.authors:
                    raise ValueError("Secondary article body/byline missing")
                page = {"url": current, "title": parser.title, "text": text,
                        "authors": parser.authors, "published_at": parser.published_at,
                        # A conflicting identifier cannot disappear in
                        # the excerpt and convert a roundup into a match.
                        "signed_article": parser.signed_article() and
                            set(re.findall(r"(?<!\d)\d{4}\.\d{4,5}(?!\d)", body)) <=
                            set(re.findall(r"(?<!\d)\d{4}\.\d{4,5}(?!\d)", text))}
                return page
        raise ValueError("Secondary redirect limit")


class GitHubRateLimited(Exception):
    """Defer further public thread reads in this reader; other domains remain available."""
