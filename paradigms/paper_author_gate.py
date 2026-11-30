"""Bounded, model-free selection of papers with work-linked team evidence."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from html import unescape
from types import SimpleNamespace
from urllib.parse import urljoin, urlsplit

import httpx

from database.origin_state import source_signature
from paradigms.authorship import individual_name, parse_authorship_html, source_authorship
from paradigms.models import EvidenceType, ORIGIN_EVIDENCE_TYPES
from paradigms.researcher_identity import normalized_person_name
from sources.publication_dates import arxiv_identifier

POLICY = "paper-author-selection-v2"
OPENALEX_AUTHORSHIP = "verified_openalex_authorship"
AUTHOR_HOLD = "paper_author_hold"
_HEADER_LIMIT = 256 * 1024
_ABSTRACT = re.compile(r'<(?:div|section)\b[^>]*class=["\'][^"\']*\bltx_abstract\b', re.I)
_TITLE = re.compile(r'<title\b[^>]*>([^<]+)</title\s*>', re.I)
_INSTITUTION = re.compile(r"\b(?:university|universit\w+|institute|college|laborator\w+|research|labs?|academ\w+|inc|ltd|nvidia|google|meta|microsoft|openai|anthropic)\b|大学|研究院|研究所|实验室", re.I)
_KEY_ROLE = re.compile(r"首位|第一|共同贡献|核心贡献|通讯|corresponding|equal contribution|lead", re.I)


def _identity(item, graph_proof):
    return hashlib.sha256(json.dumps([
        POLICY, item.fingerprint, item.source_revision or source_signature(item),
        graph_proof,
    ], ensure_ascii=False).encode()).hexdigest()


def _strong_institutions(values):
    cleaned = (re.sub(r"^affiliation:\s*", "", v, flags=re.I).strip() for v in values if isinstance(v, str))
    return [v[:180] for v in cleaned if len(v.split()) <= 18
            and not re.search(r"@|https?://|correspondence|affiliation:", v, re.I)
            and _INSTITUTION.search(v)][:4]


def _names(item):
    return {name for author in item.authors if (name := normalized_person_name(author))}


def _key_author(fact, index):
    return index == 0 or bool(_KEY_ROLE.search(fact.role))


def _proof(name, role, institutions, url, method):
    return {"status": "verified", "provider": method, "source_url": url,
            "author": name, "role": role, "institutions": institutions}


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


def openalex_authorship(item):
    """Use a source-owned receipt, never a generic merge of raw author maps."""
    stored = item.raw.get(OPENALEX_AUTHORSHIP)
    if isinstance(stored, dict):
        work = stored.get("work")
        if (isinstance(work, dict) and _same_work(work, _work_keys(item))
                and re.fullmatch(r"https://openalex\.org/W\d+", str(stored.get("source_url", "")))
                and re.fullmatch(r"https://openalex\.org/A\d+", str(stored.get("author_id", "")))
                and normalized_person_name(stored.get("author", "")) in _names(item)
                and isinstance(stored.get("institutions"), list) and _strong_institutions(stored["institutions"])):
            return stored
        return None
    if item.source != "openalex" or item.raw.get("also_seen_on"):
        return None  # Old folded records have no authoritative author snapshot.
    graph_id = str(item.identifiers.get("openalex", ""))
    if not re.fullmatch(r"(?:https://openalex\.org/)?W\d+", graph_id):
        return None
    ids = item.raw.get("author_openalex_map")
    affiliations = item.raw.get("author_affiliations")
    if not isinstance(ids, dict) or not isinstance(affiliations, dict):
        return None
    for index, fact in enumerate(source_authorship(item)):
        author_id = str(ids.get(fact.name, ""))
        values = affiliations.get(fact.name)
        institutions = _strong_institutions(values) if isinstance(values, list) else []
        if _key_author(fact, index) and institutions and re.fullmatch(r"https://openalex\.org/A\d+", author_id):
            source_url = f"https://openalex.org/{graph_id.rsplit('/', 1)[-1]}"
            return {**_proof(fact.name, fact.role, institutions, source_url, "openalex_work"),
                    "work": _work_keys(item), "author_id": author_id}
    return None


def paper_author_anchor(item):
    """Freeze the canonical source identity before any generic fields get merged."""
    return _work_keys(item), _names(item)


def folded_openalex_authorship(current, incoming, anchor):
    """Only exact, non-conflicting work IDs and an existing byline allow transfer."""
    work, byline = anchor
    if not _same_work(work, _work_keys(incoming)):
        return None
    previous, received = openalex_authorship(current), openalex_authorship(incoming)
    if previous and received and any(previous[key] != received[key] for key in ("author_id", "source_url")):
        return None
    if received and normalized_person_name(received["author"]) in byline:
        return received
    return previous


def _record_proof(item, graph_proof):
    if graph_proof:
        return graph_proof
    doc_url = str(item.raw.get("document_source_url") or "")
    arxiv_id = arxiv_identifier(item)
    html = arxiv_id and re.fullmatch(r"https://arxiv\.org/html/" + re.escape(arxiv_id) + r"(?:v\d+)?/?", doc_url)
    if not html:
        return None
    for index, fact in enumerate(source_authorship(item)):
        institutions = _strong_institutions(fact.affiliations)
        if _key_author(fact, index) and institutions:
            return _proof(fact.name, fact.role, institutions, doc_url, "arxiv_byline")
    return None


def _header_proof(item, header, url):
    title = _TITLE.search(header)
    if not title or normalized_person_name(unescape(title[1])) != normalized_person_name(item.title):
        return {"status": "unverified", "reason": "paper_title_not_aligned"}
    parsed = parse_authorship_html(header)
    names = _names(item)
    for index, author in enumerate(parsed["authors"]):
        role = parsed["author_roles"].get(author, "") or ("署名首位作者" if index == 0 else "共同署名作者")
        if not individual_name(author) or normalized_person_name(author) not in names or not (index == 0 or _KEY_ROLE.search(role)):
            continue
        institutions = _strong_institutions(parsed["author_affiliations"].get(author, ()))
        if institutions:
            return _proof(author, role, institutions, url, "arxiv_byline")
    return {"status": "unverified", "reason": "no_work_linked_key_author_affiliation"}


class PaperAuthorGate:
    def __init__(self, cache=None, *, request_limit=64, concurrency=4, transport=None):
        self.cache, self.transport = cache, transport
        self.request_limit = request_limit
        self.requests = 0
        self._semaphore = asyncio.Semaphore(concurrency)
        self._results = {}
        self._cache_misses = set()
        self._source_receipts = {}

    def reset(self):
        self.requests = 0
        self._results.clear()
        self._cache_misses.clear()
        self._source_receipts.clear()

    def _graph_proof(self, item):
        key = (item.fingerprint, item.source_revision)
        if key in self._source_receipts:
            return self._source_receipts[key]  # Explicit None revokes a withdrawn receipt.
        return openalex_authorship(item)

    def _key(self, item):
        return _identity(item, self._graph_proof(item))

    def result(self, item):
        if item.evidence_type != EvidenceType.PRIMARY_PAPER:
            return {"status": "not_applicable"}
        key = self._key(item)
        if key not in self._results and key not in self._cache_misses:
            cached = self.cache.cache_get(POLICY, key) if self.cache else None
            if isinstance(cached, dict) and cached.get("status") == "verified" and cached.get("author") and cached.get("institutions"):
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

    async def check(self, items, deadline, *, request_limit=None):
        """No HTML, emails, credentials or technical judgments in gate receipts."""
        items = [item for item in items if item.evidence_type == EvidenceType.PRIMARY_PAPER]
        reader = getattr(getattr(self.cache, "store", None), "load_paper_author_receipts", None)
        versioned = {item.fingerprint for item in items if item.source_revision}
        if versioned and callable(reader):
            self._source_receipts.update(reader(versioned))
        pending = {}
        for item in items:
            key = self._key(item)
            if self.result(item)["status"] != "not_executed":
                continue
            if proof := _record_proof(item, self._graph_proof(item)):
                self._save(item, proof)
            else:
                pending.setdefault(key, item)
        if not pending:
            return
        stop = min(deadline, time.monotonic() + 45)
        cap = min(self.request_limit, request_limit) if request_limit is not None else self.request_limit
        async with httpx.AsyncClient(transport=self.transport, follow_redirects=False,
                                    timeout=8, headers={"User-Agent": "AI-Paradigm-Radar/3.4"}) as client:
            async def one(item):
                async with self._semaphore:
                    arxiv_id = arxiv_identifier(item)
                    if not arxiv_id:
                        result = {"status": "unverified", "reason": "no_supported_byline_source"}
                    elif stop <= time.monotonic():
                        result = {"status": "not_executed", "reason": "identity_time_limit"}
                    else:
                        try:
                            result = await asyncio.wait_for(self._visit(client, item, arxiv_id, cap), stop - time.monotonic())
                        except Exception as exc:
                            result = {"status": "unavailable", "reason": type(exc).__name__}
                    self._save(item, result)

            await asyncio.gather(*(one(item) for item in pending.values()))

    async def _visit(self, client, item, arxiv_id, cap):
        supplied = str(item.raw.get("arxiv_id") or "")
        version = supplied if re.fullmatch(re.escape(arxiv_id) + r"v\d+", supplied) else arxiv_id
        url = f"https://arxiv.org/html/{version}"
        for _ in range(2):
            if self.requests >= cap:
                return {"status": "not_executed", "reason": "identity_request_limit"}
            self.requests += 1  # Charge every actual GET, including redirects.
            async with client.stream("GET", url) as response:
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
                async for chunk in response.aiter_bytes(chunk_size=8192):
                    header.extend(chunk[:_HEADER_LIMIT - len(header)])
                    body = header.decode("utf-8", errors="replace")
                    if marker := _ABSTRACT.search(body):
                        return _header_proof(item, body[:marker.start()], url)
                    if len(header) >= _HEADER_LIMIT:
                        break
                break
        # A 200 shell/partial document is not proof of absence.
        return {"status": "unavailable", "reason": "front_matter_not_closed"}
