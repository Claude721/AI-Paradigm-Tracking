"""As-of paper metadata for investigation. Never an identity or opportunity receipt."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import timedelta
import hashlib
import json
import re

from .landscape import load_landscape
from .models import EvidenceType, _evidence_datetime, technical_evidence_from_dict
from .paper_author_gate import openalex_authorship, team_proofs
from .researcher_identity import normalized_person_name


# Delimit noun-phrase candidates, not research subjects. Do not join across
# punctuation or extract names from authors, URLs, keywords, or affiliations.
_BREAK = frozenset("""
a an and are as at be by can do for from how in into is it of on or our that the
their this to toward towards via we what when where which why with without using
based through under over beyond between across new study approach survey
""".split())
_WORD = re.compile(r"[a-z][a-z0-9]{1,31}\Z")


def _words(text):
    for part in re.findall(r"[\w]+|[^\w\s-]", text.casefold()):
        if part in _BREAK or not _WORD.fullmatch(part):
            yield ""
        else:
            yield part


def phrases(title, summary):
    """A title phrase must also occur verbatim after normalization in the abstract."""
    abstract = " " + " ".join(_words(summary[:2400])) + " "
    run, found = [], set()
    for word in [*_words(title[:400]), ""]:
        if not word:
            # Prefer a complete noun phrase to arbitrary middle fragments.
            for width in range(min(4, len(run)), 1, -1):
                terms = run[-width:]
                phrase = " ".join(terms)
                if len(set(terms)) == width and " " + phrase + " " in abstract:
                    found.add(phrase)
                    break
            run.clear()
            continue
        run.append(word)
    return sorted(found)


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _byline_version(item, members):
    """Bind roster positions to both the original work and its source-owned metadata."""
    from database.origin_state import source_signature
    from .paper_author_gate import OPENALEX_AUTHORSHIP
    return _digest(json.dumps([item.fingerprint, source_signature(item), item.raw.get("arxiv_id"),
                               item.raw.get("author_openalex_map"), item.raw.get("author_affiliations"),
                               item.raw.get(OPENALEX_AUTHORSHIP), item.raw.get("atom_byline"), members],
                              sort_keys=True, ensure_ascii=False))


def byline_index(item, members):
    """Keep verified individual affiliations together, without copying a biography."""
    from .authorship import individual_name, _valid_fields
    if item.evidence_type != EvidenceType.PRIMARY_PAPER:
        return {}
    names = [normalized_person_name(name) for name in item.authors]
    counts = Counter(names)
    indexes = {key: i for i, key in enumerate(names) if key and counts[key] == 1}
    bound = {}
    for member in members:
        key = normalized_person_name(member.get("author", ""))
        if key not in indexes or member.get("status") != "verified":
            continue
        pos = indexes[key]
        if not individual_name(item.authors[pos]):
            continue
        institutions = _valid_fields(member.get("institutions") or [], item.authors)
        if not institutions:
            continue
        entry = {"position": pos, "institutions": institutions}
        author_id = member.get("author_id")
        if isinstance(author_id, str) and re.fullmatch(r"https://openalex\.org/A\d+", author_id):
            entry["author_id"] = author_id
        if pos in bound and bound[pos] != entry:
            bound[pos] = None
        else:
            bound[pos] = entry
    rows = [bound[pos] for pos in sorted(bound) if bound[pos]]
    return {"binding": _byline_version(item, rows), "members": rows} if rows else {}


def observed_byline(item, review):
    """Resolve historical bylines only on the original, unmodified source snapshot."""
    from database.origin_state import source_signature
    from .research_agenda import work_key
    from .authorship import individual_name, _valid_fields
    if not isinstance(review, dict) or not review.get("team_basis") or review.get("representative"):
        return []
    index = review.get("byline_index")
    if (not isinstance(index, dict) or not isinstance(index.get("members"), list)
            or review.get("work_id") != work_key(item)
            or review.get("revision") != (item.source_revision or source_signature(item))
            or index.get("binding") != _byline_version(item, index["members"])):
        return []
    results = []
    for member in index["members"]:
        if not isinstance(member, dict):
            continue
        pos, institutions = member.get("position"), member.get("institutions")
        if (type(pos) is not int or not 0 <= pos < len(item.authors)
                or not (name := individual_name(item.authors[pos]))
                or not isinstance(institutions, list) or not institutions
                or _valid_fields(institutions, item.authors) != institutions):
            continue
        row = {"byline_name": name, "affiliations_on_work": institutions}
        author_id = member.get("author_id")
        if isinstance(author_id, str) and re.fullmatch(r"https://openalex\.org/A\d+", author_id):
            row["author_id"] = author_id
        results.append(row)
    return results


def _existing_terms(registry):
    """Do not rediscover the broad phrases that were used to collect this sample."""
    known = set()
    for topic in [*load_landscape()["domains"], *registry["specialized_topics"]]:
        for query in topic["query_phrases"]:
            words = list(_words(query))
            for start in range(len(words)):
                for end in range(start + 2, len(words) + 1):
                    phrase = " ".join(words[start:end])
                    known.update((phrase, phrase + "s"))
    return known


def watch_terms(item, known):
    """A local question to revisit, never evidence of shared mechanism or adoption."""
    from .research_focus import proposed_method
    if item.evidence_type != EvidenceType.PRIMARY_PAPER:
        return []
    method = proposed_method(item.summary)
    if not method:
        return []
    # A background phrase repeated elsewhere in the abstract is not the
    # proposed operation. A lone two-word topic is too broad for priority.
    return [t for t in phrases(item.title, method.group()) if t not in known and len(t.split()) >= 3]


def watch_peers(items, history, now, registry):
    """Match specific proposals against earlier work, including the reverse recall."""
    from .research_agenda import work_key
    known = _existing_terms(registry)
    index = defaultdict(dict)
    for work, meta in history.items():
        if meta and _evidence_datetime(meta["date"]) <= now:
            for term in meta["terms"]:
                index[term][work] = meta["title"]
    leads, incoming = {}, defaultdict(dict)
    for item in items:
        terms = watch_terms(item, known)
        if not terms:
            continue
        work = work_key(item)
        title = _digest(" ".join(item.title.casefold().split()))
        peers = {term: sorted(key for key, other in index[term].items()
                              if key != work and title != other)[:2]
                 for term in terms if len(index[term]) <= max(3, len(history) // 100)}
        leads[item.fingerprint] = dict(terms=terms, prior={k: v for k, v in peers.items() if v})
        if not item.raw.get("rotation_revision"):
            for term in terms:
                incoming[term][work] = title
    for item in items:
        lead = leads.get(item.fingerprint)
        if not lead or not item.raw.get("rotation_revision"):
            continue
        work = work_key(item)
        title = _digest(" ".join(item.title.casefold().split()))
        lead["recalled_by"] = sorted({key for term in lead["terms"] for key, other in incoming[term].items()
                                     if key != work and title != other})[:2]
    return leads


def _metadata(item):
    from .research_agenda import work_key
    if item.evidence_type != EvidenceType.PRIMARY_PAPER or not item.title.strip() or not item.authors:
        return None
    work = work_key(item)
    date = _evidence_datetime(item.published_at)
    if (not date or not re.fullmatch(
            r"arxiv:\d{4}\.\d{4,5}|doi:10\.\d+/[^\s?#]+|openalex:https://openalex\.org/W\d+", work)):
        return None
    first = normalized_person_name(item.authors[0])
    if not first:
        return None
    byline = _digest("\n".join(normalized_person_name(n) for n in item.authors))
    return work, dict(title=_digest(" ".join(item.title.casefold().split())), first=_digest(first), byline=byline,
                      date=date.isoformat(), terms=phrases(item.title, item.summary))


def _merge(records, work, value):
    """One vote per work. Quarantine conflicting mirrors within a snapshot."""
    if work not in records:
        records[work] = value
        return
    old = records[work]
    if not old or any(old[k] != value[k] for k in ("title", "byline")) or (
            _evidence_datetime(old["date"]).date() != _evidence_datetime(value["date"]).date()):
        records[work] = None
        return
    old["date"] = min(old["date"], value["date"])
    old["terms"] = sorted(set(old["terms"]) & set(value["terms"]))
    if "team" in value:
        old["team"] = value["team"] if old.get("team", value["team"]) == value["team"] else None


def snapshot(origins, reference, registry):
    """Index source-owned graph bindings even if the work was never selected."""
    from .research_agenda import collaboration_keys, roster_hints, work_domains
    records = {}
    for raw in origins:
        try:
            if raw.get("evidence_type") != EvidenceType.PRIMARY_PAPER.value:
                continue
            item = technical_evidence_from_dict(raw)
            entry = _metadata(item)
            if not entry or _evidence_datetime(item.published_at) > reference:
                continue
            work, value = entry
            if item.source == "openalex" or "openalex" in (item.raw.get("also_seen_on") or ()):
                value["team"] = None  # a later negative graph observation supersedes an old one
                proof = openalex_authorship(item)
                if proof and proof.get("binding") != "same_work_graph":
                    members = list(team_proofs(item, proof))
                    value["team"] = dict(
                        ids=sorted({p["author_id"] for p in members}),
                        pairs=sorted({k for p in members for k in collaboration_keys(item, p)}),
                        hints=sorted({h for p in members for h in roster_hints(item, p["author"])}),
                        domains=sorted(work_domains(item, registry)))
            _merge(records, work, value)
        except (TypeError, ValueError, KeyError, AttributeError, IndexError):
            continue  # Unusable historical metadata cannot block a current investigation.
    return records


def fold(history, records):
    """Only an identical bibliographic record may retain a prior graph observation."""
    for work, record in records.items():
        prior = history.get(work)
        if (prior and record and "team" not in record and prior.get("team")
                and all(prior[k] == record[k] for k in ("title", "byline", "date"))):
            record = {**record, "team": prior["team"]}
        history[work] = record


def investigate(items, history, now, days, registry):
    """Find repeated, relatively specific terms. Counts reflect this sample only."""
    current = {}
    for item in items:
        try:
            if entry := _metadata(item):
                _merge(current, *entry)
        except (TypeError, ValueError, KeyError, AttributeError, IndexError):
            continue
    cutoff = now - timedelta(days=days)
    start = cutoff - timedelta(days=days)
    indexes = [defaultdict(set), defaultdict(set)]
    corpus = {**history, **current}
    population = [0, 0]
    for work, meta in corpus.items():
        if not meta:
            continue
        date = _evidence_datetime(meta["date"])
        if not start < date <= now:
            continue
        period = 0 if date > cutoff else 1
        population[period] += 1
        for term in meta["terms"]:
            indexes[period][term].add(work)
    recent, past = indexes
    cohorts = {}
    known = _existing_terms(registry)
    for term, works in recent.items():
        if term in known or not 3 <= len(works) <= max(3, population[0] // 100):
            continue
        if len({corpus[w]["title"] for w in works}) != len(works) or len({corpus[w]["first"] for w in works}) < 2:
            continue
        cohorts[term] = {"recent": len(works), "previous": len(past[term]) if population[1] else None}
    by_work = defaultdict(list)
    for term in sorted(cohorts):
        for work in recent[term] & current.keys():
            by_work[work].append(term)
    teams = defaultdict(set)
    for work, meta in history.items():
        if not meta or not (team := meta.get("team")):
            continue
        for key in [*team["ids"], *team["pairs"], *team["hints"]]:
            for tag in team["domains"]:
                teams[key, tag].add(work)
            for term in meta["terms"]:
                if term in cohorts:
                    teams[key, "term:" + term].add(work)
    return by_work, teams, dict(reference_time=now.isoformat(), window_days=days, registry=registry["version"],
                                recent_papers=population[0], previous_papers=population[1],
                                terms={t: cohorts[t] for t in sorted(cohorts)})


def investigation_topics(rows):
    """Only specific phrases shared by multiple currently verified works."""
    works = defaultdict(set)
    for row in rows:
        if not row.get("team_basis") or row.get("representative"):
            continue
        for term in row.get("observed_terms", ()):
            if len(term.split()) >= 3:
                works[term].add(row["work_id"])
    return sorted(term for term, ids in works.items() if len(ids) >= 2)
