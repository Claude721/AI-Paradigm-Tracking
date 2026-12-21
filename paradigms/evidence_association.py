"""Work identity, not topical similarity, authorizes factual support.

Discovery may keep broad leads. They must never lend a different work's
publisher, repository adoption or implementation identity to this route.
"""
from __future__ import annotations

import re
import hashlib
import json
from functools import lru_cache
from urllib.parse import urlparse

from .models import ORIGIN_EVIDENCE_TYPES, EvidenceType

VERSION = 2
WORK_ID_KEYS = frozenset({"arxiv", "doi", "openreview"})


def _normal(value):
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", str(value).casefold())


def _ids(evidence):
    return _work_ids(evidence.identifiers)


def _work_ids(identifiers):
    return {(key, re.sub(r"v\d+$", "", str(value).casefold()) if key == "arxiv" else str(value).casefold() if key == "doi" else str(value))
            for key, value in identifiers.items() if key in WORK_ID_KEYS and value}


@lru_cache(maxsize=2048)
def _title_reference(title):
    if len(_normal(title)) < 20:
        return None
    words = re.findall(r"[^\W_]+", title, re.UNICODE)
    return re.compile(r"(?<!\w)" + r"[\W_]*".join(map(re.escape, words)) + r"(?!\w)", re.I)


def repository_catalog(text):
    """Self-described indexes can point to papers, not transfer adoption to them."""
    intro = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text[:3000]))
    return bool(re.search(
        r"\b(?:curated list of|collection of papers|awesome list|daily papers|reading list|paper list)\b"
        r"|\b(?:repository|repo|page)\s+(?:brings together|collects|aggregates|lists|is a collection of)"
        r"\s+(?:our |the |selected |research )*(?:papers|technical reports|publications)\b"
        r"|(?:本仓库|此仓库|本项目)(?:用于)?(?:汇总|收集|整理).{0,20}(?:论文|技术报告)", intro, re.I))


def declared_code_interest(origin, item):
    """A paper and the measured project must name each other. No owner or uptake inference."""
    from .models import _evidence_datetime
    from .paper_author_gate import _work_keys
    from .work_identity import declared
    from runtime_clock import research_now

    if (origin.evidence_type != EvidenceType.PRIMARY_PAPER or origin.source != "arxiv"
            or item.source != "github" or item.evidence_type != EvidenceType.IMPLEMENTATION
            or item.raw.get("relationship") != "name_and_mechanism_match"
            or item.raw.get("independence") != "unverified" or item.raw.get("indexed_discovery_only")):
        return False
    work = _work_keys(origin).get("arxiv")
    raw_id = str(origin.raw.get("arxiv_id") or "")
    if not work or not re.fullmatch(re.escape(work) + r"(?:v[1-9]\d*)?", raw_id):
        return False
    pages, name = declared(origin)
    repos = {url.casefold() for url in pages if url.startswith("https://github.com/")}
    repo = item.identifiers.get("github")
    if (not name or not isinstance(repo, str)
            or not re.fullmatch(r"[a-zA-Z0-9-]{1,39}/[a-zA-Z0-9_.-]{1,100}", repo)
            or name != repo.split("/")[1].casefold()
            or item.authors != [repo.split("/")[0]] or item.title != repo
            or item.url != "https://github.com/" + repo or repos != {item.url.casefold()}
            or repository_catalog(item.summary)):
        return False
    # Dependency links, shared navigation and a project name alone cannot
    # transfer an entire repository's counters to the current paper.
    comment = str(origin.raw.get("arxiv_comment") or "")[:4096]
    if not re.search(r"\b(?:code|repository)\s*(?:is )?(?:available )?(?:at )?[:：]?\s*"
                     + re.escape(item.url) + r"/?(?=$|[\s;,)]|\.(?:\s|$))", comment, re.I):
        return False
    title = _title_reference(origin.title)
    ids = set(re.findall(r"(?<!\d)(\d{4}\.\d{4,5})(?!\d)", item.summary))
    if ids - {work} or not (ids == {work} or title and title.search(item.summary)):
        return False
    created = _evidence_datetime(item.published_at)
    updated = _evidence_datetime(item.raw.get("updated_at"))
    return bool(created and updated and created <= updated <= research_now()
                and item.published_at == item.raw.get("created_at"))


def references_origin(candidate, evidence):
    origins = [item for item in candidate.evidence if item.evidence_type in ORIGIN_EVIDENCE_TYPES]
    ids = _ids(evidence)
    text = evidence.title + " " + evidence.summary
    for origin in origins:
        if evidence.source == "read-web-article":
            from .propagation import work_reference
            return bool(work_reference(candidate, evidence))
        if (origin.source == "official-repository-release"
                and origin.raw.get("required_report_document") == origin.url
                and evidence.source == origin.source
                and evidence.raw.get("relationship") == "official_release_repository"
                and evidence.url in (origin.raw.get("github_repositories") or ())
                and origin.url in (evidence.raw.get("report_document_urls") or ())):
            return True  # Recorded by the same publisher-owned README, not title similarity.
        origin_ids = _ids(origin)
        if ids and origin_ids:
            left, right = dict(ids), dict(origin_ids)
            if any(left[k] != right[k] for k in left.keys() & right.keys()):
                continue  # Never let a shared title override incompatible work IDs.
        if ids & origin_ids:
            return True
        if evidence.evidence_type in {EvidenceType.COMMUNITY_DISCUSSION, EvidenceType.SECONDARY_INTERPRETATION}:
            from .work_identity import alias_reason
            if not ids and alias_reason(origin, " ".join((evidence.title, evidence.summary, evidence.url,
                    str(evidence.raw.get("referenced_url", ""))))) == "declared_project_url":
                return True
        if (pattern := _title_reference(origin.title)) and pattern.search(text):
            return True
        # Require an actual stable reference, never two generic keyword hits.
        if origin.url and origin.url in evidence.summary and re.search(
                re.escape(origin.url) + r'''(?=$|[\s<>()\[\]{}"'，。；、]|\.(?=\s|$))''', evidence.summary):
            return True
        for key, value in origin_ids:
            if key == "arxiv" and value in evidence.summary and re.search(r"(?<!\d)" + re.escape(value) + r"(?:v\d+)?(?!\d)", evidence.summary, re.I):
                return True
            if key == "doi" and value in evidence.summary.casefold() and re.search(
                    re.escape(value) + r"(?![\w./-])", evidence.summary, re.I):
                return True
    return False


def countable_evidence(candidate, evidence):
    if evidence.evidence_type in ORIGIN_EVIDENCE_TYPES and candidate.mechanism_origin_support:
        receipt = candidate.mechanism_origin_support
        if (receipt.get("route_key") != candidate.key or
            receipt.get("mechanism_digest") != mechanism_digest(candidate) or
            receipt.get("origins", {}).get(evidence.fingerprint) != support_revision(evidence)):
            return False
    if evidence.raw.get("association_status") == "unverified":
        return False
    if evidence.evidence_type in {EvidenceType.IMPLEMENTATION, EvidenceType.INDEPENDENT_REPLICATION}:
        parsed = urlparse(evidence.url)
        parts = [part.casefold() for part in parsed.path.split("/") if part]
        repository = parts[1] if parsed.hostname in {"github.com", "www.github.com"} and len(parts) >= 2 else ""
        if (re.search(r"^(?:awesome|cookbook|examples?|tutorials?|docs|website)(?:[-_]|$)|(?:arxiv|paper)[-_]daily|(?:paper|reading)[-_]list|research[-_]collection|rss[-_]feed", repository)
            or repository_catalog(evidence.summary)):
            return False  # Even an exact paper citation does not make a list code.
    if evidence.source == "official-repository-release" and evidence.evidence_type not in ORIGIN_EVIDENCE_TYPES:
        # Includes old saved snapshots which predate association receipts.
        return references_origin(candidate, evidence)
    if evidence.raw.get("relationship") == "paper_linked_repository":
        parsed = urlparse(evidence.url)
        parts = [part for part in parsed.path.split("/") if part]
        if parsed.hostname not in {"github.com", "www.github.com"} or len(parts) != 2:
            return False  # issue/wiki/navigation links are not implementations.
        if parts[0].casefold() == "arxiv" or parts[1].casefold() == "latexml":
            return False  # document-rendering infrastructure, not paper code.
        origins = [item for item in candidate.evidence if item.evidence_type in ORIGIN_EVIDENCE_TYPES]
        linked_ids = evidence.raw.get("origin_work_ids", {})
        linked_fingerprint = evidence.raw.get("origin_fingerprint")
        if evidence.raw.get("association_version") == VERSION:
            return any(linked_fingerprint == item.fingerprint or (
                isinstance(linked_ids, dict) and _ids(item) & _work_ids(linked_ids)
            ) for item in origins)
        # Old HTML snapshots mixed actual code with dependency/navigation
        # links. Only explicit same-work metadata can authorize reuse.
        return any(str(item.raw.get("github_repo", "")).rstrip("/").removeprefix("https://github.com/").casefold()
                   == "/".join(parts).casefold() for item in origins)
    return True


def mechanism_digest(candidate):
    return hashlib.sha256(candidate.mechanism.strip().encode()).hexdigest()


def support_revision(evidence):
    # Unobserved/legacy objects can have no store revision yet. Their actual
    # public material still needs a content-bound receipt, never an empty tag.
    return evidence.source_revision or hashlib.sha256(json.dumps({
        "url": evidence.url, "title": evidence.title, "summary": evidence.summary,
        "authors": evidence.authors, "identifiers": evidence.identifiers,
    }, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def distinct_origins(evidence):
    """An arXiv mirror or second adapter is still one original work."""
    groups = []
    for item in evidence:
        if item.evidence_type not in ORIGIN_EVIDENCE_TYPES:
            continue
        tokens = {("id", key, value) for key, value in _ids(item)}
        url = item.url.rstrip("/")
        if url:
            tokens.add(("url", url))
            parsed = urlparse(url)
            if parsed.hostname in {"arxiv.org", "www.arxiv.org", "export.arxiv.org"}:
                match = re.match(r"/(?:abs|pdf|html)/([0-9]{4}\.[0-9]{4,5})(?:v[0-9]+)?(?:\.pdf)?$", parsed.path)
                if match:
                    tokens.add(("id", "arxiv", match[1]))
        tokens.add(("fingerprint", item.fingerprint))
        matches = [index for index, (_, known) in enumerate(groups) if known & tokens]
        if not matches:
            groups.append((item, tokens))
            continue
        # A later DOI+arXiv bridge can prove that two earlier records were the
        # same work; merge the whole identity component, not just the new row.
        canonical = groups[matches[0]][0]
        for index in reversed(matches):
            tokens.update(groups.pop(index)[1])
        groups.insert(matches[0], (canonical, tokens))
    return [item for item, _ in groups]


def supported_origins(candidate):
    origins = distinct_origins(item for item in candidate.evidence if countable_evidence(candidate, item))
    # Legacy/unjudged co-clusters have not proved convergence. Keep one primary
    # claim, never manufacture multi-origin uptake from topical grouping.
    return origins if candidate.mechanism_origin_support else origins[:1]


def has_independent_origins(origins):
    """Different affiliations do not make the same authors independent."""
    from .reputation import resolve_organization
    def publisher(item):
        known = resolve_organization(item.organization)
        return _normal(known["name"] if known else item.organization)
    for index, left in enumerate(origins):
        for right in origins[index + 1:]:
            if not publisher(left) or not publisher(right) or publisher(left) == publisher(right):
                continue
            if {_normal(name) for name in left.authors} & {_normal(name) for name in right.authors}:
                continue
            return True
    return False


def profile_references_origin(candidate, profile):
    """A verified person is not automatically an author of this mechanism."""
    from .researcher_identity import normalized_person_name
    if profile.identity_policy_version:
        from .researcher_identity import profile_bound_to_work
        return any(profile_bound_to_work(profile, origin) for origin in candidate.evidence
                   if origin.evidence_type in ORIGIN_EVIDENCE_TYPES and countable_evidence(candidate, origin))
    name = normalized_person_name(profile.name)
    ambiguous = sum(normalized_person_name(person.name) == name for person in candidate.researchers) > 1
    for origin in candidate.evidence:
        if origin.evidence_type not in ORIGIN_EVIDENCE_TYPES or not countable_evidence(candidate, origin):
            continue
        if name and not ambiguous and any(name == normalized_person_name(author) for author in origin.authors):
            return True
        for work in profile.representative_works:
            if origin.url and work.get("url") == origin.url:
                return True
            if len(_normal(origin.title)) >= 20 and _normal(work.get("title", "")) == _normal(origin.title):
                return True
    return False
