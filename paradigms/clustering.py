"""将论文级提取结果聚合成技术范式。"""

from __future__ import annotations

from collections import defaultdict

from .models import ParadigmCandidate, ParadigmExtraction
from .mechanism_links import (active_axes, extraction_hints, legacy_labels_agree,
                              mechanism_match, shared_forms, split_key)


def cluster_extractions(extractions: list[ParadigmExtraction]) -> list[ParadigmCandidate]:
    accepted = [item for item in extractions if _passes_initial_gate(item)]
    groups: dict[str, list[ParadigmExtraction]] = defaultdict(list)

    for item in accepted:
        key = item.normalized_key
        best_key = _find_similar_group(item, groups)
        if best_key is None and key in groups:
            key = split_key(key, item.evidence.fingerprint)
        groups[best_key or key].append(item)

    return [_build_candidate(key, items) for key, items in groups.items()]


def _passes_initial_gate(item: ParadigmExtraction) -> bool:
    """只让版本化 Rubric 判定为 deep_dive 的机制进入昂贵证据深挖。"""
    return not initial_gate_reason(item)


def initial_gate_reason(item: ParadigmExtraction) -> str:
    """返回未进入昂贵证据深挖的明确原因；空字符串表示通过。"""
    assessment = item.rubric_assessment
    if not assessment:
        return "缺少版本化 Rubric 结果，不能据模型主观分数进入深挖"
    decision = assessment.get("decision")
    if decision != "deep_dive":
        return str(
            assessment.get("decision_reason")
            or item.rejection_reason
            or "Rubric 未判定进入深挖"
        )
    if not item.canonical_name:
        return "抽取结构不完整：没有形成可归一的技术路线名称"
    if not item.mechanism:
        return "抽取结构不完整：没有抽取出可复核的新机制"
    if not item.problem_shift:
        return "抽取结构不完整：没有说明问题定义或能力边界发生了什么变化"
    return ""


def is_priority_review(item: ParadigmExtraction) -> bool:
    """Priority orders qualified work; it cannot promote an observe result."""
    return (
        item.rubric_assessment.get("decision") == "deep_dive"
        and _has_review_priority(item)
        and not initial_gate_reason(item)
    )


def _has_review_priority(item: ParadigmExtraction) -> bool:
    """Return priority metadata only for already-qualified deep work.

    Discovery ordering and editorial eligibility are deliberately separate:

    - ``origin_priority`` controls queue order and document hydration cost;
    - ``explicit_seed`` only guarantees that a manually supplied record is seen;
    - publisher/researcher priority never promotes an ``observe`` verdict.

    Keeping this rule semantic prevents a historical canary/backfill ID from
    silently becoming an admission override.
    """

    raw = item.evidence.raw or {}
    if bool(raw.get("priority_researcher_match")):
        return True
    return (
        raw.get("publisher_tier") == "established"
        and raw.get("origin_kind")
        in {
            "technical_report",
            "official_model_release",
            "official_research",
            "official_open_source_release",
        }
    )


def _find_similar_group(
    item: ParadigmExtraction,
    groups: dict[str, list[ParadigmExtraction]],
) -> str | None:
    # Resolve work identity before similarity, even if an unrelated group
    # has already claimed the same provisional name.
    for key, members in groups.items():
        for other in members:
            if item.evidence.fingerprint != other.evidence.fingerprint:
                continue
            if (item.normalized_key == other.normalized_key or all(
                    value.evidence.raw.get("origin_kind") != "technical_report" for value in (item, other))):
                return key
    # An indexed report child has a durable execution identity of its own.
    if item.mechanism_id:
        return None
    matches = []
    for key, members in groups.items():
        if any(other.evidence.fingerprint == item.evidence.fingerprint or other.mechanism_id for other in members):
            continue
        if all(_compatible(item, other) for other in members):
            views = [shared_forms(value) for value in [item, *members] if active_axes(value)]
            if views and not set.intersection(*views):
                continue
            matches.append(key)
    return matches[0] if len(matches) == 1 else None


def _compatible(item, other):
    match = mechanism_match(item, other)
    if match in {"axes", "exact", "phrase"}:
        return True
    if active_axes(item) and active_axes(other):
        return False
    return legacy_labels_agree(item, other)


def _build_candidate(
    key: str, items: list[ParadigmExtraction]
) -> ParadigmCandidate:
    lead = max(
        items,
        key=lambda item: float(item.rubric_assessment.get("score", 0.0)),
    )
    evidence = []
    seen = set()
    for item in items:
        if item.evidence.fingerprint not in seen:
            evidence.append(item.evidence)
            seen.add(item.evidence.fingerprint)

    return ParadigmCandidate(
        key=key,
        name=lead.canonical_name,
        route_family=lead.route_family,
        thesis=lead.thesis,
        background=lead.background,
        problem_shift=lead.problem_shift,
        design_philosophy=lead.design_philosophy,
        mechanism=lead.mechanism,
        mechanism_hints=extraction_hints(items),
        technical_explanation=lead.technical_explanation,
        application_value=lead.application_value,
        why_now=lead.why_now,
        novelty_type=lead.novelty_type,
        innovation_types=sorted(
            {
                innovation_type
                for item in items
                for innovation_type in item.innovation_types
            }
        ),
        lineage_parent=lead.lineage_parent,
        lineage_path=[value for value in [lead.lineage_parent, lead.canonical_name] if value],
        keywords=sorted({word for item in items for word in item.keywords}),
        evidence=evidence,
        novelty_score=max(item.novelty_score for item in items),
        solidity_score=max(item.solidity_score for item in items),
        scope_score=max(item.scope_score for item in items),
        incremental_penalty=min(item.incremental_penalty for item in items),
        screening_rubric=lead.rubric_assessment,
        total_score=float(lead.rubric_assessment.get("score", 0.0)),
    )
