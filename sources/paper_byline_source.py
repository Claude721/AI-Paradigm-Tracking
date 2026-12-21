"""Bounded, model-free byline recovery. Never return the page or any contacts."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
import re
import sys
import unicodedata

from paradigms.authorship import _BylineHTML, individual_name
from paradigms.researcher_identity import normalized_person_name as norm
from paradigms.work_identity import declared

from .document_limits import PDF_BYTE_LIMIT as PDF_LIMIT
PAGE_LIMIT = 384 * 1024
PDF = "arxiv_pdf_byline"
PROJECT = "declared_project_byline"
HF_PROJECT = "hf_project_byline"


@dataclass(frozen=True)
class TeamByline:
    team: str
    institution: str
    edition: str


def _report_team(item, header, ids):
    """A repeated report imprint and a distinct team line bind the work, not each author."""
    if len(ids) != 1 or not ids[0][1] or len(item.authors) < 2:
        return None
    names = [norm(name) for name in item.authors]
    if len(set(names)) != len(names) or not all(map(individual_name, item.authors)):
        return None
    lines = [line.strip() for line in header.splitlines() if line.strip()]
    if len(lines) < 4:
        return None
    imprint = re.fullmatch(r"([A-Za-z][\w -]{2,60}?)\s*Technical\s*Report\s*[·|]\s*"
                           r"[a-z]{3,9} \d{1,2}, \d{4}", lines[0], re.I)
    if not imprint:
        return None
    for i, line in enumerate(lines[2:12], 2):
        if norm(line) != norm(" ".join(item.authors)) or i + 1 >= len(lines):
            continue
        if not norm(item.title) or norm(" ".join(lines[1:i])) != norm(item.title):
            return None
        label = re.fullmatch(r"([A-Za-z][\w -]{2,60}?) (Team|Group|Consortium)\s*[·|]\s*"
                             r"([A-Z][\w&.-]*(?: [A-Z][\w&.-]*){0,8})", lines[i+1])
        if label and norm(label[1]) == norm(imprint[1]) and norm(label[3]) not in names:
            return TeamByline(f"{label[1]} {label[2]}", label[3], "".join(ids[0]))
    return None


def locations(item, work):
    """No arbitrary domains, redirects, credentials, ports, or URL parameters."""
    supplied = str(item.raw.get("arxiv_id", ""))
    version = supplied if re.fullmatch(re.escape(work) + r"v\d+", supplied) else work
    result = {}
    for page in declared(item)[0]:
        if (re.fullmatch(r"https://[a-z0-9][a-z0-9-]{0,62}\.github\.io(?:/[\w-]+)*", page)
                and item.source == "arxiv"):
            result[PROJECT] = page + "/"
            break
    hint = item.raw.get("hf_project_hint")
    if (PROJECT not in result and isinstance(hint, dict) and hint.get("work") == work
            and isinstance(hint.get("url"), str)
            and re.fullmatch(r"https://[a-z0-9][a-z0-9-]{0,62}\.github\.io(?:/[\w-]+)*", hint["url"])):
        # The index can locate a page, but only the page's exact title,
        # unique paper backlink and explicit author markers can supply a proof.
        result[HF_PROJECT] = hint["url"] + "/"
    result[PDF] = "https://arxiv.org/pdf/" + version
    return result


def _bindings(item, names, definitions):
    """Bind unique author names to their own unambiguous numbered definitions."""
    mapping = defaultdict(set)
    byline = [norm(name) for name in item.authors]
    for name, marks in names:
        key = norm(name)
        if not key or byline.count(key) != 1:
            continue
        for index in marks:
            fields = definitions.get(index, set())
            if len(fields) == 1:
                value = next(iter(fields))
                if (2 <= len(value) <= 180 and not re.search(
                        r"@|https?://|correspond|contribut|formerly|previously|internship|work done|acknowledg",
                        value, re.I) and norm(value) not in byline):
                    mapping[key].add(value)
    return [(name, sorted(mapping[key])) for name, key in zip(item.authors, byline)
            if key in mapping and individual_name(name)]


def project_bindings(item, html, work):
    """Require the declared page to point back to this paper under its exact title."""
    parser = _BylineHTML()
    parser.feed(html)
    nodes = list(parser.root.walk())
    headings = [norm(n.text()) for n in nodes if n.tag == "h1"]
    if not norm(item.title) or headings != [norm(item.title)]:
        return []
    papers = {(match[1], match[2]) for node in nodes if node.tag == "a" and (match := re.fullmatch(
        r"https://arxiv\.org/(?:abs|pdf|html)/(\d{4}\.\d{4,5})(v\d+)?(?:\.pdf)?/?",
        node.attrs.get("href") or ""))}
    editions = {key + v for key, v in papers if v}
    supplied = item.raw.get("arxiv_id") or work
    if ({key for key, v in papers} != {work} or len(editions) > 1
            or (editions and supplied != work and supplied not in editions)):
        return []
    definitions, names = defaultdict(set), []
    for node in nodes:
        if "author-block" not in node.classes:
            continue
        supers = [s for s in node.walk() if s.tag == "sup"]
        if len(supers) != 1:
            continue
        marker = supers[0].text().strip(" *†‡∗")
        if not re.fullmatch(r"\d{1,2}(?:\s*,\s*\d{1,2})*", marker):
            continue
        text = node.text().strip(" ,;")
        field = node.text(name=True).strip(" ,;")
        if text.startswith(supers[0].text()) and marker.isdigit() and field:
            definitions[marker].add(field)
        elif text.endswith(supers[0].text()):
            names.append((field, re.findall(r"\d+", marker)))
    return _bindings(item, names, definitions)


def pdf_bindings(item, page, work, *, include_team=False):
    """Exact title → contiguous byline → numbered institutions. Never scan prose."""
    text = unicodedata.normalize("NFKC", page[:16000])
    header = re.split(r"\bAbstract\b|摘\s*要", text, maxsplit=1, flags=re.I)[0]
    ids = re.findall(r"(?im)^\s*arxiv:\s*(\d{4}\.\d{4,5})(v\d+)?", text)
    version = str(item.raw.get("arxiv_id", ""))
    if any(key != work or (v and version.startswith(work + "v") and version != key + v)
           for key, v in ids):
        return []
    header = re.sub(r"(?im)^\s*arxiv:\s*\d{4}\.\d{4,5}.*$", "", header)
    if include_team and (team := _report_team(item, header, ids)):
        return team
    header = re.sub(r"^\s*\d{4}[-/]\d{2}[-/]\d{2}\s*\n", "", header)
    header = re.sub(r"^\s*RESEARCH ARTICLE[ \t]*\n", "", header, flags=re.I)
    first = item.authors[0] if item.authors else ""
    if not individual_name(first):
        return []
    found = re.search(r"(?<!\w)" + r"\s+".join(map(re.escape, first.split())) + r"(?![^\W\d_])", header)
    if not found or not norm(item.title) or norm(header[:found.start()]) != norm(item.title):
        return []
    lines = [line.strip() for line in header[found.start():].splitlines() if line.strip()]
    names, definitions = [], defaultdict(set)
    # Some publisher templates omit the Abstract heading, have a date
    # masthead and combine contribution symbols and numbers in superscripts.
    for line in lines[:40]:
        if re.match(r"^[1-9]\d?\s*[^\W\d_]", line):
            if not names:
                return []
            block = re.split(r"[*∗†‡⋆]|\b(?:Correspondence|Email)\b", line, maxsplit=1, flags=re.I)[0]
            marks = list(re.finditer(r"(?<![^\s,;|])([1-9]\d?)\s*(?=[^\W\d_])", block))
            for index, match in enumerate(marks):
                end = marks[index + 1].start() if index + 1 < len(marks) else len(block)
                field = block[match.end():end].strip(" ,;|")
                if len(field.split()) > 14 or re.search(r"[!?|]|[.]\s+[a-z]", field):
                    return []
                definitions[match[1]].add(field)
        elif definitions:
            break
        else:
            while line:
                match = re.match(r"([^\d,;*∗†‡⋆]{2,100}?)[\s,*∗†‡⋆]*([1-9]\d?(?:,\d{1,2})*)"
                                 r"(?:[,*∗†‡⋆; ]+|$)", line)
                if not match:
                    return []
                names.append((match[1].strip(), match[2].split(",")))
                line = line[match.end():].strip()
    if not names or norm(names[0][0]) != norm(first):
        return []
    return _bindings(item, names, definitions)


async def _first_page(content):
    # PDF decoding must not block the event loop or inherit production secrets.
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(Path(__file__).with_name("paper_first_page.py")), str(PDF_LIMIT),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env={})
    try:
        async with asyncio.timeout(6):
            data, _ = await proc.communicate(content)
        if proc.returncode:
            raise ValueError("unreadable_pdf")
        return data.decode("utf-8")
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def read_bindings(client, item, work, provider, url, observe):
    limit = PDF_LIMIT if provider == PDF else PAGE_LIMIT
    async with client.stream("GET", url) as response:
        observe(response)
        if response.status_code != 200 or response.headers.get("cf-mitigated") == "challenge":
            return [], "http_" + str(response.status_code)
        data = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=16384):
            if len(data) + len(chunk) > limit:
                return [], "size_limit"
            data.extend(chunk)
            if provider == PDF and not data.lstrip().startswith(b"%PDF-"):
                return [], "not_pdf"
    if provider == PDF:
        matches = pdf_bindings(item, await _first_page(bytes(data)), work, include_team=True)
    else:
        matches = project_bindings(item, data.decode("utf-8", errors="replace"), work)
    return matches, "no_explicit_binding" if not matches else "unqualified_binding"
