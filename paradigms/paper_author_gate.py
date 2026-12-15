"""Bounded, model-free selection of papers with work-linked team evidence."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections import deque
from html import unescape
from html.parser import HTMLParser
from types import SimpleNamespace
from urllib.parse import urljoin, urlsplit

import httpx

from database.origin_state import source_signature
from paradigms.authorship import FRONT_END, numbered_byline, individual_name, parse_authorship_html, source_authorship
from paradigms.models import EvidenceType, ORIGIN_EVIDENCE_TYPES
from paradigms.reputation import normalize_entity_name
from paradigms.researcher_identity import normalized_person_name
from research_watchlist import (OFFICIAL_GITHUB_ORGANIZATIONS, ORGANIZATIONS,
                               PAPER_AUTHOR_INSTITUTION_ALIASES, PAPER_TEAM_REPOSITORY_OWNERS)
from sources.publication_dates import arxiv_identifier
from sources.request_policy import retry_after_seconds

POLICY = "paper-author-selection-v3"
OPENALEX_AUTHORSHIP = "verified_openalex_authorship"
AUTHOR_HOLD = "paper_author_hold"
KEY_AUTHOR = "key_author"
KNOWN_TEAM_MEMBER = "known_team_member"
VERIFIED_COLLECTIVE = "verified_collective"
_TEAM_OWNERS = {login.casefold(): name for login, name in {
    **{entry["login"]: entry["login"] for entry in OFFICIAL_GITHUB_ORGANIZATIONS},
    **PAPER_TEAM_REPOSITORY_OWNERS,
}.items()}
_HEADER_LIMIT = 256 * 1024
_ABSTRACT = FRONT_END
_TITLE = re.compile(r'<title\b[^>]*>([^<]+)</title\s*>', re.I)
_INSTITUTION = re.compile(r"\b(?:university|universit\w+|institute|college|laborator\w+|research|labs?|academ\w+|inc|ltd|nvidia|google|meta|microsoft|openai|anthropic)\b|大学|研究院|研究所|实验室", re.I)
_KEY_ROLE = re.compile(r"首位|第一|共同贡献|核心贡献|通讯|corresponding|equal contribution|lead", re.I)
_KNOWN_INSTITUTIONS = frozenset(
    normalize_entity_name(name) for name in (
        *PAPER_AUTHOR_INSTITUTION_ALIASES, *(org["name"] for org in ORGANIZATIONS)
    )
)


def _identity(item, graph_proof):
    return hashlib.sha256(json.dumps([
        POLICY, item.fingerprint, item.source_revision or source_signature(item),
        graph_proof,
    ], ensure_ascii=False).encode()).hexdigest()


def _affiliation_fields(values):
    cleaned = (re.sub(r"^affiliation:\s*", "", v, flags=re.I).strip() for v in values if isinstance(v, str))
    return [v for v in cleaned if 0 < len(v) <= 180 and len(v.split()) <= 18
            and not re.search(r"@|https?://|correspondence|affiliation:", v, re.I)]


def _known_institutions(fields):
    # Only match a whole institution field or delimiter-separated component.
    # A brand inside longer prose, a domain, or a global publisher is not evidence.
    return [v for v in fields if any(
        normalize_entity_name(part) in _KNOWN_INSTITUTIONS
        for part in (v, *re.split(r"[,，;；]", v))
    )]


def _names(item):
    return {name for author in item.authors if (name := normalized_person_name(author))}


def _key_author(fact, index):
    return index == 0 or bool(_KEY_ROLE.search(fact.role))


def _proof(name, role, affiliations, url, method, *, key_author, allow_partial=True):
    fields = _affiliation_fields(affiliations)
    known = _known_institutions(fields) if allow_partial else []
    key_institutions = [v for v in fields if _INSTITUTION.search(v) or v in known]
    if key_author and key_institutions:
        basis, institutions = KEY_AUTHOR, key_institutions
    elif known:
        basis, institutions = KNOWN_TEAM_MEMBER, known
    else:
        return None
    return {"status": "verified", "provider": method, "source_url": url,
            "author": name, "role": role, "institutions": institutions[:4], "basis": basis}


def _preferred_proof(proofs):
    partial = None
    for proof in proofs:
        if proof and proof["basis"] == KEY_AUTHOR:
            return proof
        if proof and partial is None:
            partial = proof
    return partial


def _work_keys(item):
    doi = str(item.identifiers.get("doi") or "").strip().casefold().removeprefix("https://doi.org/")
    arxiv_ids = {value for identifiers, url in (({"arxiv": item.identifiers.get("arxiv")}, ""),
                 ({"doi": doi}, ""), ({}, item.url))
                 if (value := arxiv_identifier(SimpleNamespace(identifiers=identifiers, url=url)))}
    if len(arxiv_ids) > 1:
        return {}  # Collided root URL and imported identifiers are not a match.
    return {key: value for key, value in {"arxiv": next(iter(arxiv_ids), ""), "doi": doi}.items() if value}


def _same_work(left, right):
    common = left.keys() & right.keys()
    return bool(common) and all(left[key] == right[key] for key in common)


def _native_openalex_work_url(item):
    if item.source != "openalex" or item.raw.get("also_seen_on"):
        return ""  # A folded record's generic author maps are not source-owned.
    graph_id = str(item.identifiers.get("openalex", ""))
    if re.fullmatch(r"(?:https://openalex\.org/)?W\d+", graph_id):
        return f"https://openalex.org/{graph_id.rsplit('/', 1)[-1]}"
    return ""


def openalex_authorship(item, *, allowed_names=None):
    """Use a source-owned receipt, never a generic merge of raw author maps."""
    stored = item.raw.get(OPENALEX_AUTHORSHIP)
    if isinstance(stored, dict):
        work = stored.get("work")
        name = normalized_person_name(stored.get("author", ""))
        values = stored.get("institutions")
        fields = _affiliation_fields(values) if isinstance(values, list) else []
        basis = stored.get("basis", KEY_AUTHOR)  # Legacy source-owned receipts were key author only.
        if (stored.get("status") == "verified" and stored.get("provider") == "openalex_work"
                and isinstance(work, dict) and _same_work(work, _work_keys(item))
                and re.fullmatch(r"https://openalex\.org/W\d+", str(stored.get("source_url", "")))
                and re.fullmatch(r"https://openalex\.org/A\d+", str(stored.get("author_id", "")))
                and name in _names(item) and (allowed_names is None or name in allowed_names)
                and (basis == KEY_AUTHOR and any(_INSTITUTION.search(v) for v in fields)
                     or basis in (KEY_AUTHOR, KNOWN_TEAM_MEMBER) and _known_institutions(fields))):
            return {**stored, "basis": basis}
        return None
    source_url = _native_openalex_work_url(item)
    if not source_url:
        return None
    ids = item.raw.get("author_openalex_map")
    affiliations = item.raw.get("author_affiliations")
    if not isinstance(ids, dict) or not isinstance(affiliations, dict):
        return None
    work = _work_keys(item)

    def proofs():
        for index, fact in enumerate(source_authorship(item)):
            if allowed_names is not None and normalized_person_name(fact.name) not in allowed_names:
                continue
            author_id = str(ids.get(fact.name, ""))
            values = affiliations.get(fact.name)
            if isinstance(values, list) and re.fullmatch(r"https://openalex\.org/A\d+", author_id):
                proof = _proof(fact.name, fact.role, values, source_url, "openalex_work", key_author=_key_author(fact, index))
                if proof:
                    yield {**proof, "work": work, "author_id": author_id}

    return _preferred_proof(proofs())


def paper_author_anchor(item):
    """Freeze the canonical source identity before any generic fields get merged."""
    return _work_keys(item), _names(item)


def folded_openalex_authorship(current, incoming, anchor, *, merged_url, merged_ids):
    """Only exact, non-conflicting work IDs and an existing byline allow transfer."""
    work, byline = anchor
    previous = openalex_authorship(current, allowed_names=byline)
    if not _same_work(work, _work_keys(incoming)):
        # No authority to add or withdraw an authorship receipt. Preserve an
        # already-validated one only if the generic fold keeps its work intact.
        old_canonical = current.raw.get("canonical_source_url")
        new_canonical = incoming.raw.get("canonical_source_url", old_canonical)
        if (previous and merged_url == current.url
                and (new_canonical or merged_url) == (old_canonical or current.url)
                and _work_keys(SimpleNamespace(url=merged_url, identifiers=merged_ids)) == _work_keys(current)
                and merged_ids.get("openalex") == current.identifiers.get("openalex")):
            return previous
        return None
    received = openalex_authorship(incoming, allowed_names=byline)
    if previous and received and (
        previous["source_url"] != received["source_url"]
        or (normalized_person_name(previous["author"]) == normalized_person_name(received["author"])
            and previous["author_id"] != received["author_id"])
    ):
        return None
    if previous and _native_openalex_work_url(incoming) == previous["source_url"]:
        # A new observation of the very same original record supersedes
        # its old receipt, including a correction that leaves no proof.
        return received
    return _preferred_proof((received, previous))


def _record_proof(item, graph_proof):
    if graph_proof:
        return graph_proof
    doc_url = str(item.raw.get("document_source_url") or "")
    arxiv_id = arxiv_identifier(item)
    html = arxiv_id and re.fullmatch(r"https://arxiv\.org/html/" + re.escape(arxiv_id) + r"(?:v\d+)?/?", doc_url)
    if not html:
        return None
    # Old hydrated records may contain author maps from a generic merge.
    # Keep the legacy key-author path; only a source-owned receipt or a fresh,
    # explicitly mapped byline can supply the new partial proof.
    for index, fact in enumerate(source_authorship(item)):
        if proof := _proof(fact.name, fact.role, fact.affiliations, doc_url, "arxiv_byline",
                           key_author=_key_author(fact, index), allow_partial=False):
            return proof
    return None


def _header_proof(item, header, url):
    title = _TITLE.search(header)
    aligned = title and normalized_person_name(unescape(title[1])) == normalized_person_name(item.title)
    parsed = parse_authorship_html(header, require_individual_affiliation=True) if aligned else None
    if not parsed or not parsed["authors"]:
        parsed = numbered_byline(header, expected_title=item.title) or parsed
    if not parsed:
        return {"status": "unverified", "reason": "paper_title_not_aligned"}
    names = _names(item)
    # A hydrated collective header can hide the pre-hydration author list.
    # Extra names may match only a fresh explicit author/affiliation pair;
    # never transfer their ordering or affiliations from a generic merge.
    original = item.raw.get("all_authors")
    if isinstance(original, list):
        names.update(normalized_person_name(name) for name in original
                     if isinstance(name, str) and individual_name(name))
    first = normalized_person_name(item.authors[0]) if item.authors else ""

    def proofs():
        for author in parsed["authors"]:
            name = normalized_person_name(author)
            if not individual_name(author) or name not in names:
                continue
            role = parsed["author_roles"].get(author, "") or ("署名首位作者" if name == first else "共同署名作者")
            yield _proof(author, role, parsed["author_affiliations"].get(author, ()), url, "arxiv_byline",
                         key_author=bool(_KEY_ROLE.search(role)))

    return _preferred_proof(proofs()) or {"status": "unverified", "reason": "no_work_linked_author_affiliation"}


class _ProjectLinks(HTMLParser):
    """Read only the front matter, never citations, examples or body links."""

    def __init__(self):
        super().__init__()
        self.links = []
        self.closed = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {"section", "h2", "nav", "footer"} or "ltx_section" in (attrs.get("class") or "").split():
            self.closed = True
        if not self.closed and tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])


def _collective_project(item, header, front):
    """A title-matched byline and repository are leads, not a positive receipt."""
    names = parse_authorship_html(header, require_individual_affiliation=True)["authors"]
    teams = [name for name in names if re.search(r"\b(team|consortium|collaboration|group)$|团队|研究组", name, re.I)]
    if not teams:
        return None
    links = _ProjectLinks()
    links.feed(front)
    for link in links.links:
        match = re.fullmatch(r"https://github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9][A-Za-z0-9_.-]{2,99})/?", link)
        if not match:
            continue
        login, repo = match.groups()
        org = _TEAM_OWNERS.get(login.casefold())
        if not org or not re.search(r"(?<!\w)" + re.escape(normalize_entity_name(repo)) + r"(?!\w)",
                                    normalize_entity_name(item.title)):
            continue
        for team in teams:
            if normalize_entity_name(team).startswith(normalize_entity_name(org) + " "):
                return team, login, repo, org
    return None


IDENTITY_BASE = 48
DEPENDENCY_RESERVE = 16


class PaperAuthorGate:
    def __init__(self, cache=None, *, request_limit=None, concurrency=4, transport=None,
                 allow_team_repository=True):
        self.cache, self.transport = cache, transport
        self.allow_team_repository = allow_team_repository
        self._fixed_limit = request_limit
        self._cooldowns = {}
        self.request_limit = IDENTITY_BASE + DEPENDENCY_RESERVE if request_limit is None else request_limit
        self.requests = 0
        self._concurrency = max(1, concurrency)
        self._dispatch_lock = asyncio.Lock()
        self._reserved = 0
        self._results = {}
        self._cache_misses = set()
        self._source_receipts = {}

    def reset(self):
        self._cooldowns.clear()
        if self._fixed_limit is None:
            self.request_limit = IDENTITY_BASE + DEPENDENCY_RESERVE
        self.requests = 0
        self._results.clear()
        self._cache_misses.clear()
        self._source_receipts.clear()

    def _graph_proof(self, item):
        key = (item.fingerprint, item.source_revision)
        if key in self._source_receipts:
            return self._source_receipts[key]  # Explicit None revokes a withdrawn receipt.
        try:
            return openalex_authorship(item)
        except (TypeError, ValueError, AttributeError):
            return None  # Malformed source metadata cannot supply a positive proof.

    def _key(self, item):
        return _identity(item, self._graph_proof(item))

    def result(self, item, *, prefetched=None):
        if item.evidence_type in ORIGIN_EVIDENCE_TYPES and item.evidence_type != EvidenceType.PRIMARY_PAPER:
            from .work_identity import publisher_proof
            return publisher_proof(item) or {"status": "unverified", "reason": "no_bound_publisher_or_byline"}
        if item.evidence_type != EvidenceType.PRIMARY_PAPER:
            return {"status": "not_applicable"}
        key = self._key(item)
        if key not in self._results and key not in self._cache_misses:
            cached = (prefetched.get(key) if prefetched is not None else
                      self.cache.cache_get(POLICY, key) if self.cache else None)
            if (isinstance(cached, dict) and cached.get("status") == "verified" and cached.get("institutions")
                    and (cached.get("author") or (cached.get("basis") == VERIFIED_COLLECTIVE
                         and cached.get("team") and cached.get("repository")))):
                self._results[key] = cached
            else:
                self._cache_misses.add(key)
        return self._results.get(key, {"status": "not_executed", "reason": "identity_not_checked"})

    def admits(self, item):
        return self.result(item)["status"] in {"not_applicable", "verified"}

    @staticmethod
    def review_inputs(candidate):
        # A technical exclusion is not a new identity task. Only papers held
        # by this gate, rather than by the model, can be reactivated here.
        return [*candidate.evidence, *(item for item in candidate.excluded_evidence if item.raw.get(AUTHOR_HOLD))]

    def model_inputs(self, candidate):
        return [item for item in self.review_inputs(candidate) if self.admits(item)]

    def route_ready(self, candidate):
        return any(item.evidence_type in ORIGIN_EVIDENCE_TYPES for item in self.model_inputs(candidate))

    def project(self, candidate):
        """Keep every durable input/version while restricting the model view."""
        active, held = [], []
        excluded = [item for item in candidate.excluded_evidence if not item.raw.get(AUTHOR_HOLD)]
        for item in self.review_inputs(candidate):
            if self.admits(item):
                item.raw.pop(AUTHOR_HOLD, None)
                active.append(item)
            else:
                result = self.result(item)
                item.raw[AUTHOR_HOLD] = {"status": result["status"], "reason": result.get("reason", "")}
                held.append(item)
        candidate.evidence, candidate.excluded_evidence = active, [*excluded, *held]

    def _save(self, item, result):
        key = self._key(item)
        self._results[key] = result
        if result["status"] == "verified" and self.cache:
            self.cache.cache_save(POLICY, key, result)

    async def check(self, items, deadline, *, request_limit=None, identity_plan=None):
        """No HTML, emails, credentials or technical judgments in gate receipts."""
        async with self._dispatch_lock:
            await self._check(items, deadline, request_limit=request_limit, identity_plan=identity_plan)

    async def _check(self, items, deadline, *, request_limit, identity_plan):
        items = [item for item in items if item.evidence_type == EvidenceType.PRIMARY_PAPER]
        reader = getattr(getattr(self.cache, "store", None), "load_paper_author_receipts", None)
        versioned = {item.fingerprint for item in items if item.source_revision}
        if versioned and callable(reader):
            self._source_receipts.update(reader(versioned))
        bulk = getattr(self.cache, "cache_get_many", None)
        prefetched = bulk(POLICY, [self._key(i) for i in items]) if callable(bulk) else None
        pending = {}
        for item in items:
            key = self._key(item)
            prior = self.result(item, prefetched=prefetched)
            # No retry loop. A later, independent visit can recheck only
            # once the affected provider's cooldown has elapsed.
            reason = prior.get("reason")
            if reason in {"team_readme_http_429", "team_readme_rate_limited"}:
                if self._cooling("raw.githubusercontent.com"):
                    continue
            elif reason == "http_429":
                if self._cooling("arxiv.org"):
                    continue
            elif prior["status"] != "not_executed":
                continue
            if proof := _record_proof(item, self._graph_proof(item)):
                self._save(item, proof)
            elif not arxiv_identifier(item):
                self._save(item, {"status": "unverified", "reason": "no_supported_byline_source"})
            else:
                pending.setdefault(key, item)
        if identity_plan is not None:
            # Plan only misses that could actually be served. A graph/cache
            # hit or an unsupported locator must not crowd out another work.
            possible = list(pending.values())
            plan = identity_plan(possible)
            planned = {i.fingerprint for i in plan}
            for item in possible:
                if item.fingerprint not in planned:
                    self._save(item, {"status": "not_executed", "reason": "identity_request_limit"})
            pending = {i.fingerprint: i for i in plan}
            selection_limit = max(IDENTITY_BASE, len(plan))
            request_limit = selection_limit if request_limit is None else min(selection_limit, request_limit)
            if self._fixed_limit is None:
                self.request_limit = max(self.request_limit, request_limit + DEPENDENCY_RESERVE)
        if not pending:
            return
        stop = min(deadline, time.monotonic() + 45)
        cap = min(self.request_limit, request_limit) if request_limit is not None else self.request_limit
        async with httpx.AsyncClient(transport=self.transport, follow_redirects=False,
                                    timeout=8, headers={"User-Agent": "AI-Paradigm-Radar/3.4"}) as client:
            await self._dispatch(client, deque(pending.values()), stop, cap)

    def _cooling(self, host):
        return time.monotonic() < self._cooldowns.get(host, 0)

    def _observe_limit(self, response):
        if response.status_code == 429:
            host = response.request.url.host
            delay = retry_after_seconds(response.headers.get("Retry-After"))
            # Don't sleep through the research budget or shorten Retry-After.
            until = time.monotonic() + (60 if delay is None else max(1, delay))
            self._cooldowns[host] = max(until, self._cooldowns.get(host, 0))

    async def _dispatch(self, client, queue, stop, cap):
        """Commit each free window in agenda order, before any response runs.

        asyncio.wait_for can run an immediately-ready request inline or in a
        separate task. Neither timing nor redirects may revoke a peer's slot.
        """
        active = set()

        async def one(item):
            self._reserved -= 1
            remaining = stop - time.monotonic()
            if remaining <= 0:
                result = {"status": "not_executed", "reason": "identity_time_limit"}
            else:
                try:
                    async with asyncio.timeout(remaining):
                        result = await self._visit(client, item, arxiv_identifier(item), cap)
                except Exception as exc:
                    result = {"status": "unavailable", "reason": type(exc).__name__}
            self._save(item, result)

        try:
            while queue or active:
                while queue and len(active) < self._concurrency:
                    if self._cooling("arxiv.org"):
                        reason = "identity_rate_limited"
                    elif time.monotonic() >= stop:
                        reason = "identity_time_limit"
                    elif self.requests + self._reserved >= cap:
                        reason = "identity_request_limit"
                    else:
                        self._reserved += 1
                        active.add(asyncio.create_task(one(queue.popleft())))
                        continue
                    while queue:
                        self._save(queue.popleft(), {"status": "not_executed", "reason": reason})
                if active:
                    done, _ = await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()  # Never swallow a checkpoint failure.
                    active.difference_update(done)
        finally:
            for task in active:
                task.cancel()
            if active:
                await asyncio.gather(*active, return_exceptions=True)
            self._reserved = 0

    async def _visit(self, client, item, arxiv_id, cap):
        supplied = str(item.raw.get("arxiv_id") or "")
        version = supplied if re.fullmatch(re.escape(arxiv_id) + r"v\d+", supplied) else arxiv_id
        url = f"https://arxiv.org/html/{version}"
        for hop in range(2):
            if hop and self._cooling("arxiv.org"):
                return {"status": "not_executed", "reason": "identity_rate_limited"}
            if self.requests + self._reserved >= cap:
                return {"status": "not_executed", "reason": "identity_request_limit"}
            self.requests += 1  # Charge every actual GET, including redirects.
            async with client.stream("GET", url) as response:
                self._observe_limit(response)
                if response.is_redirect:
                    next_url = urljoin(url, response.headers.get("location", ""))
                    target = urlsplit(next_url)
                    if (target.scheme != "https" or target.netloc != "arxiv.org" or target.query or target.fragment
                            or not re.fullmatch(r"/html/" + re.escape(version) + (r"(?:v\d+)?" if version == arxiv_id else "") + "/?", target.path)
                            or next_url == url):
                        return {"status": "unavailable", "reason": "arxiv_redirect_not_aligned"}
                    url = next_url
                    continue
                if response.status_code in {401, 403, 429} or response.headers.get("cf-mitigated") == "challenge":
                    return {"status": "unavailable", "reason": f"http_{response.status_code}"}
                if response.status_code in {404, 410}:
                    return {"status": "unverified", "reason": "arxiv_html_not_available"}
                response.raise_for_status()
                header = bytearray()
                fallback = None
                async for chunk in response.aiter_bytes(chunk_size=8192):
                    header.extend(chunk[:_HEADER_LIMIT - len(header)])
                    body = header.decode("utf-8", errors="replace")
                    if marker := _ABSTRACT.search(body):
                        if fallback is None:
                            fallback = _header_proof(item, body[:marker.start()], url)
                            if (not self.allow_team_repository
                                    or fallback.get("reason") != "no_work_linked_author_affiliation"
                                    or not re.search(r"\b(team|consortium|collaboration|group)\b|团队|研究组",
                                                     body[:marker.start()], re.I)):
                                return fallback
                        # Project links often follow the abstract. Never parse
                        # post-abstract names or institutions as byline facts.
                        if "<h2" in body[marker.end():] or "<section" in body[marker.end():]:
                            break
                    if len(header) >= _HEADER_LIMIT:
                        break
                if fallback is not None:
                    project = _collective_project(item, body[:marker.start()], body[marker.end():])
                    if project:
                        return await self._confirm_team(client, project, url, arxiv_id, cap)
                    return fallback
                break
        # A 200 shell/partial document is not proof of absence.
        return {"status": "unavailable", "reason": "front_matter_not_closed"}

    async def _confirm_team(self, client, project, url, arxiv_id, cap):
        team, login, repo, org = project
        if self._cooling("raw.githubusercontent.com"):
            return {"status": "not_executed", "reason": "team_readme_rate_limited"}
        if self.requests + self._reserved >= cap:
            return {"status": "not_executed", "reason": "identity_request_limit"}
        self.requests += 1
        endpoint = f"https://raw.githubusercontent.com/{login}/{repo}/main/README.md"
        async with client.stream("GET", endpoint) as response:
            self._observe_limit(response)
            if response.status_code != 200:
                return {"status": "unavailable", "reason": f"team_readme_http_{response.status_code}"}
            data = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=8192):
                data.extend(chunk)
                if len(data) >= 32768:
                    break
        intro = data.decode("utf-8", errors="replace")
        intro = re.split(r"(?im)^#{1,4}\s+(?:references|related work|acknowledg|citation)", intro)[0]
        # Require the official repo to identify this work as its own paper,
        # not simply mention the ID or cite a related paper.
        target = r"https://arxiv\.org/(?:abs|pdf)/" + re.escape(arxiv_id) + r"(?:v\d+)?(?:\.pdf)?"
        label = r"(?:paper|technical report|arxiv|report|论文|技术报告)"
        if not re.search(rf"""(?i)(?:\[\s*{label}\s*\]\({target}\)|<a\s+href=["']{target}["'][^>]*>\s*(?:<b>)?\s*{label}\s*(?:</b>)?\s*</a>)""", intro):
            return {"status": "unverified", "reason": "team_work_not_confirmed"}
        return {"status": "verified", "provider": "arxiv_official_repository",
                "source_url": url, "repository": f"https://github.com/{login}/{repo}",
                "team": team, "institutions": [org], "basis": VERIFIED_COLLECTIVE}
