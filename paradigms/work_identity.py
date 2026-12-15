"""Declared work identities. Alias leads schedule verification, never certify uptake."""
from __future__ import annotations

import re
from functools import lru_cache
from urllib.parse import urlsplit

from research_watchlist import KOL_SOURCES, RESEARCH_SOURCES, OFFICIAL_GITHUB_ORGANIZATIONS, organization_record
from paradigms.models import EvidenceType, safe_public_contact_target, _canonical_material_url

_URL = re.compile(r"https://[a-zA-Z0-9.-]+(?:/[\w./-]*)?")
_PREFIX = re.compile(r"^([A-Za-z][A-Za-z0-9-]{4,40})\s*[:：]")
_LABEL = re.compile(r"(?:project(?: page| website)?|code|repository|demo)\s*(?:is )?(?:available )?(?:at )?[:：]?\s*$", re.I)


@lru_cache(maxsize=16384)
def _declared(title, comment):
    prefix = _PREFIX.match(title)
    name = prefix[1].casefold() if prefix else ""
    pages = set()
    for match in _URL.finditer(comment):
        url = match[0].rstrip("/.,")
        if not _LABEL.search(comment[max(0, match.start()-50):match.start()]):
            continue
        if comment[match.end():match.end()+1] in {"?", "#", "@", ":"}:
            continue
        if not safe_public_contact_target("source", url):
            continue
        parts = urlsplit(url)
        if parts.hostname in {"github.com", "huggingface.co"}:
            if len(parts.path.strip("/").split("/")) != 2:
                continue
        elif not parts.path and not parts.hostname.endswith(".github.io"):
            continue
        pages.add(url)
    # A coined title prefix must also identify the declared project. A title
    # prefix on its own ("Attention:", "Decision:") is not a stable alias.
    anchored = any(name in [urlsplit(url).hostname.split(".")[0], urlsplit(url).path.rsplit("/", 1)[-1].casefold()]
                   for url in pages)
    return tuple(sorted(pages)), name if anchored else ""


def declared(item):
    return _declared(item.title, str(item.raw.get("arxiv_comment") or "")[:4096])


def alias_reason(item, text):
    pages, name = declared(item)
    if not pages:
        return ""
    # Conflicting papers must not acquire one another's discussion.
    ids = set(re.findall(r"(?<!\d)(\d{4}\.\d{4,5})(?:v\d+)?(?!\d)", text))
    own = re.sub(r"v\d+$", "", str(item.identifiers.get("arxiv", "")))
    if own and ids - {own}:
        return ""
    if any(re.search(re.escape(url) + r'''/?(?=$|[\s?#<>()\[\]{}"'，。；、]|\.(?=\s|$))''', text) for url in pages):
        return "declared_project_url"
    if name and re.search(r"(?<![a-zA-Z0-9_./-])" + re.escape(name) + r"(?![a-zA-Z0-9_./-])", text, re.I):
        return "project_name_lead"
    return ""


def publisher_proof(item):
    """Validate the original adapter's owner/byline against its actual public URL."""
    url = item.url
    if not safe_public_contact_target("source", url) or not _canonical_material_url(url):
        return None
    parts = urlsplit(url)
    if parts.scheme != "https":
        return None
    host = parts.hostname
    owner = item.raw.get("source_owner_id")
    if not owner and item.source == "research-blog" and item.organization.startswith("https://"):
        if not safe_public_contact_target("source", item.organization):
            return None
        feed = urlsplit(item.organization)
        owners = {entry["owner"] for entry in RESEARCH_SOURCES
                  if urlsplit(entry["url"]).hostname == host == feed.hostname}
        if len(owners) == 1:
            owner = owners.pop()
    org = organization_record(owner) if isinstance(owner, str) else None
    if org and item.source in {"priority-research-page", "research-blog", "official-repository-release"}:
        hosts = {domain.casefold().removeprefix("www.") for entry in RESEARCH_SOURCES if entry["owner"] == owner
                 for domain in (urlsplit(entry["url"]).hostname, *entry.get("allowed_domains", ()))}
        logins = {entry["login"].casefold() for entry in OFFICIAL_GITHUB_ORGANIZATIONS if entry["owner"] == owner}
        root = parts.path.strip("/").split("/")
        official = (host.removeprefix("www.") in hosts and host.removeprefix("www.") not in
                    {"github.com", "huggingface.co", "arxiv.org", "storage.googleapis.com"})
        repository = host == "github.com" and len(root) >= 2 and root[0].casefold() in logins
        if official or repository:
            return dict(status="verified", basis="official_publisher", team=org["name"],
                        institutions=[org["name"]], source_url=url, provider=item.source)
    if item.evidence_type == EvidenceType.CONCEPT_ESSAY:
        from paradigms.authorship import individual_name
        if item.source == "curated-kol-blog":
            for entry in KOL_SOURCES:
                urls = [entry["homepage"], entry.get("writing_url", ""), *entry["feed_urls"]]
                if (entry["origin_policy"] == "concept_origin" and any(author in entry["aliases"] for author in item.authors)
                        and any(host == urlsplit(page).hostname for page in urls if page)):
                    return dict(status="verified", basis="curated_byline", author=entry["name"],
                                provider=item.source, source_url=url)
        forum = {"lesswrong": "lesswrong.com", "alignment-forum": "alignmentforum.org"}.get(item.source)
        if (forum and host.removeprefix("www.") == forum and re.match(r"/posts/[\w-]+", parts.path)
                and len(item.authors) == 1 and individual_name(item.authors[0])
                and item.authors[0] in (item.raw.get("author_roles") or {})):
            # Public byline on the work, not a real-world identity or employer.
            return dict(status="verified", basis="forum_byline", author=item.authors[0],
                        provider=item.source, source_url=url)
    return None
