"""Bounded, model-free selection of papers with work-linked team evidence."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections import Counter, deque
from dataclasses import replace
from html import unescape
from html.parser import HTMLParser
from types import SimpleNamespace
from urllib.parse import urljoin, urlsplit

import httpx

from database.origin_state import source_signature
from paradigms.authorship import abstract_boundary, numbered_byline, individual_name, parse_authorship_html, source_authorship
from paradigms.models import EvidenceType, ORIGIN_EVIDENCE_TYPES
from paradigms.reputation import normalize_entity_name
from paradigms.researcher_identity import normalized_person_name
from research_watchlist import (OFFICIAL_GITHUB_ORGANIZATIONS, ORGANIZATIONS, PAPER_COLLECTIVE_BYLINES,
                               PAPER_AUTHOR_INSTITUTION_ALIASES, PAPER_TEAM_REPOSITORY_OWNERS)
from sources.publication_dates import arxiv_identifier
from sources.request_policy import retry_after_seconds
from sources.paper_byline_source import PDF, PROJECT, HF_PROJECT, TeamByline, locations, read_bindings

POLICY = "paper-author-selection-v3"
OPENALEX_AUTHORSHIP = "verified_openalex_authorship"
BYLINE_RECEIPT = "verified_paper_byline"
ATOM = "arxiv_atom"
BYLINE_PROVIDERS = {"arxiv_byline", ATOM, PDF, PROJECT, HF_PROJECT}
BYLINE_GAPS = {"no_work_linked_author_affiliation", "paper_title_not_aligned",
               "arxiv_html_not_available", "front_matter_not_closed"}
_TRANSIENT = {"ConnectError", "ReadError", "RemoteProtocolError", "ReadTimeout", "ConnectTimeout"}
_RETRY = "arxiv_html_retry"
AUTHOR_HOLD = "paper_author_hold"
KEY_AUTHOR = "key_author"
KNOWN_TEAM_MEMBER = "known_team_member"
VERIFIED_COLLECTIVE = "verified_collective"
ROSTER = "arxiv_contributor_roster"
PDF_TEAM = "arxiv_report_team"
_COLLECTIVES = {alias: org["name"] for org in ORGANIZATIONS for alias in (org["name"], *org["aliases"])
                if re.search(r"\b(?:Team|Research|Group|Collaboration|Consortium)$|团队$|研究组$", alias)}
_COLLECTIVES.update(PAPER_COLLECTIVE_BYLINES)
_TEAM_OWNERS = {login.casefold(): name for login, name in {
    **{entry["login"]: entry["login"] for entry in OFFICIAL_GITHUB_ORGANIZATIONS},
    **PAPER_TEAM_REPOSITORY_OWNERS,
}.items()}
_HEADER_LIMIT = 256 * 1024
ROSTER_LIMIT = 1024 * 1024
_TITLE = re.compile(r'<title\b[^>]*>([^<]+)</title\s*>', re.I)
_INSTITUTION = re.compile(r"\b(?:university|universit\w+|institute|college|laborator\w+|research|labs?|academ\w+|inc|ltd|nvidia|google|meta|microsoft|openai|anthropic)\b|大学|研究院|研究所|实验室", re.I)
_KEY_ROLE = re.compile(r"首位|第一|共同贡献|核心贡献|通讯|corresponding|equal contribution|lead", re.I)
_KNOWN_INSTITUTIONS = frozenset(
    normalize_entity_name(name) for name in (
        *PAPER_AUTHOR_INSTITUTION_ALIASES, *(org["name"] for org in ORGANIZATIONS)
    )
)


def _identity(item, graph_proof, *, legacy=False):
    # source_signature does not include the versioned arXiv locator. Never
    # reuse a v1 header for a v2 revision with unchanged title and byline.
    version = str(item.raw.get("arxiv_id") or "")
    fields = [POLICY, item.fingerprint, item.source_revision or source_signature(item), graph_proof]
    if item.raw.get("atom_byline"):
        fields.append(item.raw["atom_byline"])
    if not legacy and re.fullmatch(r"\d{4}\.\d{4,5}v\d+", version):
        fields.append(version)
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


def _affiliation_fields(values):
    cleaned = (re.sub(r"^affiliation:\s*", "", v, flags=re.I).strip() for v in values if isinstance(v, str))
    return [v for v in cleaned if 0 < len(v) <= 180 and len(v.split()) <= 18
            and not re.search(r"@|https?://|correspondence|affiliation:", v, re.I)
            and not re.fullmatch(r"(?:[\w-]+\.)+[a-z]{2,}/?", v, re.I)]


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


def _team_proof(proofs):
    """One admission receipt; keep independently qualifying peers for scheduling."""
    members = [p for p in proofs if p]
    primary = _preferred_proof(members)
    if not primary:
        return None
    peers = [p for p in members if normalized_person_name(p["author"]) != normalized_person_name(primary["author"])]
    return {**primary, "team_members": peers} if peers else primary


def team_proofs(item, proof, *, allowed_names=None):
    """Secondary facts cannot confer admission or cross a source/author boundary."""
    yield proof
    if not isinstance(proof.get("team_members"), list):
        return
    names = Counter(map(normalized_person_name, item.authors))
    for peer in proof["team_members"]:
        if not isinstance(peer, dict) or peer.get("status") != "verified":
            continue
        name = normalized_person_name(peer.get("author", ""))
        if not name or names[name] != 1 or (allowed_names is not None and name not in allowed_names):
            continue
        if any(peer.get(k) != proof.get(k) for k in ("source_url", "provider", "work")):
            continue
        if proof.get("provider") == "openalex_work" and not re.fullmatch(
                r"https://openalex\.org/A\d+", str(peer.get("author_id", ""))):
            continue
        fields = peer.get("institutions")
        if isinstance(fields, list) and fields and _affiliation_fields(fields) == fields:
            if (peer.get("basis") == KEY_AUTHOR and any(_INSTITUTION.search(v) for v in fields)
                    or peer.get("basis") in {KEY_AUTHOR, KNOWN_TEAM_MEMBER} and _known_institutions(fields)):
                yield peer


def _work_keys(item):
    doi = str(item.identifiers.get("doi") or "").strip().casefold().removeprefix("https://doi.org/")
    doi_url = re.fullmatch(r"https?://(?:dx\.)?doi\.org/(10\.\d+/[^?#]+)", item.url, re.I)
    if doi_url and doi and doi_url[1].casefold().rstrip("/") != doi.rstrip("/"):
        return {}  # A legacy title-only merge can splice two DOI records.
    arxiv_ids = {value for identifiers, url in (({"arxiv": item.identifiers.get("arxiv")}, ""),
                 ({"doi": doi}, ""), ({}, item.url))
                 if (value := arxiv_identifier(SimpleNamespace(identifiers=identifiers, url=url)))}
    if len(arxiv_ids) > 1:
        return {}  # Collided root URL and imported identifiers are not a match.
    if not arxiv_ids and not doi and (url := _native_openalex_work_url(item)):
        return {"openalex": url}
    return {key: value for key, value in {"arxiv": next(iter(arxiv_ids), ""), "doi": doi}.items() if value}


def presentation_proof(item):
    """Only for byline presentation, never grant model admission from a projection."""
    if item.evidence_type != EvidenceType.PRIMARY_PAPER:
        return None
    receipt = item.raw.get(BYLINE_RECEIPT)
    if isinstance(receipt, dict):
        work = _work_keys(item).get("arxiv")
        provider = receipt.get("provider")
        url = str(receipt.get("source_url", ""))
        if provider == ATOM:
            if receipt.get("revision") == (item.source_revision or source_signature(item)):
                return _atom_proof(item)
            return None
        if (work and receipt.get("revision") == (item.source_revision or source_signature(item))
                and receipt.get("status") == "verified" and provider in BYLINE_PROVIDERS
                and (_matches_html_url(item, work, url)
                     if provider == "arxiv_byline" else locations(item, work).get(provider) == url)
                and isinstance(receipt.get("institutions"), list)
                and isinstance(receipt.get("author"), str)
                and normalized_person_name(receipt["author"]) in _names(item)):
            return _proof(receipt["author"], receipt.get("role", ""), receipt["institutions"],
                          url, provider, key_author=receipt.get("basis") == KEY_AUTHOR)
        return None
    if isinstance(item.raw.get(OPENALEX_AUTHORSHIP), dict):
        return openalex_authorship(item)
    return None


def _matches_html_url(item, work, url):
    version = locations(item, work)[PDF].rsplit("/", 1)[1]
    pattern = re.escape(version) + (r"(?:v\d+)?" if work == version else "")
    return bool(re.fullmatch(r"https://arxiv\.org/html/" + pattern + "/?", url))


def _matches_report_team(item, receipt):
    work = _work_keys(item).get("arxiv")
    edition = receipt.get("edition")
    if not work or not isinstance(edition, str) or not re.fullmatch(re.escape(work) + r"v\d+", edition):
        return False
    supplied = item.raw.get("arxiv_id") or work
    return (edition == (work + "v1" if supplied == work else supplied)
            and receipt.get("source_url") == "https://arxiv.org/pdf/" + edition
            and receipt.get("basis") == VERIFIED_COLLECTIVE and not receipt.get("author")
            and receipt.get("team") and receipt.get("work") == work
            and receipt.get("byline") == item.authors and len(item.authors) >= 2)


def _matches_roster(item, receipt):
    team = receipt.get("team")
    names = receipt.get("contributors")
    work = _work_keys(item).get("arxiv")
    if (not work or item.source != "arxiv" or not isinstance(team, str) or team not in _COLLECTIVES
            or receipt.get("status") != "verified" or receipt.get("basis") != VERIFIED_COLLECTIVE
            or receipt.get("provider") != ROSTER or receipt.get("institutions") != [_COLLECTIVES[team]]
            or not isinstance(names, list) or not all(isinstance(n, str) and n in item.authors for n in names)
            or len({normalized_person_name(n) for n in names}) < 2):
        return False
    return _matches_html_url(item, work, str(receipt.get("source_url")))


def presentation_roster(item):
    receipt = item.raw.get(BYLINE_RECEIPT)
    if (item.evidence_type == EvidenceType.PRIMARY_PAPER and isinstance(receipt, dict)
            and receipt.get("revision") == (item.source_revision or source_signature(item))
            and _matches_roster(item, receipt)):
        return receipt


def _same_work(left, right):
    common = left.keys() & right.keys()
    return bool(common) and all(left[key] == right[key] for key in common)


def _native_openalex_work_url(item):
    if getattr(item, "source", "") != "openalex" or any(
            source != "openalex" for source in item.raw.get("also_seen_on") or ()):
        return ""  # A folded record's generic author maps are not source-owned.
    graph_id = str(item.identifiers.get("openalex", ""))
    if re.fullmatch(r"(?:https://openalex\.org/)?W\d+", graph_id):
        return f"https://openalex.org/{graph_id.rsplit('/', 1)[-1]}"
    return ""


def openalex_authorship(item, *, allowed_names=None):
    """Use a source-owned receipt, never a generic merge of raw author maps."""
    stored = item.raw.get(OPENALEX_AUTHORSHIP)
    source_url = _native_openalex_work_url(item)
    keys = _work_keys(item)
    names = Counter(map(normalized_person_name, item.authors))
    if isinstance(stored, dict):
        if stored.get("binding") == "same_work_graph" and (
                not keys.get("arxiv") or item.raw.get("arxiv_id") != keys["arxiv"] + "v1"
                or stored.get("byline_digest") != _byline_digest(item)
                or not _compatible_document(item, keys["arxiv"], stored)):
            return None
        work = stored.get("work")
        name = normalized_person_name(stored.get("author", ""))
        values = stored.get("institutions")
        fields = _affiliation_fields(values) if isinstance(values, list) else []
        basis = stored.get("basis", KEY_AUTHOR)  # Legacy source-owned receipts were key author only.
        legacy = (work == {} and keys.get("openalex") and stored.get("source_url") == source_url)
        if (stored.get("status") == "verified" and stored.get("provider") == "openalex_work"
                and isinstance(work, dict) and (_same_work(work, keys) or legacy)
                and (not source_url or source_url == stored.get("source_url"))
                and re.fullmatch(r"https://openalex\.org/W\d+", str(stored.get("source_url", "")))
                and re.fullmatch(r"https://openalex\.org/A\d+", str(stored.get("author_id", "")))
                and name and names[name] == 1
                and (basis == KEY_AUTHOR and any(_INSTITUTION.search(v) for v in fields)
                     or basis in (KEY_AUTHOR, KNOWN_TEAM_MEMBER) and _known_institutions(fields))):
            # Reconstruct old single-author receipts only from the same native
            # record. Never trust generic maps after a cross-source merge.
            if not source_url:
                if allowed_names is not None and name not in allowed_names:
                    return None
                main, *peers = team_proofs(item, stored, allowed_names=allowed_names)
                return {**main, "basis": basis, **({"team_members": peers} if "team_members" in main else {})}
        else:
            return None
    if not source_url:
        return None
    ids = item.raw.get("author_openalex_map")
    affiliations = item.raw.get("author_affiliations")
    if not isinstance(ids, dict) or not isinstance(affiliations, dict):
        return None
    work = keys
    if not work:
        return None

    def proofs():
        for index, fact in enumerate(source_authorship(item)):
            name = normalized_person_name(fact.name)
            if names[name] != 1:
                continue
            author_id = str(ids.get(fact.name, ""))
            values = affiliations.get(fact.name)
            if isinstance(values, list) and re.fullmatch(r"https://openalex\.org/A\d+", author_id):
                proof = _proof(fact.name, fact.role, values, source_url, "openalex_work",
                               key_author=bool(_KEY_ROLE.search(fact.role)))
                if proof:
                    yield {**proof, "work": work, "author_id": author_id}

    members = list(proofs())
    receipt = _team_proof(members)
    if isinstance(stored, dict) and (not receipt or any(
            receipt.get(k) != stored.get(k) for k in ("author", "author_id", "institutions"))):
        return None
    if allowed_names is not None:
        return _team_proof(p for p in members if normalized_person_name(p["author"]) in allowed_names)
    return receipt


def _byline_digest(item):
    names = [" ".join(n.split()).casefold() for n in item.authors]
    normalized = [normalized_person_name(n) for n in names]
    if (not item.title.strip() or not names or not all(normalized)
            or len(set(normalized)) != len(names)):
        return ""
    return hashlib.sha256(json.dumps([" ".join(item.title.split()).casefold(), names]).encode()).hexdigest()


def graph_observations(items):
    """Index the original graph record, not a projection, merged map or past gate verdict."""
    result = {}
    for item in items:
        if item.evidence_type != EvidenceType.PRIMARY_PAPER:
            continue
        if item.source != "openalex" and "openalex" not in (item.raw.get("also_seen_on") or ()):
            continue
        work = arxiv_identifier(item)
        if not work:
            continue
        entry = None
        try:
            keys = _work_keys(item)
            if (_native_openalex_work_url(item) and keys.get("doi") == "10.48550/arxiv." + work
                    and (digest := _byline_digest(item)) and (proof := openalex_authorship(item))):
                entry = {"byline": digest, "proof": proof}
        except (ValueError, TypeError, AttributeError, KeyError):
            pass
        # A later empty/ambiguous observation invalidates a previous positive.
        result[work] = entry if result.get(work, entry) == entry else None
    return result


def graph_unobserved(item):
    # Discovery initializes the receipt to null even for a standalone Atom
    # record. A null AFTER a graph join, however, is an explicit withdrawal.
    return (item.source == "arxiv" and item.raw.get(OPENALEX_AUTHORSHIP) is None
            and not item.identifiers.get("openalex")
            and not any(item.raw.get(k) for k in ("also_seen_on", "author_openalex_ids", "author_openalex_map")))


def _compatible_document(item, work, proof):
    """Reading the exact edition is not a new graph observation or revocation."""
    url = item.raw.get("document_source_url")
    if not url:
        return not item.raw.get("author_affiliations")
    if not isinstance(url, str) or not (_matches_html_url(item, work, url) or url == locations(item, work)[PDF]):
        return False
    institutions = {normalized_person_name(p["author"]): {normalize_entity_name(v) for v in p["institutions"]}
                    for p in team_proofs(item, proof) if p.get("author") and isinstance(p.get("institutions"), list)}
    for fact in source_authorship(item):
        expected = institutions.get(normalized_person_name(fact.name))
        if expected and fact.affiliations and expected.isdisjoint(normalize_entity_name(v) for v in fact.affiliations):
            return False
    return True


def linked_graph_proof(item, index):
    """The arXiv DOI identifies the work, not subsequent revisions of its byline."""
    if (not index or not graph_unobserved(item)
            or any(item.raw.get(k) for k in ("atom_byline", BYLINE_RECEIPT))):
        return None
    keys = _work_keys(item)
    work = keys.get("arxiv")
    entry = index.get(work)
    if (not entry or item.raw.get("arxiv_id") != work + "v1"
            or item.identifiers.get("arxiv", work) not in (work, work + "v1")
            or item.raw.get("all_authors", item.authors) != item.authors
            or item.url not in {"https://arxiv.org/abs/" + work, "https://arxiv.org/abs/" + work + "v1"}
            or keys.get("doi", "10.48550/arxiv." + work) != "10.48550/arxiv." + work
            or _byline_digest(item) != entry["byline"]
            or not _compatible_document(item, work, entry["proof"])):
        return None
    from copy import copy
    view = copy(item)
    view.raw = {**item.raw, OPENALEX_AUTHORSHIP: entry["proof"]}
    if proof := openalex_authorship(view):
        return {**proof, "binding": "same_work_graph", "byline_digest": entry["byline"]}
    return None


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


def _atom_proof(item):
    record = item.raw.get("atom_byline")
    if item.source != "arxiv" or not isinstance(record, dict) or record.get("title") != item.title:
        return None
    version = str(record.get("version", ""))
    work = _work_keys(item).get("arxiv")
    if (not work or version != item.raw.get("arxiv_id") or
            not re.fullmatch(re.escape(work) + r"v\d+", version)
            or not isinstance(record.get("bindings"), list)):
        return None
    counts = Counter(map(normalized_person_name, item.authors))
    proofs = []
    for binding in record["bindings"]:
        if not isinstance(binding, list) or len(binding) != 3:
            continue
        index, name, fields = binding
        if (type(index) is not int or not 0 <= index < len(item.authors) or
                not isinstance(name, str) or name != item.authors[index] or
                not individual_name(name) or counts[normalized_person_name(name)] != 1
                or not isinstance(fields, list)):
            continue
        proofs.append(_proof(name, "署名首位作者" if not index else "共同署名作者",
                             fields, "https://arxiv.org/abs/" + version, ATOM, key_author=index == 0))
    return _team_proof(proofs)


def _record_proof(item, graph_proof):
    if graph_proof:
        return graph_proof
    if atom := _atom_proof(item):
        return atom
    doc_url = str(item.raw.get("document_source_url") or "")
    arxiv_id = arxiv_identifier(item)
    html = arxiv_id and _matches_html_url(item, arxiv_id, doc_url)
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
    if not aligned:
        # The HTML title may be a figure caption. Accept only an explicit
        # document heading matching the known paper, never a body mention.
        from .authorship import _BylineHTML
        parser = _BylineHTML()
        parser.feed(header)
        headings = [n.text() for n in parser.root.walk()
                    if n.tag == "h1" and "ltx_title_document" in n.classes]
        aligned = len(headings) == 1 and normalized_person_name(headings[0]) == normalized_person_name(item.title)
    parsed = parse_authorship_html(header, require_individual_affiliation=True) if aligned else None
    names = _names(item)
    # A hydrated collective header can hide the pre-hydration author list.
    # Extra names may match only a fresh explicit author/affiliation pair;
    # never transfer their ordering or affiliations from a generic merge.
    original = item.raw.get("all_authors")
    if isinstance(original, list):
        names.update(normalized_person_name(name) for name in original
                     if isinstance(name, str) and individual_name(name))
    first = normalized_person_name(item.authors[0]) if item.authors else ""

    def proofs(parsed):
        for author in parsed["authors"]:
            name = normalized_person_name(author)
            if not individual_name(author) or name not in names:
                continue
            role = parsed["author_roles"].get(author, "") or ("署名首位作者" if name == first else "共同署名作者")
            yield _proof(author, role, parsed["author_affiliations"].get(author, ()), url, "arxiv_byline",
                         key_author=bool(_KEY_ROLE.search(role)))

    proof = _team_proof(proofs(parsed)) if parsed else None
    if not proof:
        numbered = numbered_byline(header, expected_title=item.title)
        if numbered:
            proof = _team_proof(proofs(numbered))
        elif not parsed:
            return {"status": "unverified", "reason": "paper_title_not_aligned"}
    if proof:
        from .authorship import report_title_page
        proof["report_title_page"] = report_title_page(header, item.title)
    return proof or {"status": "unverified", "reason": "no_work_linked_author_affiliation"}


def _roster_team(item, header, version):
    """Only follow an explicit collective signature on an identified arXiv paper."""
    if item.source != "arxiv" or len(item.authors) < 2 or "ltx_personname" not in header:
        return None
    from .authorship import _BylineHTML
    parser = _BylineHTML()
    parser.feed(header)
    nodes = list(parser.root.walk())
    marks = [n.text() for n in nodes if n.attrs.get("id") == "watermark-tr"]
    pattern = re.escape(version) + (r"(?:v\d+)?" if "v" not in version else "")
    if len(marks) != 1 or not re.match(r"arXiv:" + pattern + r"\s", marks[0]):
        return None
    articles = [n for n in nodes if n.tag == "article" and "ltx_document" in n.classes]
    if len(articles) != 1:
        return None
    article = list(articles[0].walk())
    headings = [n for n in article if n.tag == "h1" and "ltx_title_document" in n.classes]
    authors = [n for n in article if "ltx_authors" in n.classes]
    if len(headings) != 1 or len(authors) != 1:
        return None
    names = [n.text() for n in authors[0].walk() if "ltx_personname" in n.classes]
    if len(names) != 1 or names[0] not in _COLLECTIVES:
        return None
    heading = headings[0]
    if heading.text():
        if normalized_person_name(heading.text()) != normalized_person_name(item.title):
            return None
    else:
        # Graphic-only title: require both the named logo and the matching
        # project link in this front matter. Never dereference either URL.
        prefix = re.match(r"([a-zA-Z][a-zA-Z0-9-]{4,62})\s*:", item.title)
        if not prefix:
            return None
        slug = prefix[1].lower()
        if not (any(n.tag == "object" and n.attrs.get("data") == f"{version}/{slug}_logo.svg"
                    for n in heading.walk()) and
                any(n.tag == "a" and n.attrs.get("href") == f"https://{slug}.github.io/" for n in article)):
            return None
    return names[0]


async def _roster_proof(item, team, url, data, chunks):
    """Use only the dedicated contribution list, never references or acknowledgements."""
    from .authorship import _BylineHTML
    async for chunk in chunks:
        data.extend(chunk[:ROSTER_LIMIT - len(data)])
        if len(data) >= ROSTER_LIMIT:
            break
    html = data.decode("utf-8", errors="replace").split("<article", 1)[-1].split("</article>", 1)[0]
    for section in re.finditer(r'<section\b[^>]*\bltx_section\b[^>]*>\s*<h2\b[^>]*>\s*Contributors\b', html, re.I):
        end = html.find("</section>", section.end())
        if end == -1:
            continue
        parser = _BylineHTML()
        parser.feed(html[section.start():end])
        blocks = [n.text() for n in parser.root.walk() if n.tag in ("p", "h2", "h3")]
        if (len(blocks) < 3 or not re.fullmatch(r"Contributors(?:\s*\(Alphabetical order\))?", blocks[0], re.I)
                or blocks[1].casefold() != "core contributors"):
            continue
        core = {normalized_person_name(n) for n in blocks[2].split(",") if individual_name(n)}
        matched = list(dict.fromkeys(name for name in item.authors if normalized_person_name(name) in core))
        if len(core & _names(item)) >= 2:
            return {"status": "verified", "provider": ROSTER, "source_url": url,
                    "team": team, "institutions": [_COLLECTIVES[team]], "basis": VERIFIED_COLLECTIVE,
                    "contributors": matched[:8]}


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
        self._graph_cache = {}
        self._links = None
        self.supplements = {}
        self._supplemented = set()

    def reset(self):
        self._cooldowns.clear()
        if self._fixed_limit is None:
            self.request_limit = IDENTITY_BASE + DEPENDENCY_RESERVE
        self.requests = 0
        self._results.clear()
        self._cache_misses.clear()
        self._source_receipts.clear()
        self._graph_cache.clear()
        self._links = None
        self.supplements.clear()
        self._supplemented.clear()

    def _graph_proof(self, item):
        key = (item.fingerprint, item.source_revision)
        if key in self._source_receipts:
            return self._source_receipts[key]  # Explicit None revokes a withdrawn receipt.
        try:
            if not _native_openalex_work_url(item):
                stored = item.raw.get(OPENALEX_AUTHORSHIP)
                if isinstance(stored, dict) and stored.get("binding") == "same_work_graph":
                    from copy import copy
                    source = copy(item)
                    source.raw = {**item.raw, OPENALEX_AUTHORSHIP: None}
                    return linked_graph_proof(source, self._links)
                return openalex_authorship(item) if stored else linked_graph_proof(item, self._links)
            # Repeated rank / preview / admission checks on a large byline.
            # The public source revision alone does not track graph corrections.
            stamp = hashlib.sha256(json.dumps([item.url, item.authors, item.identifiers,
                *[item.raw.get(k) for k in (OPENALEX_AUTHORSHIP, "author_openalex_map",
                    "author_affiliations", "author_roles", "document_excerpt", "canonical_source_url")]],
                sort_keys=True, ensure_ascii=False).encode()).digest()
            if stamp not in self._graph_cache:
                self._graph_cache[stamp] = openalex_authorship(item)
            return self._graph_cache[stamp]
        except (TypeError, ValueError, AttributeError):
            return None  # Malformed source metadata cannot supply a positive proof.

    def _key(self, item):
        return _identity(item, self._graph_proof(item))

    def retain_dated_proof(self, preview, item):
        """Carry a positive byline across the live date lookup, never across editions."""
        if (preview.source_revision or item.source_revision
                or item.evidence_type != EvidenceType.PRIMARY_PAPER
                or not _work_keys(item).get("arxiv")
                or item.published_at == preview.published_at or not item.published_at
                or item.raw.get("publication_date_status") != "verified"
                or item.raw.get("publication_date_source") not in {
                    "arxiv_submission_history", "arxiv_publication_metadata"}):
            return False
        # Use the actual pre-lookup snapshot, not a date asserted by the feed.
        # The landing page can also supply previously unknown revision history.
        # Never ignore a change to an already known revision or edition.
        metadata = {"publication_date_status", "publication_date_source",
                    "publication_date_precision", "source_published_at"}
        if not preview.raw.get("arxiv_last_revised_at"):
            metadata.add("arxiv_last_revised_at")

        def without_dates(source):
            return replace(source, published_at="", raw={
                k: v for k, v in source.raw.items() if k not in metadata})

        if without_dates(preview) != without_dates(item):
            return False
        proof = self.result(preview)
        if proof["status"] != "verified" or self.result(item)["status"] != "not_executed":
            return False
        # Persist only the author proof under the new key before freezing the
        # selection. Neither the old source revision nor any judgment is reused.
        self._save(item, proof)
        return True

    def _legacy_header_key(self, item):
        version = str(item.raw.get("arxiv_id") or "")
        if re.fullmatch(r"\d{4}\.\d{4,5}v\d+", version):
            return _identity(item, self._graph_proof(item), legacy=True)

    def result(self, item, *, prefetched=None):
        if item.evidence_type in ORIGIN_EVIDENCE_TYPES and item.evidence_type != EvidenceType.PRIMARY_PAPER:
            from .work_identity import publisher_proof
            return publisher_proof(item) or {"status": "unverified", "reason": "no_bound_publisher_or_byline"}
        if item.evidence_type != EvidenceType.PRIMARY_PAPER:
            return {"status": "not_applicable"}
        if (item.identifiers.get("doi") or arxiv_identifier(item)) and not _work_keys(item):
            return {"status": "unverified", "reason": "conflicting_work_identifiers"}
        key = self._key(item)
        if key not in self._results and key not in self._cache_misses:
            cached = (prefetched.get(key) if prefetched is not None else
                      self.cache.cache_get(POLICY, key) if self.cache else None)
            # Older keys did not bind the version. Reuse an old positive only
            # when its actual arXiv URL independently proves the exact version.
            if not cached and (prefetched is not None or self.cache) and (old := self._legacy_header_key(item)):
                prior = prefetched.get(old) if prefetched is not None else self.cache.cache_get(POLICY, old)
                if (isinstance(prior, dict) and prior.get("provider") == "arxiv_byline"
                        and prior.get("source_url") == "https://arxiv.org/html/" + item.raw["arxiv_id"]
                        and isinstance(prior.get("author"), str)
                        and normalized_person_name(prior["author"]) in _names(item)):
                    cached = prior
            if (isinstance(cached, dict) and cached.get("status") == "verified" and cached.get("institutions")
                    and (_matches_report_team(item, cached) if cached.get("provider") == PDF_TEAM else
                         _matches_roster(item, cached) if cached.get("provider") == ROSTER else
                         cached.get("author") or (cached.get("basis") == VERIFIED_COLLECTIVE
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
                if item.evidence_type == EvidenceType.PRIMARY_PAPER:
                    result = self.result(item)
                    item.raw.pop(BYLINE_RECEIPT, None)
                    if result.get("provider") in BYLINE_PROVIDERS | {ROSTER}:
                        item.raw[BYLINE_RECEIPT] = dict(result, revision=item.source_revision or source_signature(item))
                    elif result.get("provider") == "openalex_work" and result.get("work"):
                        item.raw[OPENALEX_AUTHORSHIP] = result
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

    async def check(self, items, deadline, *, request_limit=None, identity_plan=None, supplement_plan=None):
        """No HTML, emails, credentials or technical judgments in gate receipts."""
        async with self._dispatch_lock:
            await self._check(items, deadline, request_limit=request_limit, identity_plan=identity_plan,
                              supplement_plan=supplement_plan)

    async def _check(self, items, deadline, *, request_limit, identity_plan, supplement_plan):
        explicit_limit = request_limit
        items = [item for item in items if item.evidence_type == EvidenceType.PRIMARY_PAPER]
        if self._links is None:
            from runtime_clock import research_now
            load = getattr(self.cache, "paper_work_links", None)
            self._links = load(research_now()) if callable(load) else {}
        self._links.update(graph_observations(items))
        reader = getattr(getattr(self.cache, "store", None), "load_paper_author_receipts", None)
        versioned = {item.fingerprint for item in items if item.source_revision}
        if versioned and callable(reader):
            self._source_receipts.update(reader(versioned))
        bulk = getattr(self.cache, "cache_get_many", None)
        prefetched = None
        if callable(bulk):
            keys = [self._key(i) for i in items]
            keys.extend(old for i in items if (old := self._legacy_header_key(i)))
            prefetched = bulk(POLICY, keys)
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
        def missing_byline(item):
            return (self.result(item).get("reason") in BYLINE_GAPS | _TRANSIENT
                    and self._key(item) not in self._supplemented)

        if not pending and not (supplement_plan and any(map(missing_byline, items))):
            return
        # Only the census may borrow time; reserve downstream research time
        # and never extend the provider cap or override a 429 cooldown.
        now = time.monotonic()
        allowance = 45
        if identity_plan is not None:
            allowance = max(45, min(len(pending) * .5, (deadline - now) * .08))
        stop = min(deadline, now + allowance)
        cap = min(self.request_limit, request_limit) if request_limit is not None else self.request_limit
        async with httpx.AsyncClient(transport=self.transport, follow_redirects=False,
                                    timeout=8, headers={"User-Agent": "AI-Paradigm-Radar/3.4"}) as client:
            await self._dispatch(client, deque(pending.values()), stop, cap)
            if supplement_plan is not None:
                # Do not spend another request on a challenge, a cooldown or a
                # paper that never got its first visit. Preserve that audit.
                candidates = pending.values() if identity_plan else items
                unresolved = {self._key(i): i for i in candidates if missing_byline(i)}
                await self._supplement(client, supplement_plan(list(unresolved.values())), deadline,
                                       explicit_limit, elastic=identity_plan is not None)

    async def _supplement(self, client, plan, deadline, explicit_limit, *, elastic):
        """Second pass only after all first reads. Audit failures, cache positives only."""
        queue = []
        for item in plan:
            work = _work_keys(item).get("arxiv")
            if not work or not item.authors:
                continue
            paths = locations(item, work)
            if self.result(item)["reason"] in _TRANSIENT:
                # After the entire first pass, retry a broken connection once.
                # Never treat an HTTP denial or a challenge as a transport error.
                paths = {_RETRY: "https://arxiv.org", **paths}
            self._supplemented.add(self._key(item))
            self.supplements[item.fingerprint] = {"html": self.result(item)["reason"]}
            queue.append((item, work, paths))
        if not queue:
            return
        cap = self.requests + sum(len(paths) for _, _, paths in queue)
        if explicit_limit is not None:
            cap = min(cap, explicit_limit)
        if elastic and self._fixed_limit is None:
            self.request_limit = max(self.request_limit, cap + DEPENDENCY_RESERVE)
        cap = min(cap, self.request_limit)
        start = time.monotonic()
        stop = min(deadline, start + max(0, min(len(queue) * 5, (deadline - start) * .1)))

        async def one(item, work, provider, url):
            audit = self.supplements[item.fingerprint]
            remaining = stop - time.monotonic()
            if remaining <= 0 or self.requests >= cap or self._cooling(urlsplit(url).hostname):
                audit[provider] = ("time_limit" if remaining <= 0 else
                                   "request_limit" if self.requests >= cap else "rate_limited")
                return
            try:
                async with asyncio.timeout(min(12, remaining)):
                    if provider == _RETRY:
                        # _visit accounts for its own requests, including redirects.
                        result = await self._visit(client, item, work, cap)
                        audit[provider] = result.get("reason", result["status"])
                        return result if result["status"] == "verified" else None
                    self.requests += 1
                    pairs, status = await read_bindings(client, item, work, provider, url, self._observe_limit)
                    if isinstance(pairs, TeamByline):
                        proof = dict(status="verified", provider=PDF_TEAM, basis=VERIFIED_COLLECTIVE,
                                     team=pairs.team, institutions=[pairs.institution], work=work,
                                     edition=pairs.edition, byline=list(item.authors),
                                     source_url="https://arxiv.org/pdf/" + pairs.edition)
                        if not _matches_report_team(item, proof):
                            proof, status = None, "edition_not_aligned"
                    else:
                        proof = _team_proof(_proof(name,
                            "署名首位作者" if name == item.authors[0] else "共同署名作者",
                            fields, url, provider, key_author=name == item.authors[0]) for name, fields in pairs)
            except Exception as exc:
                audit[provider] = type(exc).__name__
                return
            audit[provider] = "verified" if proof else status
            return proof

        # Bounded waves. Give each work one chance before its second fallback.
        width = min(self._concurrency, 3)
        for index in range(max(len(paths) for _, _, paths in queue)):
            jobs = [(i, work, *list(paths.items())[index]) for i, work, paths in queue
                    if len(paths) > index and not self.admits(i)
                    and (index == 0 or _RETRY not in paths or
                         self.supplements[i.fingerprint].get(_RETRY) in BYLINE_GAPS | _TRANSIENT)]
            for offset in range(0, len(jobs), width):
                wave = []
                async with asyncio.TaskGroup() as group:
                    for job in jobs[offset:offset + width]:
                        wave.append((job[0], group.create_task(one(*job))))
                # Keep transaction failures out of TaskGroup exception wrapping.
                for item, task in wave:
                    if proof := task.result():
                        self._save(item, proof)

    def _cooling(self, host):
        return time.monotonic() < self._cooldowns.get(host, 0)

    def _observe_limit(self, response):
        if response.status_code == 429:
            host = response.request.url.host
            delay = retry_after_seconds(response.headers.get("Retry-After"))
            # Don't sleep through the research budget or shorten Retry-After.
            until = time.monotonic() + (60 if delay is None else max(1, delay))
            self._cooldowns[host] = max(until, self._cooldowns.get(host, 0))

    async def refresh_report_headers(self, items, deadline):
        """Backfill missing header metadata only for already selected work."""
        async with self._dispatch_lock:
            queue = deque()
            for item in items:
                prior = self.result(item)
                if (item.raw.get("origin_kind") != "technical_report" and
                        prior.get("provider") == "arxiv_byline" and prior.get("status") == "verified"
                        and "report_title_page" not in prior and (work := arxiv_identifier(item))
                        and _matches_html_url(item, work, prior.get("source_url", ""))):
                    queue.append(item)
            # Optional classification of an already admitted paper must not
            # consume the default reserve for unverified dependencies.
            cap = self.request_limit - (DEPENDENCY_RESERVE if self._fixed_limit is None else 0)
            if not queue or self.requests >= cap or time.monotonic() >= deadline:
                return
            async with httpx.AsyncClient(transport=self.transport, follow_redirects=False,
                    timeout=8, headers={"User-Agent": "AI-Paradigm-Radar/3.4"}) as client:
                await self._dispatch(client, queue, min(deadline, time.monotonic()+10),
                                     cap, metadata_only=True)

    async def _dispatch(self, client, queue, stop, cap, *, metadata_only=False):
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
            if metadata_only:
                prior = self.result(item)
                if (result.get("status") == "verified" and result.get("provider") == "arxiv_byline"
                        and result.get("source_url") == prior.get("source_url")
                        and isinstance(result.get("report_title_page"), bool)):
                    self._save(item, {**prior, "report_title_page": result["report_title_page"]})
                return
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
                    while queue and not metadata_only:
                        self._save(queue.popleft(), {"status": "not_executed", "reason": reason})
                    if metadata_only:
                        queue.clear()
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
                chunks = response.aiter_bytes(chunk_size=8192)
                async for chunk in chunks:
                    header.extend(chunk[:_HEADER_LIMIT - len(header)])
                    body = header.decode("utf-8", errors="replace")
                    if marker := abstract_boundary(body):
                        if fallback is None:
                            fallback = _header_proof(item, body[:marker.start()], url)
                            if self.allow_team_repository and fallback.get("reason"):
                                team = _roster_team(item, body[:marker.start()], version)
                                if team:
                                    return await _roster_proof(item, team, url, header, chunks) or fallback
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
