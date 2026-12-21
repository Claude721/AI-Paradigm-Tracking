"""为范式补齐学术、复现、社区和人物证据。"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
from difflib import SequenceMatcher

import config
from sources.paradigm_evidence_source import CommunityEvidenceClient
from sources.semantic_scholar_source import SemanticScholarClient
from sources.researcher_profile_source import ResearcherProfileClient, _seed_profiles
from sources.arxiv_document_source import ArxivDocumentClient
from sources.secondary_page_source import SecondaryPageReader
from sources.direction_signal_source import DirectionSignalClient
from sources.work_evidence_cache import WorkEvidenceCache
from runtime_clock import observation_now

from .models import (
    ORIGIN_EVIDENCE_TYPES,
    EvidenceType,
    ParadigmCandidate,
    TechnicalEvidence,
    material_metric_signature,
    nonnegative_number,
    scrub_ephemeral_evidence,
    is_verified_substantive_discussion,
)
from .researcher_identity import merge_researcher_profiles, record_identity_observation, profile_bound_to_work
from .async_utils import gather_scoped
from .search_receipts import blocking_searches, record_search
from .evidence_association import references_origin, countable_evidence, VERSION as ASSOCIATION_VERSION
from .propagation import certify_diffusion, verified_diffusion, work_reference

logger = logging.getLogger(__name__)


class EvidenceEnricher:
    def __init__(self, concurrency: int = 4, *, budget_store=None):
        self.concurrency = max(concurrency, 1)
        self.semantic_scholar = SemanticScholarClient()
        self.community = CommunityEvidenceClient(budget_store=budget_store)
        self.researchers = ResearcherProfileClient()
        self.documents = ArxivDocumentClient()
        self.secondary_pages = SecondaryPageReader()
        self.direction_signals = DirectionSignalClient()
        self.work_evidence = WorkEvidenceCache()

    async def preflight_community(self, candidate, deadline=float("inf")):
        """Same work-bound query path before selection and during deep work."""
        if not hasattr(self, "work_evidence"):
            self.work_evidence = WorkEvidenceCache()
        await self.work_evidence.attach(candidate, self.community,
            pages=self.secondary_pages, deadline=deadline)
        if stories := getattr(self, "paper_stories", None):
            # A resumed deep run may not have executed selection in this process.
            await stories.collect([candidate], deadline)
            stories.attach(candidate)
            certify_diffusion(candidate)
        return []  # Results/receipts are already attached, including partials.

    async def run(
        self,
        candidates: list[ParadigmCandidate],
        supporting: list[TechnicalEvidence],
    ) -> list[ParadigmCandidate]:
        semaphore = asyncio.Semaphore(self.concurrency)

        async def enrich_one(candidate: ParadigmCandidate) -> ParadigmCandidate:
            async with semaphore:
                self._attach_support(candidate, supporting)
                await self._external_enrichment(candidate)
                return candidate

        result = await gather_scoped(*(enrich_one(candidate) for candidate in candidates))
        if config.PARADIGM_DIRECTION_SIGNALS_ENABLED:
            await self.direction_signals.attach(result)
        return result

    async def hydrate_priority_origins(
        self, evidence: list[TechnicalEvidence]
    ) -> dict[str, int]:
        """在初筛前只补水高势能原点，避免摘要信息不足误杀关键节点。"""
        from .publication import report_preview
        from .research_focus import receipt_current
        targets = [
            item
            for item in evidence
            if nonnegative_number(item.raw.get("origin_priority", 0)) >= 2
            or item.raw.get("explicit_seed")
            or report_preview(item)
            or (item.evidence_type == EvidenceType.PRIMARY_PAPER and receipt_current(item)
                and item.raw["research_focus"].get("decision") == "research"
                and any(b.get("kind") in {"work_bound_news", "external_action", "multiple_public_posts"}
                        for b in item.raw["research_focus"].get("basis", []) if isinstance(b, dict)))
        ]
        semaphore = asyncio.Semaphore(self.concurrency)

        async def hydrate_one(item: TechnicalEvidence) -> bool:
            async with semaphore:
                try:
                    coverage = await self.documents.hydrate(item)
                except Exception as exc:
                    logger.warning(
                        "高优先级原点正文补水异常 [%s]: %s",
                        item.title,
                        exc,
                    )
                    return False
                return bool(item.raw.get("document_excerpt")) and not any(
                    "失败" in value for value in coverage.values()
                )

        results = await asyncio.gather(*(hydrate_one(item) for item in targets))
        return {
            "priority_origin_targets": len(targets),
            "priority_origin_hydrated": sum(results),
            "priority_origin_hydration_failed": len(targets) - sum(results),
        }

    async def refresh(
        self,
        candidates: list[ParadigmCandidate],
        supporting: list[TechnicalEvidence],
    ) -> list[ParadigmCandidate]:
        """只保留本周出现新讨论/实现的历史候选，不重复跑学术身份接口。"""
        semaphore = asyncio.Semaphore(self.concurrency)

        async def refresh_one(candidate: ParadigmCandidate) -> ParadigmCandidate | None:
            async with semaphore:
                candidate.excluded_evidence.extend(item for item in candidate.evidence if not countable_evidence(candidate, item))
                candidate.evidence = [item for item in candidate.evidence if countable_evidence(candidate, item)]
                previous = {
                    item.fingerprint: copy.deepcopy(item)
                    for item in candidate.evidence
                }
                self._attach_support(candidate, supporting)
                try:
                    if config.PARADIGM_RESEARCH_FOCUS_ENABLED:
                        await self.preflight_community(candidate)
                    else:
                        candidate.evidence.extend(await self.community.search(candidate))
                    candidate.community_coverage = {
                        **self.community.coverage(),
                        **candidate.community_coverage,
                    }
                except Exception as exc:
                    logger.warning("历史范式社区刷新失败 [%s]: %s", candidate.name, exc)
                    record_search(candidate, "community_runtime", "failed", reason=type(exc).__name__)
                    # CommunityEvidenceClient already isolates ordinary GitHub/
                    # HN/Tavily/Reddit/X failures and records their coverage.
                    # Reaching this boundary means the whole refresh operation
                    # failed structurally; returning None would falsely mean
                    # “checked successfully, no new uptake”.
                    raise RuntimeError(
                        f"社区刷新结构性失败: {type(exc).__name__}"
                    ) from exc
                candidate.evidence = _dedupe_evidence(
                    candidate.evidence, route_key=candidate.key
                )
                await self.secondary_pages.read(candidate)
                certify_diffusion(candidate)
                if blocking_searches(candidate, allow_partial=getattr(self, "allow_partial_sources", False)):
                    # Return the incomplete object, not None (which means a
                    # successful no-update judgment). The scheduler partitions
                    # these objects before synthesis or completion receipts.
                    return candidate
                from .rubric import load_rubric
                saved_version = candidate.rubric_assessment.get("version")
                changed = bool(saved_version and saved_version != load_rubric()["version"])
                for item in candidate.evidence:
                    prior = previous.get(item.fingerprint)
                    if prior is None:
                        # A title-only discussion or same-name repository is
                        # a lead, not yet a reason to rewrite the route.
                        if (_new_evidence_requires_synthesis(item) or verified_diffusion(candidate, item)
                                or item.raw.get("indexed_discovery_only") and work_reference(candidate, item)):
                            changed = True
                        continue
                    if (item.source == "read-web-article"
                            and prior.raw.get("indexed_discovery_only")
                            and not item.raw.get("indexed_discovery_only")):
                        # Reading an old index lead is genuinely new research
                        # material even when search counters have not changed.
                        changed = True
                        continue
                    if (prior.raw.get("indexed_discovery_only")
                            and verified_diffusion(candidate, item)):
                        # A confirmed post replaces a locator, even without
                        # counters. This is new coverage, not metric growth.
                        changed = True
                        continue
                    if item.raw.get("indexed_discovery_only") and not is_verified_substantive_discussion(prior, route_key=candidate.key):
                        continue
                    if all(
                        nonnegative_number(item.metrics.get(key, 0))
                        == nonnegative_number(prior.metrics.get(key, 0))
                        for key in _UPTAKE_METRIC_KEYS
                    ):
                        continue
                    baseline = prior.raw.get("metric_baseline")
                    if not isinstance(baseline, dict):
                        baseline = prior.metrics
                    delta = _positive_metric_delta(item.metrics, baseline)
                    item.raw["metric_baseline"] = {
                        key: nonnegative_number(value)
                        for key, value in baseline.items()
                        if key in _UPTAKE_METRIC_KEYS
                    }
                    if _material_metric_growth(
                        item, prior, delta, route_key=candidate.key, diffusion=verified_diffusion(candidate, item)
                    ):
                        item.raw["metric_delta"] = delta
                        item.raw["metric_delta_observed_at"] = (
                            observation_now().isoformat()
                        )
                        item.raw["metric_baseline"] = {
                            key: nonnegative_number(value)
                            for key, value in item.metrics.items()
                            if key in _UPTAKE_METRIC_KEYS
                        }
                        changed = True
                if not changed:
                    return None
                _attach_social_profiles(candidate)
                return candidate

        refreshed = await gather_scoped(*(refresh_one(item) for item in candidates))
        result = [item for item in refreshed if item is not None]
        if config.PARADIGM_DIRECTION_SIGNALS_ENABLED:
            await self.direction_signals.attach(result)
        return result

    async def _external_enrichment(self, candidate: ParadigmCandidate) -> None:
        candidate.excluded_evidence.extend(item for item in candidate.evidence if not countable_evidence(candidate, item))
        candidate.evidence = [item for item in candidate.evidence if countable_evidence(candidate, item)]
        candidate.community_search_receipts.pop("community_runtime", None)
        candidate.community_coverage.pop("community_runtime", None)
        lead = candidate.evidence[0]
        document_coverage = await self.documents.hydrate(lead)
        candidate.community_coverage = {
            **candidate.community_coverage,
            **document_coverage,
        }
        for repository in lead.raw.get("github_repositories", []) or []:
            candidate.evidence.append(
                _official_repository_evidence(lead, str(repository))
            )
        async def scholarly_enrichment():
            provider = "semantic_scholar"
            if not config.SEMANTIC_SCHOLAR_ENABLED:
                record_search(candidate, provider, "disabled", reason="disabled_by_config")
                return None, []
            if not config.SEMANTIC_SCHOLAR_API_KEY:
                record_search(candidate, provider, "not_configured", reason="no_approved_key")
                return None, []
            record_search(candidate, provider, "not_executed", reason="query_pending")
            try:
                result = await self.semantic_scholar.enrich_paper(lead)
                record_search(candidate, provider, "completed", count=int(result[0] is not None))
                return result
            except asyncio.CancelledError:
                record_search(candidate, provider, "not_executed", reason="query_interrupted")
                raise
            except Exception as exc:
                record_search(candidate, provider, "failed", reason=type(exc).__name__)
                logger.warning("Semantic Scholar 增强失败 [%s]: %s", candidate.name, type(exc).__name__)
                return None, []

        results = await asyncio.gather(
            scholarly_enrichment(),
            self.preflight_community(candidate) if config.PARADIGM_RESEARCH_FOCUS_ENABLED else self.community.search(candidate),
            return_exceptions=True,
        )
        scholarly, community = results
        if not isinstance(scholarly, Exception):
            citation_evidence, profiles = scholarly
            if citation_evidence and int(
                citation_evidence.metrics.get("citations", 0) or 0
            ) > 0:
                candidate.evidence.append(citation_evidence)
            candidate.researchers = _merge_profiles(candidate.researchers, profiles)
        if not isinstance(community, Exception):
            candidate.evidence.extend(community)
            candidate.community_coverage = {
                **self.community.coverage(),
                **candidate.community_coverage,
            }
        else:
            record_search(candidate, "community_runtime", "failed", reason=type(community).__name__)
            logger.warning("社区证据增强失败 [%s]: %s", candidate.name, type(community).__name__)
            candidate.community_coverage = {
                **self.community.coverage(),
                **candidate.community_coverage,
                "community_runtime": (
                    f"社区证据总入口发生结构性异常：{type(community).__name__}"
                ),
            }
        candidate.evidence = _dedupe_evidence(
            [item for item in candidate.evidence if countable_evidence(candidate, item)], route_key=candidate.key
        )
        await self.secondary_pages.read(candidate)
        certify_diffusion(candidate)
        if blocking_searches(candidate, allow_partial=getattr(self, "allow_partial_sources", False)):
            return  # Never pay for downstream judgments on incomplete inputs.
        _attach_social_profiles(candidate)

    async def enrich_people(self, candidates):
        """Optional identity I/O runs AFTER the technical checkpoint is saved."""
        async def enrich_one(candidate):
            origins = [item for item in candidate.evidence
                            if item.evidence_type in ORIGIN_EVIDENCE_TYPES
                            and countable_evidence(candidate, item)]
            if not origins:
                return
            # Share the existing key-person allowance across source works,
            # rather than always spending it on the first co-cluster member.
            for primary in origins[:config.PARADIGM_KEY_RESEARCHER_LIMIT]:
                try:
                    if len(origins) == 1:
                        candidate.researchers = await self.researchers.enrich(primary, candidate.researchers)
                    else:
                        candidate.researchers = await self.researchers.enrich(primary, candidate.researchers, limit=1)
                except Exception as exc:
                    try:
                        seeds = _seed_profiles(primary, [], 1)
                    except Exception as seed_error:
                        seeds = []
                        candidate.community_coverage["researcher_seed"] = "本原点身份种子结构异常：" + type(seed_error).__name__
                    for seed in seeds:
                        profile = next((p for p in candidate.researchers
                                        if p.name == seed.name and profile_bound_to_work(p, primary)), None)
                        if profile is None:
                            profile = seed
                            candidate.researchers.append(profile)
                        record_identity_observation(profile, "identity_runtime", "failed", url=primary.url, reason=type(exc).__name__)
                        profile.identity_search_status = "partial" if profile.public_contacts else "failed"
                        profile.contact_search_status = "partial" if profile.public_contacts else "failed"
                    candidate.community_coverage["researcher_attribution"] = "人物补充检索未成功：" + type(exc).__name__
                    logger.warning("人物补充未完成 [%s]: %s", candidate.name, type(exc).__name__)
            _attach_social_profiles(candidate)
        await gather_scoped(*(enrich_one(candidate) for candidate in candidates))
        return candidates

    @staticmethod
    def finalize(candidates: list[ParadigmCandidate]) -> list[ParadigmCandidate]:
        """分析完成后不持久化社区用户正文，只保留可复核链接和聚合指标。"""
        for candidate in candidates:
            for evidence in candidate.input_evidence:
                scrub_ephemeral_evidence(evidence)
        return candidates

    @staticmethod
    def _attach_support(
        candidate: ParadigmCandidate, supporting: list[TechnicalEvidence]
    ) -> None:
        for item in supporting:
            # Shared topic words are discovery leads, not route evidence. They
            # remain in the discovery snapshot and cannot lend stars/publisher
            # identity to an unrelated hypothesis, including folded records.
            if references_origin(candidate, item) and countable_evidence(candidate, item):
                candidate.evidence.append(copy.deepcopy(item))
                repository = str(item.raw.get("github_repo", "")).strip()
                if repository:
                    candidate.evidence.append(_official_repository_evidence(item, repository))

    @staticmethod
    def supporting_signature(
        candidate: ParadigmCandidate, supporting: list[TechnicalEvidence]
    ) -> str:
        """Hash only support that this route would receive, without retaining text.

        A global batch hash would invalidate every deep checkpoint whenever an
        unrelated feed item appears. This uses the same conservative attachment
        rule as enrichment, then hashes a bounded factual projection. Temporary
        community bodies/authors never enter the durable signature.
        """
        if not supporting:
            return hashlib.sha256(json.dumps([ASSOCIATION_VERSION, []], ensure_ascii=False).encode()).hexdigest()
        probe = copy.copy(candidate)
        # Cache identity follows frozen inputs, not a later relevance verdict.
        probe.evidence = list(candidate.input_evidence)
        probe.excluded_evidence = []
        original_count = len(probe.evidence)
        EvidenceEnricher._attach_support(probe, supporting)
        relevant = []
        for item in probe.evidence[original_count:]:
            temporary = bool(item.raw.get("ephemeral_content"))
            relevant.append({
                "fingerprint": item.fingerprint,
                "title": "" if temporary else item.title,
                "url": item.url,
                "summary": "" if temporary else item.summary,
                "published_at": item.published_at,
                "authors": [] if temporary else item.authors,
                "metrics": material_metric_signature(item.metrics),
                "relationship": str(item.raw.get("relationship", "")),
                "independence": str(item.raw.get("independence", "")),
                "indexed_discovery_only": bool(item.raw.get("indexed_discovery_only")),
            })
        # Discovery sources can return the same supporting item in different
        # orders (or duplicate it). Neither should trigger another LLM run.
        records = {
            json.dumps(value, ensure_ascii=False, sort_keys=True)
            for value in relevant
        }
        encoded = json.dumps([ASSOCIATION_VERSION, sorted(records)], ensure_ascii=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _merge_profiles(existing, new):
    return merge_researcher_profiles(existing, new)


def _lexically_related(
    candidate: ParadigmCandidate, evidence: TechnicalEvidence
) -> bool:
    """Compatibility name; topical keyword overlap cannot authorize evidence."""
    return references_origin(candidate, evidence)


def _official_repository_evidence(
    source: TechnicalEvidence, repository: str
) -> TechnicalEvidence:
    url = repository if repository.startswith("http") else f"https://github.com/{repository}"
    full_name = repository.rstrip("/").removeprefix("https://github.com/")
    return TechnicalEvidence(
        source="github",
        evidence_type=EvidenceType.IMPLEMENTATION,
        title=full_name,
        url=url,
        summary="一手材料或同工作索引明确关联的代码仓库",
        published_at=source.published_at,
        authors=source.authors,
        metrics={"stars": source.metrics.get("stars", 0)},
        identifiers={"github": full_name},
        raw={
            "relationship": "paper_linked_repository",
            "independence": "official",
            "association_version": ASSOCIATION_VERSION,
            "origin_fingerprint": source.fingerprint,
            "origin_work_ids": {key: value for key, value in source.identifiers.items() if key in {"arxiv", "doi", "openreview"}},
        },
    )


def _dedupe_evidence(
    items: list[TechnicalEvidence], *, route_key: str
) -> list[TechnicalEvidence]:
    by_fingerprint: dict[str, TechnicalEvidence] = {}
    for item in items:
        previous = by_fingerprint.get(item.fingerprint)
        if (
            previous is not None
            and not previous.raw.get("indexed_discovery_only")
            and item.raw.get("indexed_discovery_only")
        ):
            # A later search hit for the same URL cannot replace an already
            # verified evidence relationship and its original content.
            continue
        if previous is not None:
            for key in (
                "metric_baseline", "metric_delta", "metric_delta_observed_at"
            ):
                if key in previous.raw and key not in item.raw:
                    item.raw[key] = copy.deepcopy(previous.raw[key])
            if is_verified_substantive_discussion(
                previous, route_key=route_key
            ) and (
                previous.source == item.source
                and previous.url.rstrip("/") == item.url.rstrip("/")
                and item.raw.get("relationship")
                not in {"author_self_release", "publisher_self_release"}
                and item.raw.get("independence")
                not in {"author", "publisher", "official", "self"}
            ):
                for key in (
                    "relationship", "independence", "substantive_uptake",
                    "substantive_uptake_source",
                    "substantive_uptake_route_key",
                ):
                    item.raw[key] = previous.raw[key]
                if (
                    previous.raw.get("content_scrubbed")
                    and not item.summary.strip()
                ):
                    # An API may stop returning a post body. The prior audit
                    # remains attributable to this exact URL and route; its
                    # body was intentionally removed, not discredited.
                    item.raw["content_scrubbed"] = True
            elif (
                previous.evidence_type == EvidenceType.IMPLEMENTATION
                and previous.raw.get("independence")
                in {"independent", "official", "publisher"}
                and previous.source == item.source
                and previous.url.rstrip("/") == item.url.rstrip("/")
                and item.raw.get("independence") in {None, "unverified"}
            ):
                item.raw["independence"] = previous.raw["independence"]
                item.raw["relationship"] = previous.raw.get("relationship", "")
        by_fingerprint[item.fingerprint] = item
    return list(by_fingerprint.values())


_UPTAKE_METRIC_KEYS = frozenset({
    "citations", "influential_citations", "stars", "forks", "likes",
    "replies", "comments", "score", "upvotes", "retweets", "reposts",
})


def _positive_metric_delta(current: dict, baseline: dict) -> dict[str, float | int]:
    delta = {}
    for key in _UPTAKE_METRIC_KEYS:
        difference = nonnegative_number(current.get(key, 0)) - nonnegative_number(
            baseline.get(key, 0)
        )
        if difference > 0:
            delta[key] = int(difference) if difference.is_integer() else difference
    return delta


def _new_evidence_requires_synthesis(item: TechnicalEvidence) -> bool:
    if item.raw.get("indexed_discovery_only"):
        return False
    if item.evidence_type in {
        EvidenceType.COMMUNITY_DISCUSSION,
        EvidenceType.SECONDARY_INTERPRETATION,
    }:
        return len(item.summary.strip()) >= 40
    if item.evidence_type == EvidenceType.IMPLEMENTATION:
        return item.raw.get("independence") in {
            "independent", "official", "publisher"
        }
    if item.evidence_type in {
        EvidenceType.INDEPENDENT_REPLICATION,
        EvidenceType.PRODUCT_ADOPTION,
    }:
        return item.raw.get("independence") == "independent"
    if item.evidence_type == EvidenceType.CITATION:
        return nonnegative_number(item.metrics.get("citations", 0)) >= 3
    return True


def _material_metric_growth(
    item: TechnicalEvidence,
    prior: TechnicalEvidence,
    delta: dict[str, float | int],
    *,
    route_key: str,
    diffusion: bool = False,
) -> bool:
    amount = lambda key: nonnegative_number(delta.get(key, 0))
    if item.evidence_type == EvidenceType.CITATION:
        return amount("citations") >= 3 or amount("influential_citations") >= 1
    if item.evidence_type in {
        EvidenceType.IMPLEMENTATION,
        EvidenceType.INDEPENDENT_REPLICATION,
        EvidenceType.PRODUCT_ADOPTION,
    }:
        independence = item.raw.get("independence")
        if independence not in {"independent", "official", "publisher"}:
            return False
        crossed_official_adoption = bool(
            item.evidence_type == EvidenceType.IMPLEMENTATION
            and independence in {"official", "publisher"}
            and (
                nonnegative_number(prior.metrics.get("stars", 0)) < 50
                <= nonnegative_number(item.metrics.get("stars", 0))
                or nonnegative_number(prior.metrics.get("forks", 0)) < 3
                <= nonnegative_number(item.metrics.get("forks", 0))
            )
        )
        return crossed_official_adoption or amount("stars") >= 25 or amount("forks") >= 3
    if item.evidence_type in {
        EvidenceType.COMMUNITY_DISCUSSION,
        EvidenceType.SECONDARY_INTERPRETATION,
    } and (diffusion or is_verified_substantive_discussion(item, route_key=route_key)):
        return (
            amount("comments") >= 5 or amount("replies") >= 5
            or amount("likes") >= 20 or amount("score") >= 20
            or amount("retweets") >= 5 or amount("reposts") >= 5
        )
    return False


def _attach_social_profiles(candidate: ParadigmCandidate) -> None:
    """只有社交账号显示名与论文作者可靠对齐时，才补入公开身份线索。"""
    for evidence in candidate.evidence:
        profile_url = str(evidence.raw.get("social_profile_url", ""))
        social_name = str(evidence.raw.get("social_author_name", ""))
        bio = str(evidence.raw.get("social_bio", "")).strip()
        if not profile_url or not social_name:
            continue
        for profile in candidate.researchers:
            if not _same_person_name(profile.name, social_name):
                continue
            if profile_url not in profile.public_contacts.values():
                lead = {"url": profile_url, "source_url": evidence.url, "status": "unverified",
                        "reason": "MatchingDisplayNameIsNotIdentity"}
                if lead not in profile.profile_leads:
                    profile.profile_leads.append(lead)
                continue
            platform = str(evidence.raw.get("social_platform") or "x")
            profile_key = "xiaohongshu" if platform == "xiaohongshu" else "x"
            profile.profile_urls.setdefault(profile_key, profile_url)
            if bio and not profile.public_bio_excerpt:
                profile.public_bio_excerpt = bio
            platform_label = "小红书" if profile_key == "xiaohongshu" else "X"
            note = (
                f"已用工作标题搜索 {platform_label}，并将发布账号显示名与论文作者名核验一致"
            )
            if note not in profile.contact_search_notes:
                profile.contact_search_notes.append(note)


def _same_person_name(left: str, right: str) -> bool:
    normalize = lambda value: "".join(
        character for character in value.casefold() if character.isalnum()
    )
    left_value, right_value = normalize(left), normalize(right)
    if not left_value or not right_value:
        return False
    if left_value == right_value:
        return True
    if min(len(left_value), len(right_value)) < 6:
        return False
    return SequenceMatcher(None, left_value, right_value).ratio() >= 0.9
