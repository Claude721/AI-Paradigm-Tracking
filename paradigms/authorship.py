"""Deterministic, work-scoped authorship; no identity search or model calls.

Names and paper affiliations survive optional biography failures. Publisher
names are deliberately never used as individual employment or affiliation.
All read-side helpers are pure: recovery of old excerpts must not silently
change an evidence revision or invalidate its CAS receipt.
"""
from __future__ import annotations

import re
from html.parser import HTMLParser

from .models import (ORIGIN_EVIDENCE_TYPES, EvidenceType, SourceAuthorship,
                     plausible_researcher_name, primary_material_url)


def _byline_name(value: str) -> str:
    value = re.sub(r"\\(?:dagger|ddagger|thanks|ast)\b", "", str(value))
    value = re.sub(r"[\s\d,*∗†‡🖂]+$", "", value).strip(" ,，;†‡*∗ ")
    value = re.sub(r"\s+", " ", value)
    return value if plausible_researcher_name(value) else ""


def individual_name(value: str) -> str:
    value = _byline_name(value)
    collective = re.search(r"\b(?:team|consortium|collaboration|contributors|group)\b|团队|研究组", value, re.I)
    if not plausible_researcher_name(value) or collective:
        return ""
    from .reputation import resolve_organization
    from research_watchlist import OFFICIAL_GITHUB_ORGANIZATIONS, PAPER_COLLECTIVE_BYLINES
    # A verified organization's public login can be a collective byline even
    # when the lab-name directory intentionally does not equate the entire
    # corporation with a particular research lab. Do not broaden reputation
    # aliases merely to distinguish an organization from a natural person.
    organization_logins = {item["login"].casefold() for item in OFFICIAL_GITHUB_ORGANIZATIONS}
    return "" if (value in PAPER_COLLECTIVE_BYLINES or resolve_organization(value) is not None
                  or value.casefold() in organization_logins) else value


def _byline(evidence):
    # Some archived HTML conversions replaced part of the arXiv byline with
    # lab names. Never union arbitrary aggregator names or infer a new order.
    original = evidence.raw.get("all_authors")
    if (evidence.source == "arxiv" and evidence.authors and isinstance(original, list)
            and original and all(isinstance(n, str) for n in original)
            and original[0] == evidence.authors[0] and individual_name(original[0])):
        return original
    return evidence.authors


def _names(evidence):
    names = list(dict.fromkeys(name for raw in _byline(evidence)
                               if (name := individual_name(raw))))
    if not names:
        # Old HTML hydration kept roles but dropped the author list. Split
        # only explicit byline fields, never arbitrary names in body prose.
        roles = evidence.raw.get("author_roles")
        for raw in roles if isinstance(roles, dict) else {}:
            if not isinstance(raw, str):
                continue
            for part in re.split(r"[,，;]", raw):
                name = individual_name(part)
                if name and name not in names:
                    names.append(name)
        # JSON object key order is not paper byline order (old snapshots were
        # often sorted alphabetically). Prefer actual header positions.
        header = str(evidence.raw.get("document_excerpt") or "")[:14000]
        header = re.split(r"\bAbstract\b|\bIntroduction\b", header, maxsplit=1, flags=re.I)[0]
        names.sort(key=lambda name: header.find(name) if name in header else len(header))
    return names


_INSTITUTION = re.compile(r"\b(?:university|universität|institute|institution|school|college|laborator(?:y|ies)|lab|research|inc\.?|ltd\.?|group|KAIST|Meta|NVIDIA|Google|Tencent|Microsoft|Amazon)\b|大学|研究院|研究所", re.I)


def _clean_affiliation(value):
    value = re.sub(r"^\s*affiliation\s*:\s*", "", value, flags=re.I)
    value = re.sub(r"\s+Technical Report\s+(?:No\.?\s*)?[A-Z]{2,12}-\d[\d-]*\s*$", "", value)
    value = re.split(r"\b(?:Email|Correspondence|Corresponding author|Work completed|Abstract)\b\s*:?", value, maxsplit=1, flags=re.I)[0]
    value = re.sub(r"\S+@\S+", "", value).strip(" ,;†‡*∗")
    value = re.sub(r"\s+", " ", value)
    return value if (1 < len(value) <= 180 and "http" not in value
                     and not any(c in value for c in "[]{}©")
                     and value.casefold() not in {"none", "unknown", "n/a"}) else ""


def _header_affiliations(evidence, names):
    """Recover only immediately adjacent, unambiguous old byline text.

    Do not scan references or model-written summaries; do not assign a flat
    list of all paper institutions to every author. Numbered/multi-column
    layouts without a reliable binding are left unknown.
    """
    text = str(evidence.raw.get("document_excerpt") or "")[:14000]
    text = re.split(r"\bAbstract\b|\bIntroduction\b", text, maxsplit=1, flags=re.I)[0]
    positions = []
    for name in names:
        match = re.search(r"(?<!\w)" + r"\s+".join(re.escape(p) for p in name.split()) + r"(?!\w)", text)
        if match:
            positions.append((match.start(), match.end(), name))
    positions.sort()
    # Some old arXiv conversions place a numbered institution block before
    # the title or after all author names. Bind only explicit superscripts to
    # explicit definitions, never by ordering the institution list.
    definition_blocks = text.split("Affiliation:")[1:]
    if positions:
        definition_blocks.append(text[:positions[0][0]])
    numbered = {}
    ambiguous = set()
    for block in definition_blocks:
        block = re.split(r"[†‡*∗]|\bCorresponding author\b", block, maxsplit=1)[0]
        marks = list(re.finditer(r"(?<!\w)([1-9]\d?)\s+(?=[A-Z\u4e00-\u9fff])", block))
        for index, mark in enumerate(marks):
            end = marks[index + 1].start() if index + 1 < len(marks) else len(block)
            value = _clean_affiliation(block[mark.end():end])
            if value and _INSTITUTION.search(value):
                key = mark.group(1)
                if key in numbered and numbered[key] != value:
                    ambiguous.add(key)
                numbered[key] = value
    for key in ambiguous:
        numbered.pop(key, None)
    result = {}
    for index, (_, end, name) in enumerate(positions):
        stop = positions[index + 1][0] if index + 1 < len(positions) else len(text)
        segment = text[end:stop].strip(" ,†‡*∗")
        # Old role-only snapshots sometimes contain only the first/last name.
        # Stop before an intervening byline rather than collecting that other
        # person's institutions. Ambiguous company/name text may lose a fact,
        # but must never invent a cross-person affiliation.
        for boundary in re.finditer(r"(?=\b([A-Z][\w’'.-]+(?:\s+[A-Z][\w’'.-]+){1,3})\s+Affiliation:)", segment):
            if not _INSTITUTION.search(boundary.group(1)):
                segment = segment[:boundary.start()]
                break
        # Superscript indices require an explicit HTML ref binding. Removing
        # them and guessing a nearby institution would be unsafe.
        if segment[:1].isdigit():
            marker = re.match(r"(\d+(?:\s*,\s*\d+)*)", segment)
            indices = re.findall(r"\d+", marker.group())
            if indices and all(key in numbered for key in indices):
                result[name] = list(dict.fromkeys(numbered[key] for key in indices))
            continue
        if segment.startswith("Affiliation:"):
            values = []
            for chunk in segment.split("Affiliation:")[1:]:
                value = _clean_affiliation(chunk)
                if value:
                    values.append(value)
                if re.search(r"\b(?:Email|Correspondence|Work completed)\b", chunk, re.I):
                    break
            if values:
                result[name] = list(dict.fromkeys(values))
        elif "@" in segment and (value := _clean_affiliation(segment)) and _INSTITUTION.search(value):
            result[name] = [value]
    return result


def _valid_fields(values, names):
    people = {name.casefold() for name in names}
    return list(dict.fromkeys(v for raw in values if isinstance(raw, str)
                              and (v := _clean_affiliation(raw)) and v.casefold() not in people))


def merge_byline(evidence, parsed):
    """Enrich a source-owned roster. HTML order must not redefine first author."""
    roster = _byline(evidence) or parsed["authors"]
    evidence.authors = list(roster)
    existing = evidence.raw.get("author_affiliations", {})
    merged = {}
    for name in roster:
        for mapping in (existing, parsed["author_affiliations"]):
            values = mapping.get(name) if isinstance(mapping, dict) else None
            if isinstance(values, list) and (valid := _valid_fields(values, roster)):
                merged[name] = valid
                break
    if merged or existing:
        evidence.raw["author_affiliations"] = merged


def source_authorship(evidence, *, limit=None):
    if evidence.evidence_type not in ORIGIN_EVIDENCE_TYPES:
        return []
    url = primary_material_url(evidence)
    if not url:
        return []
    names = _names(evidence)
    raw_roles = evidence.raw.get("author_roles")
    roles = {}
    for key, value in raw_roles.items() if isinstance(raw_roles, dict) else ():
        if name := individual_name(key):
            roles.setdefault(name, str(value))
    raw_affiliations = evidence.raw.get("author_affiliations")
    affiliations = {}
    for key, values in raw_affiliations.items() if isinstance(raw_affiliations, dict) else ():
        if (name := individual_name(key)) and isinstance(values, list):
            affiliations.setdefault(name, values)
    recovered = _header_affiliations(evidence, names)
    header = re.split(r"\bAbstract\b|\bIntroduction\b", str(evidence.raw.get("document_excerpt") or "")[:14000], maxsplit=1, flags=re.I)[0]
    facts = []
    for index, name in enumerate(names):
        role = roles.get(name, "")
        if role == "第一作者":
            role = "署名首位作者" if evidence.evidence_type == EvidenceType.PRIMARY_PAPER else "公开署名作者/贡献角色未披露"
        elif not role:
            role = ("署名首位作者" if index == 0 else "共同署名作者") if evidence.evidence_type == EvidenceType.PRIMARY_PAPER else "公开署名作者/贡献角色未披露"
            if index == 0 and evidence.evidence_type == EvidenceType.PRIMARY_PAPER and evidence.authors and individual_name(evidence.authors[0]) != name:
                role = "第一位具名作者/贡献角色待核验"
        if "末位作者/资深作者线索" in role:
            role = "末位署名作者（贡献角色未核验）"
        if re.search(r"contributed equally|equal contribution", header, re.I):
            marker = re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)([^A-Za-z]{0,15})", header)
            if marker and re.search(r"[*∗]", marker.group(1)):
                role = "共同第一作者"
        values = affiliations.get(name, [])
        values = _valid_fields(values, names)
        if not values:
            values = _valid_fields(recovered.get(name, []), names)
        facts.append(SourceAuthorship(name, role, tuple(dict.fromkeys(values)), url,
                                      evidence.fingerprint, evidence.source_revision))
    # Priority order is byline order, not alphabetic JSON dictionary order.
    byline_order = {name: index for index, name in enumerate(names)}
    facts.sort(key=lambda fact: ("首位" not in fact.role and "第一" not in fact.role, byline_order[fact.name]))
    return facts if limit is None else facts[:limit]


def candidate_authorship(candidate, *, limit=3):
    from dataclasses import replace
    from .evidence_association import countable_evidence
    from .paper_author_gate import presentation_proof, presentation_roster
    from .researcher_identity import normalized_person_name
    facts = []
    for evidence in candidate.evidence:
        if countable_evidence(candidate, evidence):
            # Bound per work, not across independent primary works. Same names
            # on different works remain distinct source-scoped assertions.
            byline = source_authorship(evidence)
            roster = presentation_roster(evidence)
            if roster:
                # Core contribution is explicit. A collective byline establishes
                # neither an individual's employer nor a first-author ranking.
                byline = [replace(fact, role="核心贡献者；集体署名：" + roster["team"],
                                  source_url=roster["source_url"])
                          if fact.name in roster["contributors"] else fact for fact in byline]
            proof = presentation_proof(evidence)
            if proof:
                matches = [i for i, fact in enumerate(byline) if normalized_person_name(fact.name)
                           == normalized_person_name(proof["author"])]
                if len(matches) == 1:
                    index = matches[0]
                    fact = byline[index]
                    if not fact.affiliations:
                        byline[index] = replace(fact, affiliations=tuple(proof["institutions"]),
                                                source_url=proof["source_url"])
                    if limit and index >= limit and limit > 1:
                        byline.insert(limit - 1, byline.pop(index))
            facts.extend(byline[:limit])
    return facts


class _Node:
    def __init__(self, tag="", attrs=(), parent=None):
        self.tag, self.attrs, self.parent = tag, dict(attrs), parent
        self.children = []

    @property
    def classes(self):
        return set(self.attrs.get("class", "").split())

    def text(self, *, name=False):
        if name and (self.tag == "sup" or self.classes & {"ltx_note", "ltx_role_footnote", "ltx_author_notes", "ltx_affiliation", "ltx_role_affiliation"}):
            return ""
        return " ".join(child.text(name=name) if isinstance(child, _Node) else child for child in self.children).strip()

    def walk(self):
        yield self
        for child in self.children:
            if isinstance(child, _Node):
                yield from child.walk()


class _BylineHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node()
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in {"meta", "link", "img", "br", "hr", "input", "wbr", "source"}:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


FRONT_END = re.compile(
    r'<(?:div|section)\b[^>]*class=["\'][^"\']*\bltx_abstract\b'
    # arXiv puts <span class="ltx_text ltx_ref_title">Abstract</span>
    # inside a navigation link *before* the article and its byline.
    r'|<(?:span|strong|b|h[1-6]|p)\b(?![^>]*\b(?:ltx_ref_title|ltx_tocentry)\b)'
    r'[^>]*>\s*Abstract\s*[:.]?\s*</(?:span|strong|b|h[1-6]|p)>', re.I)


def abstract_boundary(html):
    """The navigation tree may arrive before the article in a separate HTTP chunk."""
    article = re.search(r'<article\b[^>]*\bltx_document\b[^>]*>', html, re.I)
    if not article and re.search(r'<nav\b[^>]*\bltx_(?:TOC|page_navbar)\b', html, re.I):
        return None
    return FRONT_END.search(html, article.end() if article else 0)


def report_title_page(header, expected_title):
    """A standalone masthead immediately before the exact title, not citations."""
    if not expected_title.strip():
        return False
    parser = _BylineHTML()
    parser.feed(header)
    documents = [n for n in parser.root.walk() if n.tag == "article" and "ltx_document" in n.classes]
    if len(documents) != 1:
        return False
    blocks = []
    for node in documents[0].walk():
        if node.tag in {"section", "nav", "aside", "figure"} or node.classes & {"ltx_bibliography", "ltx_abstract"}:
            break
        if node.tag in {"p", "h1", "h2"} and node.text():
            blocks.append(" ".join(node.text().split()).casefold())
            if len(blocks) == 2:
                break
    return blocks == ["technical report", " ".join(expected_title.split()).casefold()]


def numbered_byline(header, *, expected_title=""):
    """Custom title pages: only adjacent author/definition paragraphs above abstract.

    No ordinal guesses. A superscript must have exactly one explicit definition.
    """
    parser = _BylineHTML()
    parser.feed(header)
    blocks = [node for node in parser.root.walk() if node.tag in {"p", "h1", "h2"}]
    def normalized(text):
        return " ".join(text.split()).casefold()
    def tokens(node):
        if node.tag == "sup":
            yield "[" + re.sub(r"\s", "", node.text()) + "]"
        elif node.tag == "br":
            yield "\n"
        elif node.tag not in {"script", "style", "svg"}:
            for child in node.children:
                if isinstance(child, str):
                    yield child.replace("\n", " ")
                else:
                    yield from tokens(child)

    for i in range(1, len(blocks) - 1):
        if expected_title and normalized(blocks[i-1].text()) != normalized(expected_title):
            continue
        if not any(n.tag == "sup" for n in blocks[i].walk()):
            continue
        line = "".join(tokens(blocks[i]))
        defs = {}
        for row in "".join(tokens(blocks[i+1])).splitlines():
            found = re.fullmatch(r"\s*\[([1-9]\d?)\]\s*(.{2,180})", row)
            if found:
                defs.setdefault(found[1], set()).add(_clean_affiliation(found[2]))
        if not defs:
            continue
        names, mapping, roles = [], {}, {}
        for match in re.finditer(r"([^\[\]]+)\[(\d[\d,∗*†‡]*)\]", line):
            name = individual_name(" ".join(match[1].strip(" ,，\n").split()))
            if not name or name in names:
                continue
            names.append(name)
            ids = re.findall(r"\d+", match[2])
            mapping[name] = [next(iter(defs[k])) for k in ids if len(defs.get(k, ())) == 1 and "" not in defs[k]]
            note = blocks[i+2].text() if i+2 < len(blocks) else ""
            if re.search(r"[∗*]", match[2]) and re.search(r"[∗*]\s*equal contribution", note, re.I):
                roles[name] = "共同第一作者"
            if "†" in match[2] and re.search(r"†\s*corresponding author", note, re.I):
                roles[name] = "通讯作者"
        if names and any(mapping.values()):
            return {"authors": names, "author_affiliations": mapping, "author_roles": roles}
    return None


def _numbered_creator(group, node):
    """Inline superscripts, no anchors. Only resolve within this creator."""
    def text(n):
        if isinstance(n, str):
            return n
        if n.tag == "sup":
            return "[" + re.sub(r"\s", "", n.text()) + "]"
        if n.tag == "br":
            return "\n"
        if "ltx_contact_name" in n.classes:
            return ""
        return "".join(text(c) for c in n.children)

    if not any(n.tag == "sup" for n in node.walk()):
        return {}
    definitions = {}
    for aff in group.walk():
        if not aff.classes & {"ltx_affiliation", "ltx_role_affiliation"}:
            continue
        for line in text(aff).splitlines():
            for m in re.finditer(r"\[([1-9]\d?)\]([^\[\]]{2,180})(?=\[|$)", line):
                definitions.setdefault(m[1], set()).add(_clean_affiliation(m[2]))
    result = {}
    for match in re.finditer(r"([^\[\]]+)\[(\d[\d,∗*†‡]*)\]", text(node)):
        person = individual_name(match[1].strip(" ,;，\n"))
        if not person:
            continue
        fields = [definitions.get(idx, set()) for idx in re.findall(r"\d+", match[2])]
        if all(len(f) == 1 and "" not in f for f in fields):
            result[person] = [next(iter(f)) for f in fields]
    return result


def parse_authorship_html(html, *, require_individual_affiliation=False):
    """Parse explicit author containers and affiliation refs, not page prose."""
    parser = _BylineHTML()
    parser.feed(html)
    nodes = list(parser.root.walk())
    by_id = {node.attrs['id']: node for node in nodes if node.attrs.get('id')}
    names, mapping, roles = [], {}, {}
    starred = []
    for node in nodes:
        if "ltx_personname" not in node.classes:
            continue
        ancestor = node.parent
        ignored = False
        while ancestor:
            ignored |= bool(ancestor.classes & {"ltx_bibliography", "ltx_bibitem"}) or ancestor.tag in {"nav", "footer", "script", "style"}
            ancestor = ancestor.parent
        if ignored:
            continue
        group = node.parent
        while group and not group.classes & {"ltx_author", "ltx_creator"}:
            group = group.parent
        numbered = _numbered_creator(group, node) if group else {}
        # An isolated personname is still a byline, but not a license to use
        # all affiliations from the rest of the paper.
        parts = re.split(r"[,，;]", node.text(name=True))
        for part in parts:
            name = _byline_name(part)
            if not name:
                continue
            if name not in names:
                names.append(name)
            if not individual_name(name):
                # Preserve collective signatures and their position in the
                # complete byline, but never turn them into person profiles.
                continue
            if "*" in node.text() or "∗" in node.text():
                # For comma-combined author spans, check this person's token,
                # not another author's asterisk elsewhere in the same node.
                raw_part = next((p for p in re.split(r"[,，;]", node.text()) if individual_name(p) == name), "")
                if "*" in raw_part or "∗" in raw_part:
                    starred.append(name)
            if group:
                author_nodes = [n for n in group.walk() if "ltx_personname" in n.classes]
                own = [n for n in group.walk() if n.classes & {"ltx_affiliation", "ltx_role_affiliation"}]
                if name in numbered:
                    mapping[name] = numbered[name]
                    continue
                # A single comma-joined byline can explicitly share one
                # affiliation. Separate name spans in a mixed group cannot.
                shared = (len(own) == 1 and not re.search(r"\d", group.text())
                          and (len(author_nodes) == 1 or not require_individual_affiliation))
                if ((len(author_nodes) == 1 and len(parts) == 1 or shared)
                        and not any(s.tag == "sup" for n in own for s in n.walk())):
                    values = [_clean_affiliation(part) for n in own for part in n.text().split("\u2003")]
                    mapping[name] = list(dict.fromkeys(v for v in values if v))
                # Resolve numbered affiliations only when the name's own
                # superscript explicitly links to the matching node ID.
                refs = [n.attrs.get("href", "")[1:] for n in node.walk()
                        if n.tag == "a" and n.attrs.get("href", "").startswith("#")]
                # A link somewhere in a combined span is not a link for every author.
                targets = [by_id[ref] for ref in refs if len(parts) == 1 and ref in by_id]
                values = [_clean_affiliation(target.text()) for target in targets
                          if target.classes & {"ltx_affiliation", "ltx_role_affiliation"}
                          or not require_individual_affiliation and _INSTITUTION.search(target.text())]
                if any(values):
                    mapping[name] = list(dict.fromkeys(v for v in values if v))
                if any(re.search(r"\bcorresponding author\b", target.text(), re.I) for target in targets):
                    roles[name] = "通讯作者"
    # citation_* metadata explicitly repeats the author for each institution.
    current = ""
    metadata_names = []
    for node in nodes:
        label = node.attrs.get("name", "").casefold()
        if node.tag == "meta" and label == "citation_author":
            current = _byline_name(node.attrs.get("content", ""))
            if current and current not in metadata_names:
                metadata_names.append(current)
        elif node.tag == "meta" and label == "citation_author_institution" and current:
            value = _clean_affiliation(node.attrs.get("content", ""))
            if value and value not in mapping.setdefault(current, []):
                mapping[current].append(value)
    names = list(dict.fromkeys([*metadata_names, *names]))
    header = re.split(r"\bAbstract\b|\bIntroduction\b", parser.root.text(), maxsplit=1, flags=re.I)[0]
    if re.search(r"(?:contributed equally|equal contribution|equal contributors)", header, re.I):
        for name in starred:
            roles[name] = "共同第一作者" + ("/通讯作者" if roles.get(name) == "通讯作者" else "")
    if not names and not require_individual_affiliation and (end := abstract_boundary(html)):
        fallback = numbered_byline(html[:end.start()])
        if fallback:
            return fallback
    return {"authors": names, "author_affiliations": mapping, "author_roles": roles}
