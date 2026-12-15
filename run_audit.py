"""内容脱敏审计；可选的私有 research_archive 独立保存可见研究输入/回答。

本审计文件仍不保存 prompt、响应正文或模型私有推理。
"""

from __future__ import annotations

import json
import asyncio
import time
import os
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import config
from runtime_provenance import runtime_provenance
from research_archive import review_archive


class RunAudit:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        review_archive.reset()
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.llm_calls: list[dict[str, Any]] = []
        self.origin_decisions: list[dict[str, Any]] = []
        self.candidate_decisions: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.last_stats: dict[str, Any] = {}
        self._request_timings: dict[int, float] = {}
        self._error_timings: dict[int, float] = {}

    async def chat_completion(self, client, *, stage: str, role: str, subject: str, archive_context=None, **kwargs):
        """Preserve SDK semantics; cancellation is unknown usage, never measured zero.

        Successful/ordinary failed calls are still recorded by their validator,
        so representation repairs keep their existing single-call accounting.
        Only numeric timing is retained here, not requests or response bodies.
        """
        started = time.monotonic()
        capture = review_archive.begin(stage, role, subject, kwargs, archive_context)
        try:
            response = await client.chat.completions.create(**kwargs)
        except asyncio.CancelledError:
            review_archive.finish(capture, cancelled=True)
            self.record_llm(stage=stage, role=role, model=str(kwargs.get("model", "")),
                            subject=subject, error="request_cancelled_usage_unknown",
                            elapsed_seconds=time.monotonic() - started)
            raise
        except Exception as exc:
            review_archive.finish(capture, error=exc)
            self._error_timings[id(exc)] = time.monotonic() - started
            raise
        self._request_timings[id(response)] = time.monotonic() - started
        review_archive.finish(capture, response=response)
        return response

    def record_llm(
        self,
        *,
        stage: str,
        role: str,
        model: str,
        subject: str,
        response=None,
        error: Exception | str | None = None,
        elapsed_seconds: float | None = None,
    ) -> None:
        review_archive.validate(stage, role, response, error)
        timing = self._request_timings.pop(id(response), None) if response is not None else None
        if timing is None and isinstance(error, Exception):
            timing = self._error_timings.pop(id(error), None)
        if elapsed_seconds is None:
            elapsed_seconds = timing
        usage = getattr(response, "usage", None)
        completion_details = getattr(usage, "completion_tokens_details", None)
        prompt_details = getattr(usage, "prompt_tokens_details", None)
        choices = getattr(response, "choices", None) or []
        first_choice = choices[0] if choices else None
        truncated = getattr(first_choice, "finish_reason", None) == "length"
        message = getattr(first_choice, "message", None)
        content = getattr(message, "content", "") or ""
        total = getattr(usage, "total_tokens", None)
        usage_reported = type(total) is int and total >= 0 and (not content or total > 0)
        cached = _optional_usage_count(getattr(prompt_details, "cached_tokens", None))
        if cached is None:
            cached = _optional_usage_count(getattr(usage, "prompt_cache_hit_tokens", None))
        prompt_count = _optional_usage_count(getattr(usage, "prompt_tokens", None))
        if prompt_count is None or (cached is not None and cached > prompt_count):
            cached = None
        self.llm_calls.append(
            {
                "stage": stage,
                "role": role,
                "model": model,
                "subject": _clean(subject, 180),
                "status": "needs_repair" if error and truncated else "failed" if error else "passed",
                "output_recovery": ("needs_repair" if error else "accepted_after_validation") if truncated else "",
                "usage_reported": usage_reported,
                "prompt_tokens": _integer(getattr(usage, "prompt_tokens", 0)),
                "completion_tokens": _integer(
                    getattr(usage, "completion_tokens", 0)
                ),
                "total_tokens": _integer(getattr(usage, "total_tokens", 0)),
                "reasoning_tokens": _optional_usage_count(getattr(completion_details, "reasoning_tokens", None)),
                "cached_tokens": cached,
                "finish_reason": _clean(
                    str(getattr(first_choice, "finish_reason", "") or ""), 40
                ),
                "response_characters": len(content),
                "error": _clean(str(error), 300) if error else "",
                "elapsed_seconds": round(max(elapsed_seconds, 0), 3) if elapsed_seconds is not None else None,
            }
        )

    def record_origin(self, payload: dict[str, Any]) -> None:
        self.origin_decisions.append(_safe_payload(payload))

    def record_candidate(self, payload: dict[str, Any]) -> None:
        self.candidate_decisions.append(_safe_payload(payload))

    def event(self, stage: str, status: str, detail: str) -> None:
        self.events.append(
            {
                "stage": stage,
                "status": status,
                "detail": _clean(detail, 500),
            }
        )

    def checkpoint(self, stats: dict[str, Any]) -> None:
        """保留最近一份部分运行统计，供中途异常审计使用。"""

        self.last_stats = _safe_payload(stats)

    def write(
        self,
        stats: dict[str, Any] | None = None,
        *,
        status: str = "completed",
        output_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        directory = Path(
            output_dir
            if output_dir is not None
            else os.getenv("AI_RADAR_AUDIT_DIR", "logs")
        )
        directory.mkdir(parents=True, exist_ok=True)
        review_archive.checkpoint()
        totals = self.token_totals()
        self.last_stats = _safe_payload(stats or {})
        payload = {
            "runtime": runtime_provenance(),
            "started_at": self.started_at,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "status": status,
            "pipeline_stats": self.last_stats,
            "llm_summary": totals,
            "llm_calls": self.llm_calls,
            "origin_decisions": self.origin_decisions,
            "candidate_decisions": self.candidate_decisions,
            "events": self.events,
            "privacy_note": (
                "本审计不保存 prompt、模型响应正文或模型私有推理；"
                "只保存阶段、用量、结构化筛选结果与可见失败原因。"
            ),
        }
        json_path = directory / "run_audit_latest.json"
        markdown_path = directory / "run_audit_latest.md"
        json_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        markdown_path.write_text(_render_markdown(payload), encoding="utf-8")
        return {
            **totals,
            "audit_json_path": str(json_path),
            "audit_markdown_path": str(markdown_path),
        }

    def token_totals(self) -> dict[str, Any]:
        by_stage: dict[str, int] = defaultdict(int)
        request_seconds: dict[str, float] = defaultdict(float)
        for item in self.llm_calls:
            by_stage[str(item["stage"])] += _integer(item.get("total_tokens"))
            if item.get("elapsed_seconds") is not None:
                request_seconds[str(item["stage"])] += item["elapsed_seconds"]
        return {
            "llm_call_count": len(self.llm_calls),
            "llm_unreported_usage_count": sum(
                item.get("usage_reported") is not True for item in self.llm_calls
            ),
            "llm_failed_count": sum(
                item.get("status") == "failed" for item in self.llm_calls
            ),
            "llm_truncated_count": sum(item.get("finish_reason") == "length" for item in self.llm_calls),
            "llm_repair_needed_count": sum(item.get("status") == "needs_repair" for item in self.llm_calls),
            "llm_truncated_accepted_count": sum(item.get("output_recovery") == "accepted_after_validation" for item in self.llm_calls),
            "llm_prompt_tokens": sum(
                _integer(item.get("prompt_tokens")) for item in self.llm_calls
            ),
            "llm_completion_tokens": sum(
                _integer(item.get("completion_tokens")) for item in self.llm_calls
            ),
            "llm_reasoning_tokens": sum(
                _integer(item.get("reasoning_tokens")) for item in self.llm_calls
            ),
            "llm_reasoning_usage_missing_count": sum(item.get("reasoning_tokens") is None for item in self.llm_calls),
            "llm_cached_prompt_tokens": sum(_integer(item.get("cached_tokens")) for item in self.llm_calls),
            "llm_cache_usage_missing_count": sum(item.get("cached_tokens") is None for item in self.llm_calls),
            "llm_total_tokens": sum(
                _integer(item.get("total_tokens")) for item in self.llm_calls
            ),
            "llm_tokens_by_stage": dict(sorted(by_stage.items())),
            "llm_request_seconds_by_stage": {key: round(value, 3) for key, value in sorted(request_seconds.items())},
            "llm_timing_unreported_count": sum(item.get("elapsed_seconds") is None for item in self.llm_calls),
        }


def _optional_usage_count(value):
    return value if type(value) is int and value >= 0 else None


def _render_markdown(payload: dict[str, Any]) -> str:
    stats = payload["pipeline_stats"]
    llm = payload["llm_summary"]
    source_counts = stats.get("source_counts") or {}
    runtime = payload.get("runtime") or {}
    from paradigms.run_summary import execution_summary
    execution = execution_summary(stats)
    lines = [
        "# AI 技术范式雷达｜运行审计",
        "",
        f"> 状态：{payload['status']}  ",
        f"> 开始：{payload['started_at']}  ",
        f"> 结束：{payload['finished_at']}",
        f"> 代码：{runtime.get('commit_sha', '')}  ",
        f"> 源码指纹：{runtime.get('source_fingerprint', '')}",
        "",
        "## 执行方式与本期累计",
        "",
        f"- 执行方式：{execution['run_kind']}；本期第 {execution['campaign_attempt']} 次运行",
        f"- 本次执行信息发现：{execution['discovery_executed']}；复用发现快照：{execution['discovery_snapshot_reused']}",
        f"- 本次新增完成：{execution['current_run']}",
        f"- 本期累计（包括此前续跑）：{execution['campaign_cumulative']}",
        f"- 本期待办：{execution['campaign_pending_count']}；全库积压诊断：{execution['global_backlog_count']}（不等于本期待办）",
        "",
        "## 本次运行漏斗（不含前次已完成判断）",
        "",
        f"- 发现快照中的原始材料：{stats.get('origin_count', 0)}（复用时不是本次新增抓取量）",
        f"- 计划机制抽取：{stats.get('planned_analysis_count', 0)}",
        f"- 恢复待抽取积压：{stats.get('pending_origin_backlog_loaded', 0)}",
        f"- 实际机制抽取：{stats.get('analysis_count', 0)}",
        f"- 资格预筛明确排除：{stats.get('origin_prefilter_rejected_count', 0)}",
        f"- 研究前选材（研究/观察，不是技术否定）：{stats.get('research_focus', {})}",
        f"- 当前传播事件召回原点：{stats.get('event_recalled_origins', 0)}；历史召回：{stats.get('history_recall', {})}",
        f"- 进入完整机制 Rubric：{stats.get('origin_full_review_count', 0)}",
        f"- 完成结构化判断：{stats.get('analysis_completed_count', stats.get('analysis_count', 0))}",
        f"- 抽取结构失败、保留待重试：{stats.get('analysis_failed_count', 0)}",
        f"- Technical Report 机制分片续跑：{stats.get('analysis_mechanism_slice_deferred_count', 0)}",
        f"- 用户 safety limit 延后抽取：{stats.get('analysis_safety_deferred_count', 0)}",
        f"- 软时间预算延后抽取：{stats.get('analysis_budget_deferred_count', 0)}",
        f"- 待抽取 backlog 合计：{stats.get('analysis_deferred_count', 0)}",
        f"- 恢复待深挖路线：{stats.get('pending_deep_backlog_loaded', 0)}",
        f"- 计划深挖候选：{stats.get('planned_deep_candidate_count', 0)}",
        f"- 完成深挖候选：{stats.get('deep_candidate_count', 0)}",
        f"- 用户 safety limit 延后深挖：{stats.get('candidate_safety_deferred_count', 0)}",
        f"- 软时间预算延后深挖：{stats.get('candidate_budget_deferred_count', 0)}",
        f"- 执行异常延后深挖：{stats.get('candidate_execution_deferred_count', 0)}",
        f"- 上游来源版本待对齐：{stats.get('candidate_input_deferred_count', 0)}",
        f"- 旧候选研究前信号不足、观察且未深挖：{stats.get('candidate_focus_watch_count', 0)}",
        f"- 研究前选材执行异常（未作技术判断）：{stats.get('candidate_focus_failure_count', 0)}",
        f"- 综合/Rubric 契约未闭合、待重试：{stats.get('candidate_research_incomplete_count', 0)}",
        f"- 历史路线刷新延后合计：{stats.get('refresh_deferred_count', 0)}",
        f"- 历史路线完成检查但无实质变化：{stats.get('refresh_unchanged_count', 0)}",
        f"- 用户 safety limit 延后刷新：{stats.get('refresh_safety_deferred_count', 0)}",
        f"- 软时间预算延后刷新：{stats.get('refresh_budget_deferred_count', 0)}",
        f"- 执行异常延后刷新：{stats.get('refresh_execution_deferred_count', 0)}",
        f"- 合格路线人物归因不足（软约束、不阻断）：{stats.get('delivery_profile_unresolved_count', 0)}",
        f"- 已准入但一手链接待补全：{stats.get('delivery_source_deferred_count', 0)}",
        f"- 技术通过但时效证据不足、留在观察池：{stats.get('freshness_deferred_count', 0)}",
        f"- 最终可报告：{stats.get('high_value_count', 0)}",
        f"- 报告 safety limit 延后：{stats.get('report_safety_deferred_count', 0)}",
        f"- 本次原点完成/计划：{stats.get('current_window_origin_completed_count', 0)}/{stats.get('current_window_origin_planned_count', 0)}",
        f"- 本次路线最终判断闭合/计划：{stats.get('current_window_deep_completed_count', 0)}/{stats.get('current_window_deep_planned_count', 0)}",
        f"- 三类工作耗时（秒）：{(stats.get('research_service') or {}).get('seconds', {})}",
        f"- 首次访问后的修复/人物补充耗时（秒）：{(stats.get('research_service') or {}).get('post_first_visit_seconds', {})}",
        "",
    ]
    selection = stats.get("origin_selection") or {}
    if selection:
        lines.extend([
            "## 原点选材范围（不是技术淘汰）", "",
            f"- 发现 {selection.get('discovered', 0)}；选定 {selection.get('selected', 0)}；其中无发布日期 {selection.get('undated_selected', 0)}",
            f"- 策略：{selection.get('version') or '冻结历史范围'}；有界取材，不代表全量覆盖，未选材料不作技术否定。",
        ])
        discovered = selection.get("source_discovered") or {}
        chosen = selection.get("source_selected") or {}
        lines.extend(f"- {name}：选定 {chosen.get(name, 0)} / 发现 {count}"
                     for name, count in sorted(discovered.items()))
        qualification = selection.get("qualification") or {}
        if qualification:
            lines.append(f"- 名额前资格预筛：候选池 {qualification.get('pool', 0)}；有效回答 {qualification.get('answered', 0)}；明确排除 {qualification.get('screened_out', 0)}；未知/未审 {qualification.get('unknown', 0)}（不作技术否定）")
            if qualification.get("report_preview_screen_out_retained"):
                lines.append(f"  - {qualification['report_preview_screen_out_retained']} 份正式报告的简介预筛建议排除，但仍保留取材资格；未计入排除数。")
        author_selection = selection.get("paper_author_selection") or {}
        census = selection.get("work_census") or {}
        if census:
            lines.extend([
                f"- 工作盘点 {census['total']} 条（含轮转），逐对象去向：{census['outcomes']}。",
                f"- 调度依据（可重叠，非技术结论）：{census['priority_reasons']}。",
                f"- 研究依据：{census['signals']}。未轮到核验/取证不计淘汰；逐条记录见状态库 work_reviews。",
            ])
            allocation = census.get("allocation") or {}
            if "overflow" in allocation:
                lines.extend([
                    f"- 作者核验：计划 {allocation['identity_planned']} 项，实际 {allocation['identity_requests']} 次 GET（含重定向）；优先线索仍待查 {allocation['identity_priority_wait']}，其中最高档 {allocation['identity_top_wait']}。",
                    f"- 内部排位：核验通过 {allocation['verified']}，计划联网取证 {allocation['preflight']}，仅复核已有事件 {allocation['local_only']}，摘要对照补查 {allocation['comparison_probes']}。",
                    f"- 研究基准 {allocation['base']}，符合取材条件 {allocation['eligible']}，其中高优 {allocation['priority']}，入队 {allocation['selected']}（超基准 {allocation['overflow']}）。入队不代表研究完成或已交付。",
                ])
        if author_selection:
            lines.append(f"- 论文作者前置验收及其他原点发布者核验：{author_selection.get('counts', {})}；无取材凭据不送模型，不计技术淘汰。")
            bases = author_selection.get("verified_by_basis") or {}
            if bases:
                lines.append(f"  - 关键作者署名证据通过 {bases.get('key_author', 0)} 篇；"
                             f"已知机构共同作者部分核验通过 {bases.get('known_team_member', 0)} 篇；"
                             f"集体署名与官方仓库互证 {bases.get('verified_collective', 0)} 篇。"
                             "仅表示取材放行，不代表全员已核验。")
            lines.extend(f"  - {row['fingerprint']}：{row['status']} / {row['reason']}"
                         for row in author_selection.get("deferred", [])[:12])
        if stats.get("paper_author_deferred_routes"):
            lines.append(f"- 旧路线待补论文人物凭据：{len(set(stats['paper_author_deferred_routes']))}；不覆写既有技术结论。")
        if stats.get("publication_retries"):
            lines.append(f"- 补写复用历史研究检查点 {len(stats['publication_retries'])} 条，不计作新增模型请求；仍须通过本期时效和交付去重。")
        dates = stats.get("publication_date_resolution") or {}
        if dates:
            lines.append(f"- 原文首发日期核对：{dates}；发生在来源版本绑定之前，失败不伪装为旧材料或技术淘汰。")
        if stats.get("dependency_origin_count"):
            lines.append(f"- 已选路线新增上游补审：{stats['dependency_origin_count']}；独立依赖账本，不重排初始冻结取材范围。")
        excluded = selection.get("origin_qualification_exclusions") or []
        if excluded:
            lines.append(f"- 廉价资格预筛未入选：{len(excluded)} 条；逐原点标题、URL 和原始理由见 JSON。")
        reports = selection.get("formal_report_selection") or []
        if reports:
            lines.append("- 已识别的官方仓库报告（仅取材状态，读原文与抽取结果分别记录）：")
            for row in reports[:30]:
                lines.append(f"  - {row['title']}：{row['status']}；{row['url']}。{row['reason']}")
        lines.append("")
    lines.extend(["## 信源返回量（取材快照；续跑不代表本次重新请求）", ""])
    if source_counts:
        lines.extend(f"- {name}：{count}" for name, count in source_counts.items())
    else:
        lines.append("- 本轮未写入结构化信源计数。")
    coverage = stats.get("frontier_coverage") or {}
    announced = coverage.get("official_report_announcements") or []
    repositories = coverage.get("official_repositories") or {}
    report_links = repositories.get("official_report_links") or []
    lookups = repositories.get("official_report_repository_lookups") or {}
    readme_failures = repositories.get("official_report_readme_failures") or {}
    if announced or report_links:
        lines.extend(["", "## 官方正式报告入口", "",
                      f"- 发布页报告入口 {len(announced)} 个；解析到官方仓库 PDF 链接 {len(report_links)} 个。链接发现不等于正文已核验。"])
        for row in announced[:30]:
            lines.append(f"  - {row['announcement']} → {row['repository']}：{row['status']}")
        for root, status in list(lookups.items())[:30]:
            lines.append(f"  - GitHub {root}：{status}；README：{readme_failures[root]}" if root in readme_failures
                         else f"  - GitHub {root}：{status}")
    input_exclusions = coverage.get("origin_input_exclusions") or []
    if input_exclusions:
        reasons = defaultdict(int)
        for item in input_exclusions:
            reasons[str(item.get("reason", "unknown"))] += 1
        lines.extend(["", "## 输入内容诊断", "",
                      f"- 未作为技术原点使用：{len(input_exclusions)} 条；按原因 {dict(reasons)}",
                      "- 招聘/账户页是取材资格排除；访问挑战是可重试的来源缺口，不是技术否定。逐对象 URL/来源在 JSON pipeline_stats.frontier_coverage.origin_input_exclusions 中保留。"])
    domains = coverage.get("domains") or {}
    lines.extend(["", "## 前沿领域覆盖审计", ""])
    if domains:
        lines.append(
            f"- 覆盖地图：{coverage.get('landscape_version', 'unknown')}；"
            f"本轮命中 {coverage.get('covered_domains', 0)}/"
            f"{coverage.get('total_domains', len(domains))} 个领域"
        )
        labels = {
            "covered": "已查询并命中",
            "searched_zero_hits": "已查询但零命中",
            "query_failed": "查询失败",
            "not_executed": "未执行",
        }
        for value in domains.values():
            lines.append(
                f"- {value.get('label')}："
                f"{labels.get(value.get('status'), value.get('status'))}；"
                f"{value.get('hits', 0)} 条"
            )
    else:
        lines.append("- 本轮未写入结构化领域覆盖；不能把零候选解释为零创新。")
    recall_lanes = coverage.get("recall_lanes") or {}
    lines.extend(["", "## 独立召回车道", ""])
    if recall_lanes:
        lane_labels = {
            "covered": "成功并命中",
            "searched_zero_hits": "成功但零命中",
            "query_failed": "执行失败",
            "not_executed_rate_limited": "因上游限流未执行",
            "not_executed_upstream_unavailable": "因上游不可用未执行",
            "not_executed_transport_failure": "因网络故障未执行",
            "not_executed_safety_limit": "因用户 safety limit 未执行",
        }
        for name, value in recall_lanes.items():
            lines.append(
                f"- {name}："
                f"{lane_labels.get(value.get('status'), value.get('status'))}；"
                f"{value.get('hits', 0)} 条"
            )
    else:
        lines.append("- 本轮没有记录术语、人物、报告和精确补录车道状态。")
    academic_indexes = coverage.get("academic_indexes") or {}
    lines.extend(["", "## 学术索引请求健康度（取材快照）", ""])
    if academic_indexes:
        for name, value in academic_indexes.items():
            planned = value.get("planned_queries", value.get("queries", 0))
            lines.append(
                f"- {name}：{value.get('status')}；"
                f"查询 {value.get('completed_queries', 0)}/"
                f"{planned}；"
                f"HTTP 请求 {value.get('requests', 0)}；"
                f"429 {value.get('rate_limited_requests', 0)}；"
                f"短暂故障重试 {value.get('transient_retries', 0)}；"
                f"结果 {value.get('results', 0)}；"
                f"未执行 {value.get('not_executed_queries', 0)}"
            )
    else:
        lines.append("- 本轮没有记录 arXiv/OpenAlex/OpenReview 请求与限流状态。")
    official = coverage.get("official_pages") or {}
    lines.extend(["", "## 官方研究入口健康度", ""])
    if official:
        lines.extend(
            [
                f"- 已检查：{official.get('checked_pages', 0)}/"
                f"{official.get('total_pages', 0)}",
                f"- 请求失败：{official.get('request_failed', 0)}；"
                f"解析零链接：{official.get('parse_zero_links', 0)}；"
                f"详情失败：{official.get('detail_failures', 0)}",
                f"- 形成原点：{official.get('evidence', 0)}",
            ]
        )
        for url, value in (official.get("pages") or {}).items():
            if value.get("status") in {"request_failed", "parse_zero_links"} or int(
                value.get("detail_failures", 0) or 0
            ):
                lines.append(
                    f"  - {url}：{value.get('status')}；"
                    f"详情失败 {value.get('detail_failures', 0)}"
                )
    else:
        lines.append("- 本轮没有记录逐入口状态，不能确认公司研究页是否真实可解析。")
    lines.extend(
        [
            "",
            "## 模型用量",
            "",
            f"- 调用：{llm['llm_call_count']} 次；失败 {llm['llm_failed_count']} 次；截断待补全 {llm.get('llm_repair_needed_count', 0)} 次；截断但校验可用 {llm.get('llm_truncated_accepted_count', 0)} 次",
            f"- 用量未确认：{llm.get('llm_unreported_usage_count', 0)} 次；不能将缺失用量视为测得零",
            f"- 输入 tokens：{llm['llm_prompt_tokens']}",
            f"- 输出 tokens：{llm['llm_completion_tokens']}",
            f"- 已确认缓存命中输入 tokens：{llm.get('llm_cached_prompt_tokens', 0)}；细分未报告 {llm.get('llm_cache_usage_missing_count', 0)} 次，不视为零命中；命中部分仍包含在输入总数内",
            f"- 已确认 reasoning tokens 下限：{llm['llm_reasoning_tokens']}；细分未报告 {llm.get('llm_reasoning_usage_missing_count', 0)} 次，不能当作零思考",
            f"- 合计 tokens：{llm['llm_total_tokens']}",
        ]
    )
    for stage, value in llm["llm_tokens_by_stage"].items():
        lines.append(f"  - {stage}：{value}")
    if llm.get("llm_request_seconds_by_stage"):
        lines.extend(["", "### 模型请求耗时", "", "各阶段为已记录请求耗时之和，并发时不能当作墙上耗时；未记录耗时不是零。"])
        lines.extend(f"- {stage}：{seconds:.3f} 秒" for stage, seconds in llm["llm_request_seconds_by_stage"].items())
    lines.extend(["", "## 原始材料筛选记录", ""])
    if payload["origin_decisions"]:
        for item in payload["origin_decisions"]:
            verdict = "进入候选" if item.get("initial_gate_passed") else "未进入候选"
            reason = (
                item.get("gate_reason")
                or item.get("rubric_decision_reason")
                or item.get("rejection_reason")
                or "通过"
            )
            if item.get("priority_review"):
                reason = (
                    "高势能原点进入二次技术复核；初筛 Rubric 仅达到观察区间，"
                    "不代表自动进入报告"
                )
            rubric = _rubric_summary(item)
            lines.append(
                f"- **{item.get('title', '未命名材料')}**：{verdict}；{reason}{rubric}"
            )
    else:
        lines.append("- 没有完成机制抽取。")
    lines.extend(["", "## 范式准入记录", ""])
    if payload["candidate_decisions"]:
        for item in payload["candidate_decisions"]:
            verdict = "进入报告" if item.get("reportable") else "留在观察池"
            admission = item.get("admission_reason") or "无单独发布者准入说明"
            final_reason = (
                item.get("rejection_reason")
                or item.get("rubric_decision_reason")
                or "Rubric 判定进入报告"
            )
            components = item.get("mental_model_components") or []
            scaffold = (
                f"；心智模型脚手架已形成 {len(components)} 个有效部件"
                if components
                else "；心智模型脚手架未形成"
            )
            lines.append(
                f"- **{item.get('name', '未命名路线')}**："
                f"{verdict}；发布者/社区依据：{admission}；"
                f"最终依据：{final_reason}{_rubric_summary(item)}{scaffold}"
            )
    else:
        lines.append("- 没有形成范式级候选。")
    lines.extend(["", "## 运行事件", ""])
    if payload["events"]:
        for item in payload["events"]:
            lines.append(
                f"- `{item.get('stage')}` {item.get('status')}：{item.get('detail')}"
            )
    else:
        lines.append("- 无额外事件。")
    lines.extend(["", f"> {payload['privacy_note']}", ""])
    return "\n".join(lines)


def _safe_payload(payload: dict[str, Any]) -> dict[str, Any]:
    # 审计可以被外部网页元数据和模型结构化字段间接影响。递归裁剪，避免
    # 任意深对象、超长数组或密钥意外进入邮件附件。
    return {
        _clean(key, 120): _safe_value(value, depth=0)
        for key, value in list(payload.items())[:200]
    }


def _safe_value(value: Any, *, depth: int) -> Any:
    if depth >= 6:
        return _clean(value, 500)
    if isinstance(value, Path):
        return _clean(str(value), 1000)
    if isinstance(value, str):
        return _clean(value, 1000)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {
            _clean(key, 120): _safe_value(item, depth=depth + 1)
            for key, item in list(value.items())[:200]
        }
    if isinstance(value, (list, tuple, set)):
        return [_safe_value(item, depth=depth + 1) for item in list(value)[:200]]
    return _clean(str(value), 500)


def _rubric_summary(item: dict[str, Any]) -> str:
    version = item.get("rubric_version")
    decision = item.get("rubric_decision")
    score = item.get("rubric_score")
    dimensions = item.get("rubric_dimension_scores") or {}
    if not version and not decision:
        return ""
    summary = (
        f"；Rubric {version or '未标版本'}：{score} 分，"
        f"决策 `{decision or 'unknown'}`"
    )
    if dimensions:
        summary += "；维度：" + "、".join(
            f"{name}={value}" for name, value in dimensions.items()
        )
    weak = [
        answer
        for answer in item.get("rubric_answers") or []
        if isinstance(answer, dict)
        and answer.get("source", "model") == "model"
        and float(answer.get("value", 0) or 0) <= 0.2
    ]
    weak.sort(key=lambda answer: -float(answer.get("weight", 0) or 0))
    if weak:
        summary += "；主要未闭合：" + "、".join(
            str(answer.get("question", answer.get("criterion_id", "")))
            for answer in weak[:2]
        )
    return summary


def _integer(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _clean(value: Any, limit: int) -> str:
    text = str(value or "").replace("\x00", "")
    for name in (
        "SUB_AGENT_LLM_API_KEY",
        "MAIN_AGENT_LLM_API_KEY",
        "OPENALEX_API_KEY",
        "SEMANTIC_SCHOLAR_API_KEY",
        "GITHUB_TOKEN",
        "TWITTER_BEARER_TOKEN",
        "TAVILY_API_KEY",
        "REDDIT_CLIENT_SECRET",
        "SMTP_PASSWORD",
    ):
        secret = str(getattr(config, name, "") or "")
        if len(secret) >= 6:
            text = text.replace(secret, "***")
    return text[:limit]


run_audit = RunAudit()
