"""由研究总编辑 Agent 把结构化候选写成连贯的技术路线 memo。"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import re
from collections import OrderedDict
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import config
from paradigms.search_receipts import search_receipt_summary
from agents.llm_utils import build_client, readable_markdown_completion, recovery_fragment, repair_messages
from paradigms.models import (
    ORIGIN_EVIDENCE_TYPES,
    EvidenceType,
    ParadigmCandidate,
    ResearcherProfile,
    TechnicalEvidence,
    delivery_researcher_profiles,
    nonnegative_number,
    primary_material_url,
    safe_public_contact_target,
    is_verified_substantive_discussion,
    verified_organization_attribution,
)
from paradigms.researcher_identity import same_verified_researcher
from paradigms.evidence_association import countable_evidence, profile_references_origin
from paradigms.mechanism_evolution import comparison_for_editor
from paradigms.authorship import candidate_authorship
from paradigms.momentum import editorial_priority, momentum_assessment, momentum_evidence
from sources.direction_signal_source import context_for_report
from paradigms.completion import require_completed_research, partial_report_violations
from run_audit import run_audit
from runtime_clock import scheduled_date
from skills.loader import SkillLoader

logger = logging.getLogger(__name__)

MOMENTUM_BRIEF_LABEL = "讨论势能判断"


def _report_researchers(candidate):
    return [person for person in delivery_researcher_profiles(candidate.researchers, config.PARADIGM_KEY_RESEARCHER_LIMIT)
            if profile_references_origin(candidate, person)]


class ReportInputContractError(RuntimeError):
    """A frozen outbox snapshot cannot satisfy the current delivery contract."""

    def __init__(self, violations: list[str]):
        self.violations = list(violations)
        super().__init__(
            "报告输入未满足原文交付契约，候选应留在待补全状态："
            + "；".join(self.violations)
        )


class ReportQualityContractError(RuntimeError):
    """The fully assembled artifact still fails deterministic delivery gates."""

    def __init__(self, violations: list[str]):
        self.violations = list(violations)
        super().__init__("报告最终制品未通过交付契约：" + "；".join(self.violations))


class ParadigmReportGenerator:
    def __init__(
        self,
        output_dir: Path | str | None = None,
        client=None,
        model: str = "",
    ):
        self.output_dir = Path(output_dir) if output_dir else config.REPORTS_DIR
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.client = client
        self.model = model
        self.skill_loader = SkillLoader()

    def _get_client(self):
        if self.client is None:
            self.client, self.model = build_client(
                "main",
                timeout_seconds=config.PARADIGM_REPORT_REQUEST_TIMEOUT_SECONDS,
            )
        return self.client, self.model

    async def generate(
        self,
        candidates: list[ParadigmCandidate],
        pipeline_stats: dict | None = None,
        *,
        report_date: str = "",
        route_fragments: dict[str, str] | None = None,
        save_route_fragment=None,
    ) -> Path:
        date = report_date or scheduled_date()
        path = self.output_dir / f"paradigm_radar_{date}.md"
        stats = pipeline_stats or {}
        require_completed_research(stats, candidates=candidates)
        # Reading priority is not admission: every publishable route survives.
        ordered = sorted(candidates, key=editorial_priority)
        if stats.get("delivery_contract_version") == 5:
            # v5 freezes the publication subset after route-local writing.
            # Rendering is deterministic: overview/model/budget failures cannot
            # suppress already checked prose or trigger another paid request.
            drafts = [str((route_fragments or {}).get(_route_fragment_key(item), "")) for item in ordered]
            if any(_publication_route_violations(draft, item) for item, draft in zip(ordered, drafts)):
                raise ReportInputContractError(["周报快照缺少已通过核验的路线正文"])
            content = self._weekly_content(date, stats, ordered, drafts)
            violations = _editorial_violations(content, ordered, weekly=True) if ordered else []
            if violations:
                raise ReportQualityContractError(violations)
            path.write_text(content.strip() + "\n", encoding="utf-8")
            return path
        if not ordered:
            content = self._empty_report(date, stats)
            if stats.get("delivery_contract_version") in {2, 3, 4, 5}:
                content = _attach_coverage_boundary(content, stats)
        else:
            preflight = _report_input_violations(ordered)
            if preflight:
                run_audit.event(
                    "weekly_memo_quality",
                    "input_incomplete",
                    "；".join(preflight),
                )
                raise ReportInputContractError(preflight)
            if self.client is False:
                raise RuntimeError("无网络测试客户端不能生成正式研究报告")
            try:
                route_drafts = await self._draft_routes(
                    date,
                    ordered,
                    cached=route_fragments or {},
                    save_fragment=save_route_fragment,
                )
                content = await self._editorial_frame(
                    date,
                    ordered,
                    route_drafts,
                    stats,
                )
                content = _attach_deterministic_sections(
                    content,
                    stats,
                    ordered,
                )
                revision_requests = _editorial_violations(content, ordered)
                draft_advisories = _editorial_advisories(content)
                run_audit.event(
                    "weekly_memo_quality",
                    (
                        "revision_requested"
                        if revision_requests
                        else "draft_passed_with_advisory"
                        if draft_advisories
                        else "draft_passed"
                    ),
                    _quality_event_detail(
                        content, ordered, [*revision_requests, *draft_advisories]
                    ),
                )
                if revision_requests:
                    content = await self._editorial_frame(
                        date,
                        ordered,
                        route_drafts,
                        stats,
                        repair_violations=revision_requests,
                    )
                    content = _attach_deterministic_sections(
                        content,
                        stats,
                        ordered,
                    )
                violations = _editorial_violations(content, ordered)
                if violations:
                    run_audit.event(
                        "weekly_memo_quality",
                        "failed",
                        _quality_event_detail(content, ordered, violations),
                    )
                    raise ReportQualityContractError(violations)
                advisories = _editorial_advisories(content)
                run_audit.event(
                    "weekly_memo_quality",
                    "passed_with_advisory" if advisories else "passed",
                    _quality_event_detail(content, ordered, advisories),
                )
            except ReportQualityContractError:
                logger.exception("研究总编辑最终制品未通过确定性交付契约")
                raise
            except Exception as exc:
                logger.exception("研究总编辑生成失败；拒绝发送字段拼装降级报告")
                raise RuntimeError("报告未通过编辑质量门槛，任务已停止并可安全重试") from exc
        path.write_text(content.strip() + "\n", encoding="utf-8")
        return path

    async def prepare_weekly_routes(self, candidates, *, date, cached, save_fragment):
        """Attempt every route; a writer failure excludes only that publication.

        Checked prose is checkpointed immediately under its evidence/prompt key.
        Timeout stops new spending, not delivery of completed prose. Cancellation
        of the entire run is deliberately not swallowed.
        """
        semaphore = asyncio.Semaphore(config.PARADIGM_REPORT_ROUTE_CONCURRENCY)
        fragments, successful, failures = {}, set(), {}

        async def prepare(item, index):
            try:
                preflight = _report_input_violations([item])
                if preflight:
                    raise ReportInputContractError(preflight)
                key = _route_fragment_key(item)
                value = cached.get(key, "")
                if not value or _route_draft_violations(value, item):
                    async with semaphore:
                        value = await self._draft_one_route(date, item, index=index, total=len(candidates))
                issues = _route_draft_violations(value, item)
                if issues:
                    raise ReportQualityContractError(issues)
                # The writer's prose is not the final artifact: deterministic
                # byline/contact/source sections may introduce their own bugs.
                issues = _publication_route_violations(value, item)
                if issues:
                    raise ReportQualityContractError(issues)
            except Exception as exc:
                # No raw provider response or prompt in the public receipt.
                failures[item.key] = type(exc).__name__
                if isinstance(exc, (ReportInputContractError, ReportQualityContractError)):
                    _audit_route_issues(item, "publication", exc.violations)
                run_audit.event("weekly_publication", "route_excluded", f"{item.key}: {type(exc).__name__}")
                return
            # Persistence is outside the route/model failure boundary. A
            # disconnected model is local; a failed durable write is not.
            result = save_fragment(key, value)
            if inspect.isawaitable(result):
                await result
            fragments[key] = value
            successful.add(item.key)

        tasks = [asyncio.create_task(prepare(item, index)) for index, item in enumerate(candidates, 1)]
        try:
            if tasks:
                _, pending = await asyncio.wait(tasks, timeout=config.PARADIGM_REPORT_TIMEOUT_SECONDS)
                for task in pending:
                    task.cancel()
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception):
                        raise result
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        for item in candidates:
            if item.key not in successful:
                failures.setdefault(item.key, "PublicationTimeout")
        return [item for item in candidates if item.key in successful], fragments, failures

    @staticmethod
    def _weekly_content(date, stats, candidates, drafts):
        if not candidates:
            proof = stats["delivery_scope"]
            if stats.get("research_stage_interrupted"):
                reason = "本轮研究阶段发生执行异常，已完成检查点保留。"
            elif stats.get("publication_excluded_count"):
                reason = "已有技术研究结果，但相应正文写作或发表核验未通过，未发送未经核验的文字。"
            elif any(proof.get(kind + "_failed", 0) for kind in ("origin", "deep", "refresh")):
                reason = "本轮存在执行失败，失败对象不提供技术结论。"
            elif stats.get("run_budget_exhausted"):
                reason = "本轮因预算保护停止新增调用。"
            elif not proof["usable_primary_sources"]:
                reason = "本轮未取得可用的一手发现通道，不能据此判断本周技术动态。"
            else:
                reason = "本轮已完成判断的对象尚未形成同时满足技术、本期时效和原文核验要求的发表结果；传播与承接单独记录，不作技术否决。"
            content = (f"# AI 技术范式雷达\n\n> {date} · 本周运行回执\n\n"
                       "## 本期研究 Memo\n\n本次没有可发表的已核验技术路线。"
                       + reason +
                       "这只说明本次输出为空，不代表本周没有重要技术，也不把访问失败、"
                       "预算停止或未形成判断的对象算作技术淘汰。\n\n"
                       "## 接下来真正值得盯的信号\n\n"
                       "继续核验机制、独立承接与发布时间；本轮处理事实和具体故障保留在运行审计中。")
        else:
            ledgers = [momentum_assessment(item, record_limit=1) for item in candidates]
            states = [ledger["state"] for ledger in ledgers]
            platform_count = sum(bool(ledger["work_attention"]) for ledger in ledgers)
            platform_note = (f"其中 {platform_count} 条有论文平台互动记录，仅代表工作可见度。" if platform_count else "")
            action_count = states.count("external_action")
            attention_count = states.count("observed_attention")
            early_count = states.count("early_signal")
            frame = (f"# AI 技术范式雷达\n\n> {date}\n\n## 本期研究 Memo\n\n"
                     f"本期 {len(candidates)} 条技术进展：{action_count} 条已有外部行动证据，"
                     f"{attention_count} 条已有可核验传播，{early_count} 条仍属早期机制信号。"
                     f"{platform_note}"
                     "按此顺序阅读，每条只解释关键改动、证据边界与讨论势能。"
                     "外部行动可能是分析、复现或采用，不等于好评或整个方向已成热潮。\n\n"
                     "## 接下来真正值得盯的信号\n\n"
                     "关注新的具名投入、外部适配与实际使用；各路线的判断升级条件见势能短段。")
            content = _assemble_editorial_frame(frame, _group_route_drafts(candidates, drafts))
            content = _attach_primary_source_index(_attach_researcher_index(content, candidates), candidates)
        return _attach_coverage_boundary(content, stats)

    async def _editorial_frame(
        self,
        date: str,
        candidates: list[ParadigmCandidate],
        route_drafts: list[str],
        stats: dict,
        *,
        repair_violations: list[str] | None = None,
    ) -> str:
        """Write only the bounded memo frame, then attach every checked route."""

        frame_payload = _editorial_frame_payload(candidates)
        prompt = self.skill_loader.render(
            "weekly_memo_frame",
            date=date,
            lookback_days=stats.get("ordinary_discovery_lookback_days", config.SOURCING_LOOKBACK_DAYS),
            stats=json.dumps(_public_stats(stats), ensure_ascii=False),
            route_summaries=json.dumps(
                frame_payload,
                ensure_ascii=False,
            ),
            repair_violations="；".join(repair_violations or []) or "无",
        )
        run_audit.event(
            "weekly_memo_frame",
            "request_bounded",
            f"输入 {len(prompt)} 字符；展开路线 "
            f"{len(frame_payload['routes'])}/{len(candidates)}；"
            f"摘要折叠 {frame_payload['overflow_route_count']} 条",
        )
        frame = await self._request_markdown(
            prompt,
            stage="weekly_memo_frame",
            subject=f"{date} / {len(candidates)} routes",
            temperature=0.2,
            max_tokens=1100,
        )
        violations = _editorial_frame_violations(frame)
        if violations:
            repair_prompt = prompt + (
                "\n\n上一版框架未通过检查："
                + "；".join(violations)
                + "。只重写开篇框架，不得输出路线正文。"
            )
            frame = await self._request_markdown(
                repair_prompt,
                stage="weekly_memo_frame_revision",
                subject=f"{date} / {'; '.join(violations)}",
                temperature=0.1,
                max_tokens=1100,
            )
            violations = _editorial_frame_violations(frame)
        if violations:
            raise ValueError("周报开篇框架未通过质量闸门：" + "；".join(violations))
        return _assemble_editorial_frame(frame, _group_route_drafts(candidates, route_drafts))

    async def _request_markdown(
        self,
        prompt: str,
        *,
        stage: str,
        subject: str,
        temperature: float,
        max_tokens: int,
        candidate: ParadigmCandidate | None = None,
    ) -> str:
        """保留可读截断正文；连接或不可读输出最多显式重试一次。"""

        client, model = self._get_client()
        last_error: Exception | None = None
        fragment = None
        for attempt in range(2):
            response = None
            try:
                retry_note = (
                    ""
                    if attempt == 0
                    else "\n\n上一次请求未完成。请保持事实密度，压缩重复表达并直接输出完整 Markdown。"
                )
                response = await run_audit.chat_completion(client, stage=stage, role="main", subject=subject,
                    archive_context={"candidate": candidate} if candidate is not None else None,
                    model=model,
                    messages=repair_messages(prompt + retry_note, fragment, markdown=True),
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
                content = readable_markdown_completion(response)
                run_audit.record_llm(
                    stage=stage,
                    role="main",
                    model=model,
                    subject=f"{subject} / attempt-{attempt + 1}",
                    response=response,
                )
                return _strip_code_fence(content)
            except Exception as exc:
                last_error = exc
                fragment = recovery_fragment(response)
                run_audit.record_llm(
                    stage=stage,
                    role="main",
                    model=model,
                    subject=f"{subject} / attempt-{attempt + 1}",
                    response=response,
                    error=exc,
                )
                logger.warning(
                    "%s 第 %s 次请求失败 [%s]: %s",
                    stage,
                    attempt + 1,
                    subject[:80],
                    exc,
                )
        assert last_error is not None
        raise last_error

    async def _draft_routes(
        self,
        date: str,
        candidates: list[ParadigmCandidate],
        *,
        cached: dict[str, str],
        save_fragment,
    ) -> list[str]:
        """把动态路线数量拆成有界、可并发、可续跑的写作事务。"""

        semaphore = asyncio.Semaphore(config.PARADIGM_REPORT_ROUTE_CONCURRENCY)
        drafts: dict[str, str] = {}

        async def draft_one(index: int, candidate: ParadigmCandidate) -> None:
            fragment_key = _route_fragment_key(candidate)
            cached_content = cached.get(fragment_key, "")
            if cached_content and not _route_draft_violations(
                cached_content,
                candidate,
            ):
                drafts[fragment_key] = cached_content
                run_audit.event(
                    "weekly_route_draft",
                    "reused",
                    f"复用路线草稿 {index}/{len(candidates)}: {candidate.name[:80]}",
                )
                return
            async with semaphore:
                content = await self._draft_one_route(
                    date,
                    candidate,
                    index=index,
                    total=len(candidates),
                )
                drafts[fragment_key] = content
                if save_fragment is not None:
                    result = save_fragment(fragment_key, content)
                    if inspect.isawaitable(result):
                        await result

        results = await asyncio.gather(
            *(
                draft_one(index, candidate)
                for index, candidate in enumerate(candidates, 1)
            ),
            return_exceptions=True,
        )
        failures = [value for value in results if isinstance(value, BaseException)]
        if failures:
            run_audit.event(
                "weekly_route_draft",
                "partial_failure",
                f"{len(failures)} 条路线失败，"
                f"{len(drafts)} 条成功草稿已保存并可在下次复用",
            )
            details = "；".join(
                f"{type(value).__name__}: {str(value)[:180]}"
                for value in failures[:3]
            )
            raise RuntimeError(
                f"{len(failures)} 条路线草稿未完成；已保存 {len(drafts)} 条："
                + details
            ) from failures[0]
        return [drafts[_route_fragment_key(candidate)] for candidate in candidates]

    async def _draft_one_route(
        self,
        date: str,
        candidate: ParadigmCandidate,
        *,
        index: int,
        total: int,
    ) -> str:
        dossier = _compact_route_dossier(candidate)
        prompt = self.skill_loader.render(
            "weekly_route_draft",
            date=date,
            route_index=index,
            route_total=total,
            route_dossier=json.dumps(dossier, ensure_ascii=False),
            mental_model_method=self.skill_loader.mental_model_method(),
            momentum_method=self.skill_loader.load("direction-momentum"),
        )
        last_violations: list[str] = []
        for attempt in range(2):
            repair_note = (
                ""
                if attempt == 0
                else "\n\n上一轮路线草稿未通过检查："
                + "；".join(last_violations)
                + "。请直接重写这一条路线，不要输出整份周报。"
            )
            content = await self._request_markdown(
                prompt + repair_note,
                stage="weekly_route_draft",
                candidate=candidate,
                subject=f"{date} / route-{index} / {candidate.name}",
                temperature=0.2,
                max_tokens=1600,
            )
            normalized = _normalize_route_markup(content, candidate)
            if normalized != content:
                run_audit.event("weekly_route_draft", "markup_normalized", candidate.key)
            content = normalized
            last_violations = _route_draft_violations(content, candidate)
            if not last_violations:
                run_audit.event(
                    "weekly_route_draft",
                    "passed",
                    f"路线草稿 {index}/{total} 通过；输入 {len(prompt)} 字符，输出 {len(content)} 字符",
                )
                return content
            _audit_route_issues(candidate, f"draft_{attempt + 1}", last_violations)
        # The detailed, redacted failure of each pass is in the audit.
        raise ValueError("路线草稿两次未通过质量校验")

    @staticmethod
    def _empty_report(date: str, stats: dict) -> str:
        require_completed_research(stats)
        ordinary_window = stats.get(
            "ordinary_discovery_lookback_days", config.SOURCING_LOOKBACK_DAYS
        )
        high_signal_window = stats.get(
            "high_signal_discovery_lookback_days",
            stats.get("discovery_lookback_days", ordinary_window),
        )
        scope_note = (
            f"本期获取 {stats.get('origin_count', 0)} 份一手材料，按来源广度选定并完成 "
            f"{stats['delivery_scope']['origin_completed']} 份材料的原点初筛，以及 "
            f"{stats['delivery_scope']['deep_completed']} 条选定机制的深挖核验。"
            if stats.get("delivery_contract_version") in {2, 3, 4, 5} else
            f"本期共扫描 {stats.get('origin_count', 0)} 份一手机制材料，已完成配置信源的召回与全部计划研究判断。"
        )
        if stats.get("delivery_contract_version") == 4:
            proof = stats["delivery_scope"]
            scope_note = (f"本期累计选定 {proof['origin_planned']} 份材料进行初筛，"
                          f"对 {proof['deep_attempted']} 条合格候选均执行了深挖流程，"
                          f"其中 {proof['deep_completed']} 条完成判断、{proof['deep_failed']} 条执行失败。")
        conclusion = (
            "本期没有入选路线：已完成判断的对象未同时满足技术、承接与本期时效等交付条件。人物归因仅作补充，不作为技术淘汰条件。执行失败的对象未形成判断，不计为技术淘汰。"
            if stats.get("delivery_contract_version") == 4 else
            "在这些已经完成判断的研究对象中，没有路线同时跨过**技术外延、发布者可信度和外部承接**三道门槛，因此本期没有可交付的新路线或进展更新。"
        )
        return f"""# AI 技术范式雷达

> {date} · 普通发现 {ordinary_window} 天 · 高信号回补 {high_signal_window} 天

## 本期研究 Memo

{scope_note}
{conclusion}
这一结论适用于本期约定的信源、窗口和研究规则，不是对所有 AI 研究的全局否定。
技术范式不会按周出现，本期不以局部 benchmark 改进或作者的宏大叙事填充报告。

## 接下来真正值得盯的信号

继续观察新机制的独立复现、跨团队承接和实质二次讨论。
"""

def _candidate_dossier(item: ParadigmCandidate) -> dict:
    primary_sources = _primary_sources(item)
    momentum_evidence = _momentum_evidence(item)
    momentum_signals, discussion_summary, trend = _audited_momentum_text(
        item, momentum_evidence
    )
    visible_evidence = {
        value.fingerprint for value in [*primary_sources, *momentum_evidence]
    }
    return {
        "current_work_contribution": item.contribution_review,
        "mechanism_comparison": comparison_for_editor(item, {primary_material_url(v) for v in primary_sources}),
        "propagation_assessment": item.propagation_assessment,
        "momentum_assessment": momentum_assessment(item),
        "direction_context": context_for_report(item),
        "name": item.name,
        "route_family": item.route_family,
        "report_kind": item.report_kind,
        "freshness_assessment": item.freshness_assessment,
        "thesis": item.thesis,
        "background": item.background,
        "problem_shift": item.problem_shift,
        "design_philosophy": item.design_philosophy,
        "mechanism": item.mechanism,
        "technical_explanation": item.technical_explanation,
        "mental_model": item.mental_model,
        "application_value": item.application_value,
        "why_now": item.why_now,
        "lineage_path": item.lineage_path,
        "evidence_assessment": item.evidence_assessment,
        "objective_momentum_signals": momentum_signals,
        "community_coverage": item.community_coverage,
        "community_search_receipts": search_receipt_summary(item),
        "secondary_discussion_summary": discussion_summary,
        "trend_interpretation": trend,
        # 与完整 evidence 分开提供经过准入语义过滤的扩散证据，避免总编辑
        # 把作者自发帖、搜索引擎索引命中或论文聚合页误写成社区势能。
        "momentum_evidence": [
            _evidence_dossier(value) for value in momentum_evidence
        ],
        "open_questions": item.open_questions,
        "publisher_tier": item.publisher_tier,
        "publisher_evidence": item.publisher_evidence,
        "verified_organization_attribution": verified_organization_attribution(item),
        "admission_reason": item.admission_reason,
        "is_formal_technical_report": item.is_formal_technical_report,
        "marketing_overclaim_risk": item.marketing_overclaim_risk,
        "frontier_domains": sorted(
            {
                str(domain)
                for evidence in item.evidence
                for domain in (evidence.raw.get("frontier_domains") or [])
                if domain
            }
        ),
        "primary_sources": [_evidence_dossier(value) for value in primary_sources],
        "evidence": [
            _evidence_dossier(value)
            for value in item.evidence
            if value.fingerprint in visible_evidence
        ][:20],
        "researchers": [
            _researcher_dossier(value)
            for value in _report_researchers(item)
        ],
        "researcher_attribution": _attribution_boundary(item),
        "source_authorship": [fact.to_dict() for fact in candidate_authorship(item)],
    }


def _route_fragment_key(item: ParadigmCandidate) -> str:
    """Stable key for one evidence snapshot, not merely for a route name."""

    contract = SkillLoader()
    contract_material = (
        contract.load("weekly_route_draft")
        + "\n"
        + contract.mental_model_method()
        + "\n" + contract.load("direction-momentum")
        + "\n" + Path(__file__).read_text(encoding="utf-8")
        + "\n" + (Path(__file__).resolve().parents[1] / "paradigms/momentum.py").read_text(encoding="utf-8")
    )
    contract_signature = hashlib.sha256(
        contract_material.encode("utf-8")
    ).hexdigest()[:12]
    input_signature = hashlib.sha256(
        json.dumps(
            {
                "report_signature": item.report_signature,
                "dossier": _compact_route_dossier(item),
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()[:20]
    return f"route:{contract_signature}:{item.key}:{input_signature}"


def _compact_route_dossier(item: ParadigmCandidate) -> dict:
    """Bound one route-writing request without weakening its evidence contract.

    The full candidate can accumulate dozens of historical/community records.
    A route writer needs the already-synthesized causal model plus primary and
    momentum evidence, not a second copy of every raw discovery document.
    """

    sources = _primary_sources(item)
    comparison = comparison_for_editor(item, {primary_material_url(v) for v in sources})
    primary, primary_overflow = _bounded_route_evidence(
        sources,
        char_budget=22_000,
        comparison_urls={row["url"] for row in comparison.get("passages", [])},
    )
    momentum_items = _momentum_evidence(item)
    momentum, momentum_overflow = _bounded_route_evidence(
        momentum_items,
        char_budget=12_000,
    )
    momentum_signals, discussion_summary, trend = _audited_momentum_text(
        item, momentum_items
    )

    return {
        "current_work_contribution": item.contribution_review,
        "mechanism_comparison": comparison_for_editor(item, {row["url"] for row in primary}),
        "propagation_assessment": item.propagation_assessment,
        "momentum_assessment": momentum_assessment(item),
        "direction_context": context_for_report(item),
        "name": item.name,
        "route_family": item.route_family,
        "report_kind": item.report_kind,
        "freshness_assessment": item.freshness_assessment,
        "thesis": item.thesis,
        "background": item.background,
        "problem_shift": item.problem_shift,
        "design_philosophy": item.design_philosophy,
        "mechanism": item.mechanism,
        "technical_explanation": item.technical_explanation,
        "mental_model": item.mental_model,
        "application_value": item.application_value,
        "why_now": item.why_now,
        "lineage_path": item.lineage_path,
        "evidence_assessment": item.evidence_assessment,
        "objective_momentum_signals": momentum_signals[:12],
        "community_coverage": item.community_coverage,
        "community_search_receipts": search_receipt_summary(item),
        "secondary_discussion_summary": discussion_summary,
        "trend_interpretation": trend,
        "open_questions": item.open_questions[:8],
        "publisher_tier": item.publisher_tier,
        "publisher_evidence": item.publisher_evidence[:8],
        "verified_organization_attribution": verified_organization_attribution(item),
        "is_formal_technical_report": item.is_formal_technical_report,
        "marketing_overclaim_risk": item.marketing_overclaim_risk,
        "primary_sources": primary,
        "momentum_evidence": momentum,
        "evidence_overflow": {
            "primary_sources": primary_overflow,
            "momentum_evidence": momentum_overflow,
            "meaning": (
                "超出路线写作上下文的证据仍会进入确定性原文索引和持久化"
                "候选，不代表被淘汰或不存在。"
            ),
        },
        "researchers": [
            _researcher_dossier(value)
            for value in _report_researchers(item)
        ],
        "researcher_attribution": _attribution_boundary(item),
        "source_authorship": [fact.to_dict() for fact in candidate_authorship(item)],
    }


def _bounded_route_evidence(
    evidence: list[TechnicalEvidence],
    *,
    char_budget: int,
    comparison_urls=(),
) -> tuple[list[dict], dict[str, object]]:
    records = []
    used = 0
    overflow: list[TechnicalEvidence] = []
    if comparison_urls:
        evidence = sorted(evidence, key=lambda item: primary_material_url(item) not in comparison_urls)
    for value in evidence:
        record = _evidence_dossier(value)
        if record["url"] in comparison_urls and len(record["document_excerpt"]) > char_budget // 3:
            from sources.arxiv_document_source import _distributed_text_excerpt
            record["document_excerpt"] = _distributed_text_excerpt(
                str(value.raw.get("document_excerpt", "")), limit=char_budget // 3)
        record["source"] = str(record.get("source", ""))[:120]
        record["title"] = str(record.get("title", ""))[:500]
        record["url"] = str(record.get("url", ""))[:1500]
        record["organization"] = str(record.get("organization", ""))[:300]
        record["summary"] = str(record.get("summary", ""))[:650]
        metrics = record.get("metrics")
        record["metrics"] = (
            {
                str(key)[:80]: (
                    metric
                    if isinstance(metric, (int, float, bool)) or metric is None
                    else str(metric)[:200]
                )
                for key, metric in list(metrics.items())[:20]
            }
            if isinstance(metrics, dict)
            else {}
        )
        authors = record.get("authors") or []
        if isinstance(authors, list) and len(authors) > 8:
            record["authors"] = [
                *authors[:8],
                f"另有 {len(authors) - 8} 位作者",
            ]
        length = len(json.dumps(record, ensure_ascii=False))
        if used + length <= char_budget:
            records.append(record)
            used += length
        else:
            overflow.append(value)
    type_counts: dict[str, int] = {}
    for value in overflow:
        evidence_type = value.evidence_type.value
        type_counts[evidence_type] = type_counts.get(evidence_type, 0) + 1
    return records, {
        "count": len(overflow),
        "type_counts": type_counts,
    }


def _editorial_frame_payload(
    candidates: list[ParadigmCandidate],
    *,
    char_budget: int = 28_000,
) -> dict:
    """Bound the overview request while accounting for every reportable route."""

    records = []
    overflow_count = 0
    overflow_kinds: dict[str, int] = {}
    used = 0
    for candidate in candidates:
        record = {
            "route_family": (
                candidate.route_family
                or candidate.lineage_parent
                or candidate.name
            )[:300],
            "report_kind": candidate.report_kind,
            "thesis": candidate.thesis[:700],
            "problem_shift": candidate.problem_shift[:500],
            "mechanism": candidate.mechanism[:500],
            "why_now": candidate.why_now[:400],
            "trend_interpretation": _audited_momentum_text(candidate, _momentum_evidence(candidate))[2][:500],
            "momentum_assessment": momentum_assessment(candidate, record_limit=3),
            "primary_source_urls": [
                primary_material_url(source)
                for source in _primary_sources(candidate)[:4]
            ],
            "key_people": [
                profile.name
                for profile in _report_researchers(candidate)
            ],
        }
        length = len(json.dumps(record, ensure_ascii=False))
        if used + length <= char_budget:
            records.append(record)
            used += length
        else:
            overflow_count += 1
            kind = str(record["report_kind"] or "unknown")
            overflow_kinds[kind] = overflow_kinds.get(kind, 0) + 1
    return {
        "routes": records,
        "overflow_route_count": overflow_count,
        "overflow_report_kinds": overflow_kinds,
        "total_route_count": len(candidates),
        "note": (
            "overflow_routes 仍会由程序完整附入正文；这里只因总编上下文预算"
            "省略其详细摘要，不代表它们被筛掉。"
        ),
    }


def _internal_score(text):
    # Keep the internal-score ban. A named public benchmark with a pair of
    # decimal measurements is a comparison, not a ranking of this route.
    clean = re.sub(r"(?i)(?<![\w-])[a-z][a-z0-9_-]*bench(?:mark)?\s*总分\s*[:：]?\s*"
                   r"\d+\.\d+\s*(?:对比?|vs\.?|相比)\s*\d+\.\d+", "", text)
    return bool(re.search(r"(?:总分|新颖性得分|趋势得分|声量得分)\s*[:：]?\s*\d", clean))


def _editorial_frame_violations(content: str) -> list[str]:
    value = content.strip()
    memo_match = re.search(
        r"(?ms)^## 本期研究 Memo\s*$\s*(.*?)(?=^##\s|\Z)", value
    )
    memo = memo_match.group(1) if memo_match else ""
    memo_chinese = len(re.findall(r"[\u4e00-\u9fff]", memo))
    violations = []
    if "## 本期研究 Memo" not in value:
        violations.append("缺少本期研究 Memo")
    if "## 接下来真正值得盯的信号" not in value:
        violations.append("缺少后续观察信号")
    if not 100 <= memo_chinese <= 500:
        violations.append(
            f"开篇 Memo 中文长度为 {memo_chinese}，交付范围为 100–500"
        )
    if re.search(r"(?m)^###\s+", value):
        violations.append("开篇框架越权生成路线正文")
    if re.search(r"(?m)^\s*\|.+\|\s*$", value):
        violations.append("开篇框架出现表格")
    if _internal_score(value):
        violations.append("开篇框架出现内部评分")
    if _has_long_english_excerpt(value):
        violations.append("开篇框架出现英文原文长句或成段摘录")
    return violations


def _assemble_editorial_frame(frame: str, route_drafts: list[str]) -> str:
    """Deterministically retain every route even if the overview model is slow."""

    value = frame.strip()
    closing = re.search(r"(?m)^## 接下来真正值得盯的信号\s*$", value)
    routes = "\n\n".join(draft.strip() for draft in route_drafts)
    if not closing:
        return value + "\n\n" + routes
    return (
        value[: closing.start()].rstrip()
        + "\n\n"
        + routes
        + "\n\n"
        + value[closing.start() :].lstrip()
    )


def _group_route_drafts(candidates, drafts):
    """Show low-evidence items briefly after action-backed work, not discard."""
    groups = OrderedDict((state, []) for state in ("external_action", "observed_attention", "early_signal"))
    for item, draft in zip(candidates, drafts, strict=True):
        groups[momentum_assessment(item, record_limit=0)["state"]].append(draft)
    titles = {"external_action": "已有外部行动的进展", "observed_attention": "开始被看见的进展", "early_signal": "早期机制观察"}
    return ["## " + titles[state] + "\n\n" + "\n\n".join(values)
            for state, values in groups.items() if values]


def _audit_route_issues(candidate, stage, issues):
    # Validator messages may interpolate untrusted URLs, route names or text.
    # Only expose known rule names, never the rejected text or a signed URL.
    rules = []
    for issue in issues:
        if issue.startswith("路线「"):
            rules.append("一手材料索引或链接不完整")
        elif issue.startswith("出现未由证据"):
            rules.append("未溯源链接")
        elif re.fullmatch(r"[\u4e00-\u9fff0-9A-Za-z ，；–、]+", issue):
            rules.append(issue)
        else:
            rules.append("发表契约未通过")
    run_audit.event("weekly_route_validation", stage, candidate.key + "：" + "；".join(rules))


def _normalize_route_markup(content, candidate):
    """Repair layout, not claims. All original URLs still pass the strict gate."""
    value = re.sub(r"^##\s+([^\n]+)", r"### \1", content.strip(), count=1)
    value = re.sub(r"(?m)^讨论势能判断[：:]", "**讨论势能判断：**", value)
    urls = {primary_material_url(item) for item in _primary_sources(candidate)}
    if len(urls) == 1:
        url = next(iter(urls))
        if url and _normalized_url(url) not in _markdown_link_targets(value):
            # The single verified primary is unambiguous. Don't hide a
            # different/guessed URL, or synthesize a historical uptake link.
            value += f"\n\n[一手原文]({url})"
    return value


def _route_draft_violations(
    content: str, candidate: ParadigmCandidate
) -> list[str]:
    """Route-local gate so persisted fragments are safe to reuse verbatim."""

    value = content.strip()
    chinese_characters = len(re.findall(r"[\u4e00-\u9fff]", value))
    violations = []
    if not 180 <= chinese_characters <= 900:
        violations.append(
            f"路线正文中文长度为 {chinese_characters}，交付范围为 180–900"
        )
    if not re.search(r"(?m)^###\s+\S", value):
        violations.append("缺少三级路线标题")
    if re.search(r"(?m)^##\s+", value):
        violations.append("路线草稿越权生成整份周报章节")
    if len(
        re.findall(
            rf"\*\*(?:当前)?{re.escape(MOMENTUM_BRIEF_LABEL)}\s*[：:]?\*\*",
            value,
        )
    ) != 1:
        violations.append("必须且只能包含一段讨论势能判断")
    if re.search(r"(?m)^\s*\|.+\|\s*$", value):
        violations.append("出现表格")
    if _internal_score(value):
        violations.append("出现内部评分")
    if _has_long_english_excerpt(value):
        violations.append("出现英文原文长句或成段摘录")
    if _has_internal_evidence_labels(value):
        violations.append("暴露内部证据字段；必须用自然中文解释事实与未知边界")
    if _contains_absolute_paradigm_claim(value):
        violations.append("路线正文使用了无边界的新范式绝对表述")
    linked_urls = _markdown_link_targets(value)
    if not any(
        _normalized_url(primary_material_url(source)) in linked_urls
        for source in _primary_sources(candidate)
    ):
        violations.append("路线正文没有原样附上一手材料 Markdown 链接")
    if (
        candidate.freshness_assessment.get("classification")
        == "historical_reactivated"
    ):
        uptake_urls = {
            _normalized_url(value)
            for value in candidate.freshness_assessment.get(
                "current_uptake_urls", []
            )
            if value
        }
        if not uptake_urls or not uptake_urls.intersection(linked_urls):
            violations.append(
                "历史路线更新没有原样附上本期实质承接证据 Markdown 链接"
            )
    # A person need not appear twice. The assembled artifact (including the
    # deterministic byline/contact index) still checks verified coverage.
    violations.extend(_ungrounded_url_violations(value, [candidate]))
    return violations


def _publication_route_violations(content, candidate):
    """Validate the exact route plus its generated indexes before freezing it.

    A metadata/editorial defect belongs to this publication, not to every
    healthy peer and not to the already completed technical judgment.
    """
    frame = ("## 本期研究 Memo\n\n" + content.strip()
             + "\n\n## 接下来真正值得盯的信号\n\n继续核验已有证据边界。")
    artifact = _attach_primary_source_index(
        _attach_researcher_index(frame, [candidate]), [candidate])
    return _route_draft_violations(content, candidate) + _editorial_violations(
        artifact, [candidate], weekly=True)


def _evidence_dossier(item: TechnicalEvidence) -> dict:
    from sources.arxiv_document_source import _distributed_text_excerpt
    durable_url = (
        primary_material_url(item)
        if item.evidence_type in ORIGIN_EVIDENCE_TYPES
        else item.url
    )
    return {
        "type": item.evidence_type.value,
        "source": item.source,
        "title": item.title,
        "url": durable_url,
        "summary": item.summary[:1000],
        "document_excerpt": (
            _distributed_text_excerpt(str(item.raw.get("document_excerpt", "")), limit=16_000)
            if item.evidence_type in ORIGIN_EVIDENCE_TYPES else ""
        ),
        "published_at": item.published_at,
        "authors": item.authors,
        "organization": item.organization,
        "metrics": item.metrics,
        "historical": bool(item.raw.get("historical")),
        "relationship": item.raw.get("relationship", ""),
        "independence": item.raw.get("independence", ""),
        "substantive_uptake": bool(item.raw.get("substantive_uptake")),
        "metric_delta": item.raw.get("metric_delta", {}),
    }


def _researcher_dossier(profile: ResearcherProfile) -> dict:
    return {
        "name": profile.name,
        "role": profile.role,
        "current_affiliation": profile.current_affiliation,
        "background_summary": profile.background_summary,
        "public_bio_excerpt": profile.public_bio_excerpt,
        "prior_affiliations": profile.prior_affiliations,
        "research_trajectory": profile.research_trajectory,
        "key_person_reason": profile.key_person_reason,
        "representative_works": profile.representative_works[:6],
        "public_contacts": profile.public_contacts,
        "contact_search_notes": profile.contact_search_notes,
        "identity_policy_version": profile.identity_policy_version,
        "identity_bindings": profile.identity_bindings,
        "contact_relations": {label: row.get("relation") for label, row in profile.contact_provenance.items()
                              if label in profile.public_contacts},
        "identity_lookup_summary": [{"provider": row.get("provider"), "status": row.get("status"),
                                     "reason": row.get("reason")} for row in profile.identity_observations[-20:]],
        "affiliation_observations": profile.affiliation_observations[:8],
    }


def _public_stats(stats: dict) -> dict:
    if stats.get("delivery_contract_version") in {2, 3, 4, 5}:
        scope = stats["delivery_scope"]
        return {key: stats[key] for key in (
            "origin_count", "ordinary_discovery_lookback_days", "high_signal_discovery_lookback_days",
            "source_counts", "new_paradigms", "updated_paradigms", "result_kind"
        ) if key in stats} | {
            "research_scope": "本期有界取材和已核验路线，不是全网穷尽普查；失败详情只在运行审计中记录，失败对象不作技术判断",
            "evaluated_origin_count": scope["origin_completed"],
            "usable_primary_source_count": len(scope["usable_primary_sources"]),
            "source_issue_count": len(scope["source_issue_names"]),
            **({"execution_counts": {
                kind: {field: scope[f"{kind}_{field}"] for field in ("planned", "attempted", "completed", "failed")}
                for kind in ("origin", "deep", "refresh")
            }} if stats.get("delivery_contract_version") == 4 else {}),
        }
    keys = {
        "origin_count",
        "ordinary_discovery_lookback_days",
        "high_signal_discovery_lookback_days",
        "source_counts",
        "planned_analysis_count",
        "analysis_count",
        "analysis_completed_count",
        "analysis_deferred_count",
        "candidate_deferred_count",
        "candidate_input_deferred_count",
        "candidate_research_incomplete_count",
        "refresh_deferred_count",
        "delivery_profile_deferred_count",
        "delivery_source_deferred_count",
        "report_safety_deferred_count",
        "pending_work_count",
        "recall_coverage_incomplete",
        "coverage_incomplete",
        "research_incomplete",
        "run_incomplete",
        "result_kind",
        "candidate_extractions",
        "new_paradigms",
        "updated_paradigms",
    }
    return {key: value for key, value in stats.items() if key in keys}


def _report_input_violations(
    candidates: list[ParadigmCandidate],
) -> list[str]:
    violations = []
    for candidate in candidates:
        if not _primary_sources(candidate):
            route = candidate.route_family or candidate.lineage_parent or candidate.name
            violations.append(f"路线「{route}」没有安全的一手材料 URL")
    return violations


def _valid_editorial_report(
    content: str, candidates: list[ParadigmCandidate] | None = None
) -> bool:
    return not _editorial_violations(content, candidates or [])


def _editorial_violations(
    content: str,
    candidates: list[ParadigmCandidate] | None = None,
    *,
    require_primary_sources: bool = True,
    require_researcher_index: bool = True,
    weekly: bool = False,
) -> list[str]:
    forbidden = (
        "评分拆解",
        "扩散势能评分",
        "| 新颖性 |",
        "| 总分 |",
        "total_score",
        "novelty_score",
        "momentum_score",
    )
    memo_match = re.search(
        r"(?ms)^## 本期研究 Memo\s*$\s*(.*?)(?=^#{2,6}\s|\Z)", content
    )
    memo = memo_match.group(1) if memo_match else ""
    memo_chinese_characters = len(re.findall(r"[\u4e00-\u9fff]", memo))
    contains_table = bool(re.search(r"(?m)^\s*\|.+\|\s*$", content))
    has_numeric_score = _internal_score(content)
    researcher_coverage = _covers_researchers(content, candidates or [])
    violations = []
    if len(content.strip()) < 400 and not weekly:
        violations.append("正文过短")
    if "## 本期研究 Memo" not in content:
        violations.append("缺少本期研究 Memo")
    if "## 接下来真正值得盯的信号" not in content:
        violations.append("缺少后续观察信号")
    # 150–250 字是编辑目标；这里只拦截显著偏离，不为小偏差重写。
    # 轻微偏离只写入审计，不消耗全文重写，也不会销毁整轮研究结果。
    if not weekly and not 100 <= memo_chinese_characters <= 500:
        violations.append(
            f"开篇 Memo 中文长度为 {memo_chinese_characters}，交付范围为 100–500"
        )
    if not researcher_coverage:
        violations.append("关键人物覆盖不足")
    if contains_table:
        violations.append("出现表格")
    if has_numeric_score or any(value in content for value in forbidden):
        violations.append("出现内部评分")
    if _contains_absolute_paradigm_claim(content):
        violations.append("把早期技术路线写成无边界的确定新范式结论")
    if _has_long_english_excerpt(content):
        violations.append("出现英文原文长句或成段摘录")
    if _has_internal_evidence_labels(content):
        violations.append("暴露内部证据字段；必须用自然中文解释事实与未知边界")
    violations.extend(_momentum_brief_violations(content, candidates or []))
    if require_researcher_index and candidates:
        if "## 关键人物与公开联系入口" not in content:
            violations.append("缺少确定性的关键人物与公开联系入口")
    if require_primary_sources:
        violations.extend(_primary_source_violations(content, candidates or []))
    violations.extend(_ungrounded_url_violations(content, candidates or []))
    violations.extend(partial_report_violations(content))
    return violations


def _editorial_advisories(content: str) -> list[str]:
    """记录纯排版偏离；不为它消耗一次全文重写或销毁研究结果。"""
    memo_match = re.search(
        r"(?ms)^## 本期研究 Memo\s*$\s*(.*?)(?=^#{2,6}\s|\Z)", content
    )
    memo = memo_match.group(1) if memo_match else ""
    memo_chinese_characters = len(re.findall(r"[\u4e00-\u9fff]", memo))
    editorial_body = _editorial_body(content)
    inline_emphasis = len(re.findall(r"\*\*[^*\n]+\*\*", editorial_body))
    advisories = []
    if memo_match and not 150 <= memo_chinese_characters <= 250:
        advisories.append(
            f"开篇 Memo 中文长度为 {memo_chinese_characters}，编辑目标为 150–250"
        )
    if inline_emphasis < 2:
        advisories.append(
            f"行内重点强调为 {inline_emphasis} 处，编辑目标为至少 2 处"
        )
    return advisories


def _primary_sources(candidate: ParadigmCandidate) -> list[TechnicalEvidence]:
    """返回本期路线可直接追溯的一手材料，优先本周新增而非历史证据。"""
    primary_types = ORIGIN_EVIDENCE_TYPES
    sources = [
        value
        for value in candidate.evidence
        if value.evidence_type in primary_types
        and countable_evidence(candidate, value)
        and primary_material_url(value)
    ]
    current = [value for value in sources if not value.raw.get("historical")]
    historical = [value for value in sources if value.raw.get("historical")]
    if len(historical) > 3:
        comparison = comparison_for_editor(candidate, {primary_material_url(v) for v in sources})
        compared = {row["url"] for row in comparison.get("passages", [])}
        historical.sort(key=lambda item: primary_material_url(item) not in compared)
    # 新报告列出本轮所有直接材料；进展更新再补最多三个路线起点，既能
    # 回到原始工作，也避免跨周证据积累把索引膨胀成论文清单。
    selected = [*current, *historical[:3]]
    deduplicated: list[TechnicalEvidence] = []
    seen: set[str] = set()
    for value in selected:
        normalized = primary_material_url(value).strip().rstrip("/").casefold()
        if normalized in seen:
            continue
        seen.add(normalized)
        deduplicated.append(value)
    return deduplicated


def _momentum_evidence(candidate: ParadigmCandidate) -> list[TechnicalEvidence]:
    """Compatibility entrypoint for the shared, source-checked ledger."""
    return momentum_evidence(candidate)


def _audited_momentum_text(
    candidate: ParadigmCandidate,
    evidence: list[TechnicalEvidence],
) -> tuple[list[str], str, str]:
    """Replace unsupported momentum prose when no independent uptake exists."""
    independent = any(
        is_verified_substantive_discussion(value, route_key=candidate.key)
        or (
            value.evidence_type in {
                EvidenceType.INDEPENDENT_REPLICATION,
                EvidenceType.PRODUCT_ADOPTION,
                EvidenceType.IMPLEMENTATION,
                EvidenceType.PEER_REVIEW,
            }
            and value.raw.get("independence") == "independent"
        )
        for value in evidence
    )
    if independent:
        # The ledger, not an old model's free-form popularity prose, provides
        # the quantitative input to editing and overview. One valid analysis
        # must not unlock unrelated claims such as capital/field-wide growth.
        assessment = momentum_assessment(candidate)
        return (
            [f"{record['kind']}：{record['url']}；主体 {', '.join(record['actors']) or '见原始来源'}；"
             f"日期 {record['published_at'] or '未核验'}；指标 {json.dumps(record['metrics'], ensure_ascii=False)}"
             for record in assessment["records"]],
            "已核验具体的外部行动，详情及正反结果见势能证据；不能由一次行动推断整个方向火热。",
            assessment["label"] + "；方向规模、资本和人才变化须有另行可核验依据。",
        )
    signals = []
    from paradigms.propagation import verified_diffusion
    for value in evidence:
        if verified_diffusion(candidate, value):
            signals.append(f"公开传播 {value.url}；指标 {json.dumps(value.metrics, ensure_ascii=False)}；"
                           "仅证明当前工作被看见，不证明技术验证或具体子机制获承接")
        if value.evidence_type == EvidenceType.IMPLEMENTATION and value.raw.get(
            "independence"
        ) in {"official", "publisher"}:
            stars = int(nonnegative_number(value.metrics["stars"])) if "stars" in value.metrics else "未核验"
            forks = int(nonnegative_number(value.metrics["forks"])) if "forks" in value.metrics else "未核验"
            signals.append(
                f"官方实现 {value.url}；stars={stars}，forks={forks}，"
                "仅说明采用势能，不构成独立复现"
            )
        elif value.evidence_type == EvidenceType.CITATION:
            citations = int(nonnegative_number(value.metrics["citations"])) if "citations" in value.metrics else "未核验"
            signals.append(
                f"引用索引 {value.url}；citations={citations}，"
                "仅为引用数量，不能据此推断引用内容"
            )
    return (
        signals,
        "本轮已核验的公开传播与采用事实如上；尚未核验到非作者主体对当前机制的实质二次讨论；"
        "标题命中与搜索摘要仅作为继续核验的线索。",
        "目前可确认原点提出及上述有限采用/引用事实，独立社区承接证据仍不足；"
        "平台覆盖边界以本轮检索记录为准。",
    )


def _momentum_brief_violations(
    content: str, candidates: list[ParadigmCandidate]
) -> list[str]:
    """每条交付路线都要给出简短、可审计的势能结论，而非内部评分。"""

    if not candidates:
        return []
    routes = {
        (candidate.route_family or candidate.lineage_parent or candidate.name).strip()
        for candidate in candidates
    }
    expected = len({route for route in routes if route})
    body = _editorial_body(content)
    observed = len(
        re.findall(
            rf"\*\*(?:当前)?{re.escape(MOMENTUM_BRIEF_LABEL)}\s*[：:]?\*\*",
            body,
        )
    )
    if observed < expected:
        return [
            f"讨论势能判断覆盖不足：需要 {expected} 条，实际 {observed} 条"
        ]
    return []


def _primary_source_violations(
    content: str, candidates: list[ParadigmCandidate]
) -> list[str]:
    if not candidates:
        return []
    violations = []
    linked_urls = _markdown_link_targets(content)
    if "## 原文与一手资料" not in content:
        violations.append("缺少确定性的原文与一手资料索引")
    for candidate in candidates:
        sources = _primary_sources(candidate)
        route = candidate.route_family or candidate.lineage_parent or candidate.name
        if not sources:
            violations.append(f"路线「{route}」没有可验证的一手材料 URL")
            continue
        if not any(
            _normalized_url(primary_material_url(value)) in linked_urls
            for value in sources
        ):
            violations.append(f"路线「{route}」没有附上可点击的一手材料链接")
    return violations


def _attach_primary_source_index(
    content: str, candidates: list[ParadigmCandidate]
) -> str:
    """在结尾观察信号之前插入由证据对象确定性渲染的原文索引。"""
    if not candidates:
        return content
    # 即使模型自行生成了同名章节，也以证据对象重建，避免 URL 被改写或猜测。
    value = _without_primary_source_index(content).strip()
    grouped: OrderedDict[str, list[TechnicalEvidence]] = OrderedDict()
    for candidate in candidates:
        route = candidate.route_family or candidate.lineage_parent or candidate.name
        bucket = grouped.setdefault(route, [])
        existing = {
            primary_material_url(item).strip().rstrip("/").casefold()
            for item in bucket
        }
        for source in _primary_sources(candidate):
            normalized = primary_material_url(source).strip().rstrip("/").casefold()
            if normalized not in existing:
                bucket.append(source)
                existing.add(normalized)

    lines = [
        "## 原文与一手资料",
        "",
        "以下链接由系统直接从入选路线的一手证据生成，便于回到论文、原创文章、官方技术材料或原生实现核验。",
        "",
    ]
    for route, sources in grouped.items():
        safe_route = _markdown_label(route)
        links = "；".join(
            f"[{_markdown_label(source.title or primary_material_url(source))}]"
            f"(<{primary_material_url(source)}>)"
            for source in sources
        )
        lines.append(f"- **{safe_route}**：{links or '缺少可验证的一手材料链接'}")
    source_index = "\n".join(lines)
    closing = re.search(r"(?m)^## 接下来真正值得盯的信号\s*$", value)
    if closing:
        return (
            value[: closing.start()].rstrip()
            + "\n\n"
            + source_index
            + "\n\n"
            + value[closing.start() :].lstrip()
        )
    return value + "\n\n" + source_index


def _markdown_label(value: str) -> str:
    return (
        re.sub(r"[\[\]\r\n<>`*_]+", " ", str(value)).strip()
        or "未命名材料"
    )


def _without_primary_source_index(content: str) -> str:
    return re.sub(
        r"(?ms)\n*^## 原文与一手资料\s*$.*?(?=^##\s|\Z)",
        "\n",
        content,
    )


def _attribution_boundary(candidate: ParadigmCandidate) -> str:
    """Fixed wording from actual outcomes, not an inferred negative biography."""
    from paradigms.models import key_researcher_profiles
    people = key_researcher_profiles(candidate.researchers, config.PARADIGM_KEY_RESEARCHER_LIMIT)
    ready = _report_researchers(candidate)
    if people and len(ready) == len(people):
        return "已核验关键人物的公开职业资料；不据此推断未公开贡献。"
    if not people:
        if candidate_authorship(candidate):
            return "已保留原文署名与可对应的本工作机构；人物身份、当前任职和履历补充未执行或未完成，不据此推断负责人。"
        return "现有材料未能可靠归因到关键自然人，不猜测负责人；不影响技术判断。"
    pending = [p for p in people if p not in ready]
    outcomes = []
    if any("failed" in {p.identity_search_status, p.contact_search_status, p.attribution_analysis_status} for p in pending):
        outcomes.append("部分公开资料检索或模型辅助归因未成功，不能解释为没有相关人物")
    if any(p.identity_search_status == "completed" for p in pending):
        outcomes.append("已执行的身份检索未取得足够可交叉核验的职业资料")
    if any(p.identity_search_status in {"", "not_configured", "not_executed"} for p in pending):
        outcomes.append("部分补充身份检索未执行或未配置")
    if any(p.attribution_analysis_status == "not_executed" for p in pending):
        outcomes.append("人物履历补充未执行，具体原因保留在检索记录中")
    if not outcomes:
        outcomes.append("仅列已核验信息，不推断其他成员贡献")
    return "未能可靠归因全部关键人物；" + "；".join(outcomes) + "。保留未知，不影响技术判断。"


def _attach_researcher_index(
    content: str, candidates: list[ParadigmCandidate]
) -> str:
    """Deterministically render verified people and public professional contacts."""

    if not candidates:
        return content
    value = _without_researcher_index(content).strip()
    grouped: OrderedDict[str, list[ResearcherProfile]] = OrderedDict()
    authorship = {}
    organizations: dict[str, list[dict[str, str]]] = {}
    boundaries: dict[str, list[str]] = {}
    for candidate in candidates:
        route = candidate.route_family or candidate.lineage_parent or candidate.name
        boundaries.setdefault(route, []).append(_attribution_boundary(candidate))
        bucket_facts = authorship.setdefault(route, [])
        for fact in candidate_authorship(candidate):
            if fact not in bucket_facts:
                bucket_facts.append(fact)
        bucket = grouped.setdefault(route, [])
        for profile in _report_researchers(candidate):
            if profile.name and not any(
                previous == profile
                or same_verified_researcher(previous, profile)
                for previous in bucket
            ):
                bucket.append(profile)
        organization = verified_organization_attribution(candidate)
        if organization:
            organization_bucket = organizations.setdefault(route, [])
            if all(
                item["name"].casefold() != organization["name"].casefold()
                for item in organization_bucket
            ):
                organization_bucket.append(organization)

    lines = [
        "## 关键人物与公开联系入口",
        "",
        "原文署名与本工作机构独立于人物履历核验；署名机构不等于当前任职，署名顺序不等于项目负责人。职业背景与联系入口仅列已核验资料，不猜测邮箱。",
        "",
    ]
    for route, profiles in grouped.items():
        lines.append(f"### {_markdown_label(route)}")
        lines.append("")
        for fact in authorship.get(route, []):
            affiliation = "；".join(fact.affiliations) or "原文尚未可靠对应到此作者"
            label = "本工作机构（OpenAlex 记录）" if fact.source_url.startswith("https://openalex.org/") else "本工作署名机构"
            lines.append(
                f"- 原文署名：{_markdown_label(fact.name)}（{_markdown_label(fact.role)}）；"
                f"{label}：{_markdown_label(affiliation)}；"
                f"[署名来源](<{fact.source_url}>)。"
            )
        if not profiles:
            organization_entries = organizations.get(route, [])
            if organization_entries and not authorship.get(route):
                for organization in organization_entries:
                    lines.append(
                        f"- **{_markdown_label(organization['name'])}**（组织发布）："
                        "一手材料未披露可可靠归因的自然人贡献角色，因此不猜测"
                        "负责人；"
                        f"[核验发布入口](<{organization['source_url']}>)。"
                    )
            if not organization_entries and not any(f.affiliations for f in authorship.get(route, [])):
                for boundary in dict.fromkeys(boundaries[route]):
                    lines.append("- " + boundary)
            lines.append("")
            continue
        for profile in profiles[: config.PARADIGM_KEY_RESEARCHER_LIMIT]:
            affiliation = f"（当前任职：{_markdown_label(profile.current_affiliation)}）" if profile.current_affiliation else ""
            background = (
                profile.background_summary
                or profile.research_trajectory
                or profile.key_person_reason
                or "背景资料待进一步核验"
            )
            contacts = []
            for label, target in profile.public_contacts.items():
                target = safe_public_contact_target(str(label), str(target))
                if label == "email" and target:
                    contacts.append(f"[邮箱](mailto:{target})")
                elif target:
                    contacts.append(
                        f"[{_markdown_label(label)}](<{target}>)"
                    )
            contact_text = "、".join(contacts)
            lookup_text = ""
            if not contact_text:
                contact_text = "未找到可核验的公开联系入口"
                notes = [
                    _markdown_label(note)
                    for note in profile.contact_search_notes[:3]
                    if note
                ]
                if notes:
                    lookup_text = "；检索记录：" + "、".join(notes)
            entry = (
                f"- **{_markdown_label(profile.name)}**{affiliation}："
                f"{_markdown_label(background)}；公开联系：{contact_text}"
                f"{lookup_text}。"
            )
            # Biography/contact prose is optional enrichment, not an authority
            # to publish extra URLs or leak internal output. Keep the original
            # profile intact; omit only its unsafe public-facing enrichment.
            if (_ungrounded_url_violations(entry, candidates)
                    or _has_internal_evidence_labels(entry)
                    or _contains_absolute_paradigm_claim(entry)
                    or partial_report_violations(entry)):
                entry = (f"- **{_markdown_label(profile.name)}**：人物补充材料未通过发表核验，"
                         "本次不展示履历和联系入口；原文署名独立保留，不影响技术判断。")
            lines.append(entry)
        for boundary in dict.fromkeys(boundaries[route]):
            if boundary.startswith("未能") and not authorship.get(route):
                lines.append("- " + boundary)
        lines.append("")

    researcher_index = "\n".join(lines).rstrip()
    source_heading = re.search(r"(?m)^## 原文与一手资料\s*$", value)
    closing = re.search(r"(?m)^## 接下来真正值得盯的信号\s*$", value)
    insertion = source_heading or closing
    if insertion:
        return (
            value[: insertion.start()].rstrip()
            + "\n\n"
            + researcher_index
            + "\n\n"
            + value[insertion.start() :].lstrip()
        )
    return value + "\n\n" + researcher_index


def _attach_deterministic_sections(
    content: str,
    stats: dict,
    candidates: list[ParadigmCandidate],
) -> str:
    """Attach grounded sections before evaluating the complete report.

    Route drafts may correctly attribute an established organization instead of
    spelling out one selected researcher's name.  The former implementation ran
    the full-report person-coverage gate before adding the deterministic person
    index, so a valid report could fail forever even though the frozen snapshot
    already contained verified profiles.  These sections are part of the final
    artifact and must therefore participate in the quality decision itself.
    """

    value = _attach_research_scope_boundary(content, stats)
    value = _attach_coverage_boundary(value, stats)
    value = _attach_researcher_index(value, candidates)
    # Primary URLs come directly from verified evidence objects.  Attaching the
    # index before validation also means the URL allow-list checks the artifact
    # that will actually be sent, not an intermediate model-only frame.
    return _attach_primary_source_index(value, candidates)


def _without_researcher_index(content: str) -> str:
    return re.sub(
        r"(?ms)\n*^## 关键人物与公开联系入口\s*$.*?(?=^##\s|\Z)",
        "\n",
        content,
    )


def _attach_research_scope_boundary(content: str, stats: dict) -> str:
    """Retained helper name; incomplete inputs are rejected, never disclosed."""
    require_completed_research(stats, content=content)
    return content.strip()


def _attach_coverage_boundary(content: str, stats: dict) -> str:
    """Coverage defects belong in failure audit, not a formal research memo."""
    require_completed_research(stats, content=content)
    if stats.get("delivery_contract_version") in {2, 3, 4, 5}:
        content = re.sub(r"(?m)^> 本期取材范围：.*(?:\n|$)", "", content).rstrip()
        proof = stats["delivery_scope"]
        note = ("本期取材范围：从 " + str(len(proof["usable_primary_sources"])) +
                " 个可用一手发现通道获取材料，完成 " + str(proof["origin_completed"]) +
                " 份原点初筛与 " + str(proof["deep_completed"]) +
                " 条选定机制深挖、" + str(proof["refresh_completed"]) +
                " 条历史路线刷新。结论仅针对经核验的材料与路线，不代表全网穷尽；" +
                str(len(proof["source_issue_names"])) + " 个发现通道存在访问或执行缺口，详见运行审计。")
        if stats.get("delivery_contract_version") == 4:
            note = (f"本期取材范围：{len(proof['usable_primary_sources'])} 个可用一手发现通道。本期累计："
                    + "；".join(f"{label}已尝试 {proof[kind + '_attempted']}/{proof[kind + '_planned']}，"
                                 f"完成 {proof[kind + '_completed']}，失败 {proof[kind + '_failed']}"
                                 for kind, label in (("origin", "原点初筛"), ("deep", "候选深挖"), ("refresh", "历史刷新")))
                    + f"。仅交付已通过逐路线核验的结论；失败对象不作判断。{len(proof['source_issue_names'])} 个发现通道存在访问或执行缺口，不代表全网穷尽。")
            if stats.get("discovery_resumed") is True:
                note += (f"本次为同批次续跑，复用此前取材快照；本次新增完成原点初筛 {stats.get('analysis_completed_count', 0)} 条、"
                         f"深挖判断 {stats.get('current_window_deep_completed_count', stats.get('deep_candidate_count', 0))} 条，以上处理总数为本期累计。")
        if stats.get("delivery_contract_version") == 5:
            note = (f"本期取材与处理范围：{len(proof['usable_primary_sources'])} 个可用一手发现通道；"
                    + "；".join(f"{label}计划 {proof[kind + '_planned']}，完成 {proof[kind + '_completed']}，"
                                 f"失败 {proof[kind + '_failed']}，未执行完毕（含预算/依赖中断）{proof[kind + '_unattempted']}"
                                 for kind, label in (("origin", "初筛"), ("deep", "深挖"), ("refresh", "刷新")))
                    + f"。发现通道缺口 {len(proof['source_issue_names'])} 个；"
                    + f"因写作或发表核验问题未发表 {stats.get('publication_excluded_count', 0)} 条。"
                    + ("本轮因预算保护停止新增调用。" if stats.get('run_budget_exhausted') else "")
                    + "仅对正文已核验路线作结论；不声称研究计划全部完成或全网覆盖，详情见审计。")
        return content.rstrip() + "\n\n> " + note + "\n"
    return content


def _editorial_body(content: str) -> str:
    return _without_researcher_index(_without_primary_source_index(content))


def _normalized_url(value: str) -> str:
    raw = value.strip()
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return raw
    path = parsed.path.rstrip("/")
    return urlunsplit(
        (
            parsed.scheme.casefold(),
            parsed.netloc.casefold(),
            path,
            parsed.query,
            parsed.fragment,
        )
    )


def _markdown_link_targets(content: str) -> set[str]:
    """提取 Markdown 链接目标；裸 URL 不算作已满足可点击交付契约。"""
    targets = set()
    pattern = re.compile(
        r"\[[^\]]+\]\(\s*(?:<(?P<angle>https?://[^>]+)>|"
        r"(?P<plain>https?://[^)\s]+))\s*\)",
        re.IGNORECASE,
    )
    for match in pattern.finditer(content):
        target = match.group("angle") or match.group("plain") or ""
        targets.add(_normalized_url(target))
    return targets


def _ungrounded_url_violations(
    content: str,
    candidates: list[ParadigmCandidate],
) -> list[str]:
    """Reject every model-written HTTP URL that is absent from evidence.

    Deterministic source/contact sections use the same allow-list. This closes
    the failure mode where a draft contains one valid required paper link plus
    an additional plausible-looking but nonexistent company/blog URL.
    """

    if not candidates:
        return []
    allowed = _grounded_http_urls(candidates)
    observed = _all_http_urls(content)
    unknown = sorted(observed - allowed)
    if not unknown:
        return []
    return [
        "出现未由证据或人物档案提供的链接："
        + "、".join(unknown[:5])
    ]


def _grounded_http_urls(candidates: list[ParadigmCandidate]) -> set[str]:
    urls: set[str] = set()
    for candidate in candidates:
        context = context_for_report(candidate)
        urls.update(_normalized_url(fact.source_url) for fact in candidate_authorship(candidate)
                    if safe_public_contact_target("source", fact.source_url))
        for topic in context.get("topics", []):
            for record in [*topic.get("media", []), *topic.get("jobs", []), topic.get("paper_activity", {})]:
                target = str(record.get("url", ""))
                if target and safe_public_contact_target("source", target):
                    urls.add(_normalized_url(target))
        for evidence in candidate.evidence:
            for value in (evidence.url, primary_material_url(evidence)):
                safe = safe_public_contact_target("source", str(value))
                if safe:
                    urls.add(_normalized_url(safe))
        organization = verified_organization_attribution(candidate)
        source_url = safe_public_contact_target(
            "source", str(organization.get("source_url", ""))
        )
        if source_url:
            urls.add(_normalized_url(source_url))
        for profile in _report_researchers(candidate):
            for label, target in profile.public_contacts.items():
                safe = safe_public_contact_target(str(label), str(target))
                if safe.startswith(("http://", "https://")):
                    urls.add(_normalized_url(safe))
            for work in profile.representative_works:
                if not isinstance(work, dict):
                    continue
                safe = safe_public_contact_target(
                    "source", str(work.get("url", ""))
                )
                if safe:
                    urls.add(_normalized_url(safe))
    return urls


def _all_http_urls(content: str) -> set[str]:
    urls = set(_markdown_link_targets(content))
    # Explicit Markdown targets are exact URL values, including any Unicode
    # punctuation inside them. Do not normalize a genuinely different target
    # into an allowed one. Mask only those targets before scanning bare prose;
    # link labels may themselves contain an extra, ungrounded URL.
    bare = re.sub(
        r"(?<=\]\()\s*(?:<https?://[^>]+>|https?://[^)\s]+)\s*(?=\))",
        lambda match: " " * len(match.group()), content, flags=re.I)
    # Markdown closers and Chinese prose punctuation are not part of a URL.
    # A broad ``\S+`` pattern would swallow ``)，并可[下一链接](`` and then
    # falsely reject an otherwise evidence-grounded report.
    for match in re.finditer(
        r"https?://[^\s<>()\[\]\"'`，。；：！？（）【】《》「」『』“”‘’]+",
        bare,
        re.IGNORECASE,
    ):
        value = match.group(0).rstrip(".,;:!?)]}，。；：！？")
        if value:
            urls.add(_normalized_url(value))
    return urls


def _has_internal_evidence_labels(content: str) -> bool:
    return bool(re.search(r"\b(?:source_fact|interpretive_compression|evidence_status|rubric_answers)\b|`(?:unknown|inference|verified|pending_deep)`", content))


def _quality_event_detail(
    content: str,
    candidates: list[ParadigmCandidate],
    issues: list[str],
) -> str:
    memo_match = re.search(
        r"(?ms)^## 本期研究 Memo\s*$\s*(.*?)(?=^#{2,6}\s|\Z)", content
    )
    memo = memo_match.group(1) if memo_match else ""
    memo_characters = len(re.findall(r"[\u4e00-\u9fff]", memo))
    editorial_body = _editorial_body(content)
    emphasis_count = len(re.findall(r"\*\*[^*\n]+\*\*", editorial_body))
    linked_urls = _markdown_link_targets(content)
    source_routes = sum(bool(_primary_sources(value)) for value in candidates)
    linked_routes = sum(
        bool(_primary_sources(value))
        and any(
            _normalized_url(primary_material_url(source)) in linked_urls
            for source in _primary_sources(value)
        )
        for value in candidates
    )
    issue_text = "；".join(issues) if issues else "无"
    momentum_briefs = len(
        re.findall(
            rf"\*\*(?:当前)?{re.escape(MOMENTUM_BRIEF_LABEL)}\s*[：:]?\*\*",
            editorial_body,
        )
    )
    return (
        f"Memo中文字={memo_characters}；行内强调={emphasis_count}；"
        f"原文链接覆盖={linked_routes}/{source_routes} 条候选路线；"
        f"势能判断段={momentum_briefs}；问题={issue_text}"
    )


def _has_long_english_excerpt(content: str) -> bool:
    editorial_body = _editorial_body(content)
    without_links = re.sub(r"\[[^\]]+\]\([^)]+\)", "", editorial_body)
    without_urls = re.sub(r"https?://\S+", "", without_links)
    for paragraph in re.split(r"\n\s*\n", without_urls):
        english_words = re.findall(r"\b[A-Za-z][A-Za-z0-9'-]*\b", paragraph)
        chinese_characters = re.findall(r"[\u4e00-\u9fff]", paragraph)
        if len(english_words) >= 18 and len(english_words) > len(chinese_characters) / 2:
            return True
    return False


def _contains_absolute_paradigm_claim(content: str) -> bool:
    """Catch a narrow set of phrases that overstate route maturity."""

    return bool(
        re.search(
            r"真正意义上的新范式|真正的新范式|全新的技术范式|"
            r"标志着[^。！？\n]{0,50}(?:范式转移|新范式|范式已经形成)",
            content,
        )
    )


def _covers_researchers(
    content: str, candidates: list[ParadigmCandidate]
) -> bool:
    """验证关键人物没有整体漏写，同时保留总编辑重组路线的自由。"""
    by_route: dict[str, set[str]] = {}
    for candidate in candidates:
        route = candidate.route_family or candidate.lineage_parent or candidate.name
        by_route.setdefault(route, set()).update(
            profile.name
            for profile in _report_researchers(candidate)
            if profile.name
        )
        organization = verified_organization_attribution(candidate)
        # The deterministic index counts; prose need not repeat these names.
        if organization:
            by_route[route].add(organization["name"])
    if not candidates:
        return True
    # No verified person is an explicit attribution boundary, not a missing
    # technical route. The deterministic index also counts as actual coverage.
    return all(
        not names or any(name in content for name in names)
        for names in by_route.values()
    )


def _strip_code_fence(content: str) -> str:
    value = content.strip()
    match = re.fullmatch(r"```(?:markdown|md)?\s*(.*?)\s*```", value, re.DOTALL)
    return match.group(1).strip() if match else value
