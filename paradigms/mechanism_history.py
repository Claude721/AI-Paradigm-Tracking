"""As-of technical questions. No past verdict is evidence for a different work."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json

from .evidence_association import _ids, countable_evidence, support_revision
from .mechanism_links import active_hints, axis_forms, mechanism_axes
from .models import ORIGIN_EVIDENCE_TYPES, primary_material_url
from .rubric import load_rubric, valid_saved_screening

_STAGE = "mechanism-history-v1"


def _answers(assessment):
    """Only public common criterion IDs and legal discrete answers may travel."""
    rubric = load_rubric()
    if assessment.get("version") != rubric["version"]:
        return {}
    options = {q["id"]: q["options"] for q in rubric["common_criteria"]}
    return {r["criterion_id"]: r["answer"] for r in assessment.get("answers", ())
            if isinstance(r, dict) and isinstance(r.get("criterion_id"), str)
            and isinstance(r.get("answer"), str) and r["answer"] in options.get(r["criterion_id"], {})}


def _source(item, axes, functional_axes=None):
    from .research_agenda import work_key
    return dict(fingerprint=item.fingerprint, revision=support_revision(item), work=work_key(item),
                url=primary_material_url(item), identifiers=dict(_ids(item)), axes=mechanism_axes(axes),
                evidence_type=item.evidence_type.value,
                functional_axes=mechanism_axes(functional_axes))


def _save(conn, campaign, kind, key, revision, assessment, sources, *, child="", prior_questions=None,
          freshness_deferred=False):
    if not campaign or not revision:
        return
    identity = [campaign, kind, key, revision, child]
    signature = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
    data = dict(campaign=campaign, kind=kind, key=key, revision=revision, child=child,
                version=assessment.get("version"), decision=assessment.get("decision"),
                answers=_answers(assessment), sources=sources)
    if prior_questions:
        data["prior_questions"] = prior_questions
    if freshness_deferred:
        data["freshness_deferred"] = True
    conn.execute("""INSERT OR IGNORE INTO research_stage_cache
        (stage,input_signature,result_json,created_at)
        SELECT ?,?,?,? FROM research_campaigns
        WHERE campaign_id=? AND status NOT IN ('delivered','superseded')""",
        (_STAGE, signature, json.dumps(data, ensure_ascii=False), datetime.now(timezone.utc).isoformat(), campaign))


def save_screening(conn, campaign, extraction, history=None):
    """Called inside the same transaction as the source revision CAS."""
    item = extraction.evidence
    assessment = extraction.rubric_assessment
    if not valid_saved_screening(vars(extraction)) or assessment.get("answer_coverage") != 1:
        return
    source = _source(item, extraction.mechanism_axes, extraction.functional_axes)
    # A second observation may also fall short of a route. Freeze the link
    # here so an offline audit never has to consult a later edition.
    questions = (history.for_sources([source]) if history is not None
                 and assessment["decision"] == "observe" else [])
    # Also remember explicit later decisions, so an old observation cannot
    # win forever against a newer assessment of the same work.
    _save(conn, campaign, "origin", item.fingerprint, item.source_revision, assessment,
          [source], child=extraction.mechanism_id, prior_questions=questions)


def save_review(conn, campaign, kind, revision, candidate):
    """Only closed judgments; an input snapshot is not a synthesis result."""
    assessment = candidate.rubric_assessment
    expected = {"reportable": {"report"}, "observe": {"observe"}, "rejected": {"reject"}}
    if candidate.freshness_assessment.get("decision") == "defer":
        # The weekly date gate can park a technically accepted direction.
        expected["observe"].add("report")
    if (candidate.status not in expected or assessment.get("stage") != "final"
            or assessment.get("decision") not in expected[candidate.status]
            or assessment.get("answer_coverage") != 1 or not candidate.mechanism_origin_support
            or len(_answers(assessment)) != len(load_rubric()["common_criteria"])):
        return
    hints = active_hints(candidate)
    sources = [_hinted_source(i, hints) for i in candidate.evidence
               if i.evidence_type in ORIGIN_EVIDENCE_TYPES and countable_evidence(candidate, i)]
    # The deep checkpoint may be committed before the weekly editor runs.
    # Use the frozen batch clock, never today's publication window.
    deferred = False
    if assessment["decision"] == "report" and len(sources) == 1:
        from .models import assess_candidate_freshness
        window = conn.execute("SELECT reference_time,ordinary_days FROM research_campaigns WHERE campaign_id=?",
                              (campaign,)).fetchone()
        if window:
            deferred = assess_candidate_freshness(candidate, reference_time=datetime.fromisoformat(window[0]),
                                                  window_days=window[1])["decision"] == "defer"
    _save(conn, campaign, kind, candidate.key, revision, assessment, sources, freshness_deferred=deferred)


def _hinted_source(item, hints):
    hint = hints.get(item.fingerprint, {})
    return _source(item, hint.get("axes"), hint.get("functional_axes"))


def records(conn, *, before=None, campaign=None, include_running=False, include_archived_origins=False):
    """Use the exact completed manifest revision. Never consult today's route for replay."""
    if before is None and campaign is None:
        raise ValueError("缺少研究批次或截止时间")
    status = "c.status='delivered'"
    if include_running and campaign:
        status = "c.status!='superseded' AND w.kind='origin'"
    scope, args = ("c.campaign_id=?", (campaign,)) if campaign is not None else (
        "julianday(c.reference_time)<julianday(?) AND julianday(c.updated_at)<julianday(?)",
        (before.isoformat(), before.isoformat()))
    if include_archived_origins and campaign is None:
        # A later run can retire an interrupted campaign long after SUB
        # committed its judgment. Only the matching completed origin is
        # reusable. This never creates a publication or a completed MAIN.
        status = """(c.status='delivered' OR (c.status='superseded' AND w.kind='origin'))"""
        scope = """julianday(c.reference_time)<julianday(?) AND
            julianday(CASE WHEN c.status='superseded' THEN s.created_at ELSE c.updated_at END)<julianday(?)"""
    rows = conn.execute(f"""SELECT c.reference_time, s.result_json, s.input_signature FROM research_stage_cache s
        JOIN research_campaigns c ON c.campaign_id=json_extract(s.result_json,'$.campaign')
        JOIN campaign_work w ON w.campaign_id=c.campaign_id AND w.kind=json_extract(s.result_json,'$.kind')
          AND w.object_key=json_extract(s.result_json,'$.key')
          AND w.input_revision=json_extract(s.result_json,'$.revision')
        WHERE s.stage=? AND {status} AND w.status='completed'
          AND w.reason!='superseded_by_completed_deep' AND {scope}
        ORDER BY julianday(c.reference_time),c.campaign_id,s.input_signature""", (_STAGE, *args))
    for stamp, payload, signature in rows:
        row = json.loads(payload)
        identity = [row.get(k) for k in ("campaign", "kind", "key", "revision", "child")]
        if (not all(isinstance(value, str) for value in identity)
                or signature != hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
                or not isinstance(row.get("version"), str) or row.get("decision") not in
                ("observe", "report", "deep_dive", "reject")
                or not isinstance(row.get("answers"), dict) or not isinstance(row.get("sources"), list)
                or not isinstance(row.get("prior_questions", []), list)
                or any(not _valid_source(source) for source in row["sources"])):
            continue
        yield {**row, "reference_time": stamp}


def _valid_source(source):
    return (isinstance(source, dict)
            and all(isinstance(source.get(k), str) for k in ("fingerprint", "work", "url", "revision"))
            and isinstance(source.get("identifiers"), dict)
            and all(isinstance(v, str) for v in source["identifiers"].values())
            and source.get("axes") == mechanism_axes(source.get("axes")))


def _tokens(source):
    return ({(key, source[key]) for key in ("fingerprint", "work", "url") if source.get(key)}
            | set(source["identifiers"].items()))


class MechanismHistory:
    """An index of outstanding questions, loaded once per research stream."""

    @classmethod
    def load(cls, conn, before, *, running_campaign=None):
        latest = {}
        for row in records(conn, before=before, include_archived_origins=True):
            latest[row["kind"] == "origin", row["key"], row["child"]] = row
        if running_campaign:
            for row in records(conn, campaign=running_campaign, include_running=True):
                latest[True, row["key"], row["child"]] = row
        ids = sorted({s["fingerprint"] for row in latest.values() for s in row["sources"]})
        current = {}
        for offset in range(0, len(ids), 256):
            chunk = ids[offset:offset + 256]
            marks = ",".join("?" for _ in chunk)
            current.update(conn.execute(f"""SELECT fingerprint,source_signature
                FROM origin_research_state WHERE fingerprint IN ({marks})""", chunk))
        return cls(latest.values(), current)

    def __init__(self, rows, current):
        self.by_object = defaultdict(list)
        self.work_identities = []
        version = load_rubric()["version"]
        for row in sorted(rows, key=lambda value: datetime.fromisoformat(value["reference_time"])):
            self.work_identities.extend(source for source in row["sources"]
                                        if current.get(source["fingerprint"]) == source["revision"])
            if row["version"] != version or row["decision"] == "reject":
                continue
            if row["kind"] == "origin" and row["decision"] != "observe":
                continue
            for source in row["sources"]:
                if not source["url"] or current.get(source["fingerprint"]) != source["revision"]:
                    continue
                for axes in axis_forms(source):
                    self.by_object[axes[0]].append((axes, row, source))

    def questions(self, candidate):
        hints = active_hints(candidate)
        if not hints:
            return []
        sources = [_hinted_source(item, hints)
                   for item in candidate.evidence if item.evidence_type in ORIGIN_EVIDENCE_TYPES]
        return self.for_sources(sources)

    def for_sources(self, sources):
        """One latest example per question type per input. No imported evidence."""
        seen = set().union(*(_tokens(source) for source in sources))
        links = {}
        for source in sources:
            matches = {}
            for axes in axis_forms(source):
                for prior, row, old in self.by_object.get(axes[0], ()):
                    identity = (row["campaign"], row["kind"], row["key"], row["child"], old["fingerprint"])
                    if axes[1] != prior[1] and axes[2] != prior[2]:
                        continue
                    if identity not in matches or (axes == prior and matches[identity][0] != matches[identity][1]):
                        matches[identity] = (axes, prior, row, old)
            for axes, prior, row, old in sorted(matches.values(), key=lambda hit: datetime.fromisoformat(hit[2]["reference_time"])):
                if seen & _tokens(old):
                    continue
                if prior == axes:
                    relation = "earlier_observation" if row["decision"] == "observe" else "similar_mechanism"
                elif prior[1] == axes[1]:
                    relation = "different_signal"
                elif prior[2] == axes[2]:
                    relation = "different_operation"
                else:
                    continue
                questions = follow_up_questions(row["answers"])
                links[source["fingerprint"], relation] = dict(
                    fingerprint=source["fingerprint"], revision=source["revision"], axes=source["axes"],
                    relation=relation, questions=questions, prior_campaign=row["campaign"],
                    prior_stage=row["kind"], prior_key=row["key"], prior_revision=old["revision"],
                    matched_via="terms" if (axes == axis_forms(source)[0] and prior == axis_forms(old)[0]) else "function",
                    prior_child=row["child"], prior_axes=old["axes"],
                    prior_url=old["url"], prior_time=row["reference_time"])
        return [links[k] for k in sorted(links)]


def follow_up_questions(answers):
    """A known limitation can be just as useful as a missing answer."""
    return sorted(k for k, v in answers.items() if v in ("unknown", "partial")
                  or (k == "controlled_validation" and v in ("result_only", "none"))
                  or (k == "cross_context_transfer" and v == "single_context_only"))


def changed_answers(previous, current):
    """A changed rubric answer is a research revision, not a publication event."""
    if (not previous or previous["key"] != current["key"] or previous["version"] != current["version"]
            or previous["kind"] == "origin" or current["kind"] == "origin"):
        return {}
    def originals(row):
        return {(s["fingerprint"], s["revision"]): s["url"] for s in row["sources"]
                if s["fingerprint"] and s["revision"] and s["url"]}
    older, newer = originals(previous), originals(current)
    shared = older.keys() & newer.keys()
    if not shared:
        return {}
    changes = {k: {"before": v, "after": current["answers"][k]}
               for k, v in previous["answers"].items()
               if k in current["answers"] and current["answers"][k] != v}
    if not changes:
        return {}
    return dict(prior_time=previous["reference_time"], prior_decision=previous["decision"],
                current_decision=current["decision"], changes=changes,
                shared_materials=sorted({newer[k] for k in shared}),
                prior_only_materials=sorted({older[k] for k in older.keys() - shared}),
                current_only_materials=sorted({newer[k] for k in newer.keys() - shared}))


def prompt_questions(candidate, visible):
    """No previous article, name, answer, link, ID or untrusted prose reaches MAIN."""
    if not candidate.mechanism_questions:
        return ""
    legal = {q["id"] for q in load_rubric()["common_criteria"]}
    hints = active_hints(candidate)
    usable = {candidate.evidence[i].fingerprint for i in visible}
    checks, questions = set(), set()
    for link in candidate.mechanism_questions:
        if not isinstance(link, dict) or not isinstance(link.get("fingerprint"), str):
            continue
        fp = link["fingerprint"]
        hint = hints.get(fp)
        if (not hint or fp not in usable or link.get("revision") != hint["revision"]
                or not hint.get("axes") or link.get("axes") != hint["axes"]
                or link.get("relation") not in ("earlier_observation", "similar_mechanism",
                                                 "different_signal", "different_operation")):
            continue
        checks.add(link["relation"])
        if isinstance(link.get("questions"), list):
            questions.update(k for k in link["questions"] if isinstance(k, str) and k in legal)
    if not checks:
        return ""
    guidance = ["核对机制是否可执行，给出一个能够推翻解释的结果。"]
    if "different_operation" in checks:
        guidance.append("具体是哪一步操作造成差异，替换操作后结果是否仍成立？")
    if "different_signal" in checks:
        guidance.append("驱动信号来自哪里，替换信号后能力是否仍成立？")
    if "controlled_validation" in questions:
        guidance.append("对照实验是否单独改变了被归因的步骤？")
    if "cross_context_transfer" in questions:
        guidance.append("换任务或环境后，哪些能力有实测支持？")
    if questions:
        guidance.append("重点复核以下适用题的证据缺口：" + "、".join(sorted(questions)) + "。")
    return "\n【本轮待核对问题】" + "".join(guidance) + "只用本轮展开原文作答。问题本身不构成证据，不能推断有其他论文或已有承接。"
