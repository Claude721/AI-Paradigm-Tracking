"""
AI 技术范式雷达 - 一键运行入口
技术范式捕捉、关键人物追踪与 durable delivery 系统

Usage:
    python main.py              # 立即执行一次完整的范式研究流水线
    python main.py --setup      # 交互式配置环境变量（首次使用推荐）
    python main.py --status     # 查看当前配置状态
    python main.py --inspect-state # 查看研究/交付队列健康度；不请求外部服务
    python main.py --schedule   # 启动定时任务模式（默认每周一 08:00）
    python main.py --report     # 续投或重建已闭合历史报告（不重新拉取数据）
    python main.py --resume-research # 只续跑原窗口的未完成批次，不启动新发现
    python main.py --doctor     # 零网络静态配置检查
    python main.py --smoke-test # 小成本真实接口检查，不发送邮件
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sqlite3
import sys
from contextlib import contextmanager
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import config
from runtime_clock import scheduled_date
from runtime_provenance import runtime_provenance


def _redacted_log_text(value: str) -> str:
    secret_names = (
        "SUB_AGENT_LLM_API_KEY",
        "MAIN_AGENT_LLM_API_KEY",
        "OPENALEX_API_KEY",
        "SEMANTIC_SCHOLAR_API_KEY",
        "GITHUB_TOKEN",
        "TWITTER_BEARER_TOKEN",
        "TAVILY_API_KEY",
        "REDDIT_CLIENT_SECRET",
        "SMTP_PASSWORD",
    )
    result = value
    for name in secret_names:
        secret = str(getattr(config, name, "") or "")
        if len(secret) < 6:
            continue
        result = result.replace(secret, "***")
        encoded = quote(secret, safe="")
        if encoded != secret:
            result = result.replace(encoded, "***")
    return result


class _SecretRedactingFormatter(logging.Formatter):
    """Redact configured secrets from messages and formatted tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        return _redacted_log_text(super().format(record))


def setup_logging() -> None:
    log_formatter = _SecretRedactingFormatter(
        "%(asctime)s | %(levelname)-7s | %(name)-25s | %(message)s",
        datefmt="%H:%M:%S"
    )
    
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(log_formatter)
    handlers = [stream_handler]
    
    # 添加滚动文件日志支持
    log_dir = Path("logs")
    log_dir.mkdir(exist_ok=True)
    file_handler = TimedRotatingFileHandler(
        filename=log_dir / "sourcing.log",
        when="midnight",
        interval=1,
        backupCount=30,
        encoding="utf-8"
    )
    file_handler.setFormatter(log_formatter)
    handlers.append(file_handler)

    # 每次命令单独覆盖一份本轮日志，便于邮件附件和 Actions 审计；滚动日志
    # 仍保留 30 天用于本机连续排查。
    current_file_handler = logging.FileHandler(
        filename=log_dir / "current_run.log",
        mode="w",
        encoding="utf-8",
    )
    current_file_handler.setFormatter(log_formatter)
    handlers.append(current_file_handler)

    logging.basicConfig(
        level=getattr(logging, config.LOG_LEVEL, logging.INFO),
        handlers=handlers,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("openai").setLevel(logging.WARNING)


logger = logging.getLogger("main")


@contextmanager
def _pipeline_lock():
    """Prevent two local processes from mutating one SQLite/outbox concurrently."""

    db_path = (
        config.DB_PATH
        if config.PIPELINE_MODE == "legacy"
        else config.PARADIGM_DB_PATH
    )
    lock_path = db_path.with_suffix(db_path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+", encoding="utf-8")
    lock_backend = ""
    try:
        try:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_backend = "fcntl"
        except ImportError:
            import msvcrt

            handle.seek(0)
            if not handle.read(1):
                handle.write("0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            lock_backend = "msvcrt"
        except BlockingIOError as exc:
            raise RuntimeError("已有另一份 AI Radar 流水线正在运行") from exc
        except OSError as exc:
            raise RuntimeError("已有另一份 AI Radar 流水线正在运行") from exc
        yield
    finally:
        try:
            if lock_backend == "fcntl":
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            elif lock_backend == "msvcrt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        handle.close()


def _check_env() -> None:
    """启动前检查关键环境变量"""
    from agents.llm_utils import resolve_all

    resolved_models = resolve_all()
    from healthcheck import _model_check
    invalid = [_model_check(model.role, model) for model in resolved_models]
    invalid = [check for check in invalid if check.status == "missing"]
    if invalid:
        raise RuntimeError("研究模型配置无效；请核对 LLM_* / 角色覆盖配置：" + "；".join(check.note for check in invalid))
    if not config.GITHUB_TOKEN:
        logger.info(
            "GITHUB_TOKEN 未配置，技术范式流水线会跳过 GitHub Search，"
            "不会匿名消耗共享限额"
        )


def _print_model_banner() -> None:
    """启动时打印模型解析摘要"""
    from agents.llm_utils import resolve_all
    sub, main = resolve_all()
    logger.info("模型配置解析完成:")
    for line in sub.summary_lines():
        logger.info(line)
    for line in main.summary_lines():
        logger.info(line)
    if sub.label == main.label:
        logger.info(f"  (子Agent 与 主Agent 使用同一模型: {sub.label})")


def _weekly_fragments(store, job):
    from reports.paradigm_generator import _route_fragment_key
    fragments = store.load_report_fragments(job.delivery_key)
    frozen_keys = job.stats.get("publication_draft_keys") or {}
    keys = list(dict.fromkeys([_route_fragment_key(item) for item in job.candidates]
                             + list(frozen_keys.values())))
    restored = store.campaigns.cache_get_many("weekly_publication_draft", keys)
    fragments = {**{key: value.get("content", "") for key, value in restored.items()
                   if isinstance(value, dict)}, **fragments}
    for item in job.candidates:
        frozen = frozen_keys.get(item.key, "")
        if frozen and frozen in fragments:
            fragments.setdefault(_route_fragment_key(item), fragments[frozen])
    return fragments


def _repair_weekly_publication(store, job, route_fragments, *, recovery_parent=False):
    """Recheck frozen prose and assemble a smaller delivery, without a model.

    Even an assembly-wide defect produces a truthful receipt, not an invented
    technical conclusion or a rollback into the research queue.
    """
    from reports.paradigm_generator import (
        ParadigmReportGenerator, _publication_route_violations,
        _route_fragment_key, _editorial_violations,
    )
    from paradigms.weekly_delivery import current_research_keys, publication_stats
    from run_audit import run_audit

    selected, drafts, fragments = [], [], {}
    excluded = dict(job.stats.get("publication_excluded") or {})
    frozen_keys = job.stats.get("publication_draft_keys") or {}
    # Reconcile is a research operation: it may reopen work when model/policy
    # configuration changes. Delivery only reads the committed ledger.
    ledger = store.campaigns.snapshot(job.stats["research_campaign"]["campaign_id"])
    if recovery_parent:
        # plan_recovery already verifies the exact snapshot except the
        # status-only legacy requeue, restored after the replacement commits.
        closed = {row["key"] for row in ledger["execution_receipts"]
                  if row["kind"] in {"deep", "refresh"} and row["outcome"] == "completed"}
    else:
        closed = current_research_keys(store, job.candidates, ledger, frozen=job.stats["research_campaign"])
    for item in job.candidates:
        key = _route_fragment_key(item)
        # Persisted old-policy keys are associated with this frozen input,
        # never recovered by a loose route-name search through global cache.
        draft = route_fragments.get(key) or route_fragments.get(frozen_keys.get(item.key, ""), "")
        try:
            issues = _publication_route_violations(draft, item)
            if issues or item.key not in closed or not store.candidate_inputs_current(item):
                excluded[item.key] = "PublicationArtifactNotReady"
                continue
        except (sqlite3.Error, OSError):
            raise
        except Exception:
            excluded[item.key] = "PublicationArtifactInvalid"
            continue
        selected.append(item)
        drafts.append(draft)
        fragments[key] = draft
    stats = publication_stats(job.stats, selected, excluded, ledger)
    try:
        content = ParadigmReportGenerator._weekly_content(job.report_date, stats, selected, drafts)
        assembly_failed = bool(selected and _editorial_violations(content, selected, weekly=True))
    except (sqlite3.Error, OSError):
        raise
    except Exception:
        if not selected:
            raise
        assembly_failed = True
    if assembly_failed:
        # A frame/index interaction is not attributable to a technical verdict.
        excluded.update({item.key: "PublicationAssemblyContract" for item in selected})
        selected, fragments = [], {}
        stats = publication_stats(job.stats, selected, excluded, ledger)
        content = ParadigmReportGenerator._weekly_content(job.report_date, stats, [], [])
    stats["publication_draft_keys"] = {item.key: _route_fragment_key(item) for item in selected}
    stats["publication_repaired"] = True
    if recovery_parent:
        stats["publication_recovery_parent"] = job.delivery_key
    with store.transaction():
        replacement = store.replace_weekly_publication(job, selected, stats, fragments)
        store.save_rendered_report(replacement.delivery_key, content.strip() + "\n")
    run_audit.event("weekly_publication", "artifact_repaired",
                    f"最终成稿逐条复核后交付 {len(selected)} 条；未发表 {len(excluded)} 条；研究判断保持不变")
    return store.get_report_job(replacement.delivery_key)


async def _deliver_paradigm_job(store, generator, job, *, recovered: bool,
                                _publication_repair_allowed: bool = True) -> dict:
    """渲染并投递一个持久化 outbox 任务，不重新执行研究。"""

    from notifications.email_notifier import send_report_email
    from paradigms.completion import ResearchNotCompleteError, require_completed_research
    from run_audit import run_audit

    stats = dict(job.stats)
    stats["delivery_key"] = job.delivery_key
    stats["delivery_recovered"] = recovered
    if job.status == "delivered":
        stats["delivery_duplicate_skipped"] = True
        run_audit.event(
            "report_outbox",
            "duplicate_skipped",
            f"交付任务 {job.delivery_key[:12]} 已完成，不重复发送邮件",
        )
        stats.update(run_audit.write(stats, status="duplicate_skipped"))
        stats["email_sent"] = False
        return stats

    try:
        require_completed_research(stats, content=job.report_content, candidates=job.candidates)
    except ResearchNotCompleteError as exc:
        store.quarantine_report_job(
            job.delivery_key, exc, failure_kind="research_not_complete",
            requeue_candidates=False,
        )
        stats.update({
            "delivery_quarantined": True,
            "delivery_failure_kind": "research_not_complete",
            "delivery_last_error": str(exc),
            "result_kind": "research_blocked", "email_sent": False,
        })
        run_audit.event("report_outbox", "quarantined", str(exc))
        stats.update(run_audit.write(stats, status="delivery_rejected"))
        return stats

    report_path = generator.output_dir / job.report_name
    report_path.parent.mkdir(parents=True, exist_ok=True)
    from paradigms.weekly_delivery import publication_current
    if _publication_repair_allowed and not publication_current(store, job):
        repaired = _repair_weekly_publication(store, job, _weekly_fragments(store, job))
        return await _deliver_paradigm_job(store, generator, repaired, recovered=recovered,
                                          _publication_repair_allowed=False)
    rendered = bool(job.report_content)
    if rendered:
        from reports.paradigm_generator import _editorial_violations

        persisted_violations = _editorial_violations(
            job.report_content,
            job.candidates,
            weekly=stats.get("delivery_contract_version") == 5,
        )
        if stats.get("delivery_contract_version") == 5 and not job.candidates:
            # A receipt is not a technical memo, but is still a constrained
            # artifact: never reuse arbitrary/tampered prose or added URLs.
            expected_receipt = generator._weekly_content(job.report_date, stats, [], [])
            persisted_violations = ([] if job.report_content.strip() == expected_receipt.strip()
                                    else ["持久化运行回执与真实冻结范围不符"])
        if persisted_violations:
            store.invalidate_rendered_report(
                job.delivery_key,
                "持久化报告不再满足当前交付契约："
                + "；".join(persisted_violations[:8]),
            )
            rendered = False
            run_audit.event(
                "report_outbox",
                "stale_render_invalidated",
                f"历史报告制品 {job.delivery_key[:12]} 未通过当前 URL/编辑"
                "质量契约，已回退到待渲染；研究快照保持不变",
            )
    if rendered:
        report_path.write_text(job.report_content, encoding="utf-8")
        run_audit.event(
            "report_outbox",
            "reused",
            f"复用已通过质量门槛的报告制品 {job.delivery_key[:12]}",
        )
    else:
        try:
            render_attempt = store.begin_render_attempt(job.delivery_key)
            stats["delivery_render_attempt"] = render_attempt
            route_fragments = store.load_report_fragments(job.delivery_key)
            if stats.get("delivery_contract_version") == 5:
                route_fragments = _weekly_fragments(store, job)
            if route_fragments:
                run_audit.event(
                    "report_outbox",
                    "fragments_restored",
                    f"恢复 {len(route_fragments)} 条已通过质量闸门的路线草稿",
                )
            report_path = await asyncio.wait_for(
                generator.generate(
                    job.candidates,
                    stats,
                    report_date=job.report_date,
                    route_fragments=route_fragments,
                    save_route_fragment=lambda fragment_key, content: (
                        store.save_report_fragment(
                            job.delivery_key,
                            fragment_key,
                            content,
                        )
                    ),
                ),
                timeout=config.PARADIGM_REPORT_TIMEOUT_SECONDS,
            )
            store.save_rendered_report(
                job.delivery_key,
                report_path.read_text(encoding="utf-8"),
            )
            rendered = True
        except Exception as exc:
            if isinstance(exc, sqlite3.Error) or isinstance(exc, OSError) and not isinstance(exc, TimeoutError):
                # A genuine filesystem/SQLite failure is not a bad route or
                # a reason to modify/reseal publication and pretend success.
                raise
            from reports.paradigm_generator import (
                ReportInputContractError,
                ReportQualityContractError,
            )

            permanent_contract_failure = isinstance(
                exc,
                (ReportInputContractError, ReportQualityContractError),
            )
            retry_exhausted = (
                not permanent_contract_failure
                and stats.get("delivery_render_attempt", 0)
                >= config.PARADIGM_REPORT_MAX_RENDER_ATTEMPTS
            )
            if stats.get("delivery_contract_version") == 5 and _publication_repair_allowed:
                repaired = _repair_weekly_publication(store, job, route_fragments)
                return await _deliver_paradigm_job(
                    store, generator, repaired, recovered=recovered,
                    _publication_repair_allowed=False)
            if permanent_contract_failure or retry_exhausted:
                failure_kind = (
                    "report_input_contract"
                    if isinstance(exc, ReportInputContractError)
                    else "report_quality_contract"
                    if isinstance(exc, ReportQualityContractError)
                    else "render_retry_exhausted"
                )
                store.quarantine_report_job(
                    job.delivery_key,
                    exc,
                    failure_kind=failure_kind,
                )
                stats.update(
                    {
                        "delivery_quarantined": True,
                        "delivery_failure_kind": failure_kind,
                        "delivery_last_error": str(exc)[:500],
                        "result_kind": "delivery_quarantined",
                        "email_sent": False,
                    }
                )
                run_audit.event(
                    "report_outbox",
                    "quarantined",
                    f"报告任务 {job.delivery_key[:12]} 已隔离（{failure_kind}）；"
                    + ("研究判断与路线草稿保持不变，不再阻塞后续交付"
                     if stats.get("delivery_contract_version") == 5 else
                     "冻结候选已原子退回 pending_deep，不再阻塞后续研究"),
                )
                audit_summary = run_audit.write(
                    stats,
                    status="delivery_quarantined",
                )
                stats.update(audit_summary)
                stats["audit_attachments"] = [
                    audit_summary["audit_markdown_path"],
                    "logs/current_run.log",
                ]
                return stats
            store.record_delivery_failure(
                job.delivery_key,
                exc,
                rendered=False,
                failure_kind="render_transient",
            )
            run_audit.event(
                "report_outbox",
                "render_failed",
                f"报告任务 {job.delivery_key[:12]} 第 "
                f"{stats.get('delivery_render_attempt', 0)} 次渲染失败；"
                "已保留候选快照和通过闸门的路线草稿",
            )
            raise

    # Rendering is asynchronous. Check the exact judgments again before
    # handing the artifact to the sender or recording local confirmation.
    if not publication_current(store, job):
        if not _publication_repair_allowed:
            raise ResearchNotCompleteError(["周报重封后研究检查点再次变化，保留待交付快照"])
        repaired = _repair_weekly_publication(store, job, _weekly_fragments(store, job))
        return await _deliver_paradigm_job(store, generator, repaired, recovered=recovered,
                                          _publication_repair_allowed=False)
    stats["report_path"] = str(report_path)
    if stats.get("delivery_contract_version") == 5:
        from research_archive import review_archive
        # Rendering is not an SMTP acknowledgement. Preserve even a memo
        # whose subsequent delivery or state upload fails.
        review_archive.snapshot("rendered", (stats.get("research_campaign") or {}).get("campaign_id"),
            lambda: dict(delivery_key=job.delivery_key, report_date=job.report_date,
                         delivery_scope=stats["delivery_scope"],
                         publication_excluded=stats.get("publication_excluded", {}),
                         ordered_keys=[candidate.key for candidate in job.candidates],
                         content=Path(report_path).read_text(encoding="utf-8")))
    audit_summary = run_audit.write(
        stats,
        status=(
            "recovered_delivery"
            if recovered
            else "completed"
        ),
    )
    stats.update(audit_summary)
    stats["audit_attachments"] = [
        audit_summary["audit_markdown_path"],
        "logs/current_run.log",
    ]

    if not config.EMAIL_PUSH_ENABLED:
        store.mark_delivery_delivered(job.delivery_key, report_path)
        stats["email_sent"] = False
        return stats

    store.begin_delivery_attempt(job.delivery_key)
    try:
        email_sent = await send_report_email(
            report_path,
            stats,
            delivery_key=job.delivery_key,
        )
    except Exception as exc:
        store.record_delivery_failure(
            job.delivery_key,
            exc,
            rendered=rendered,
            failure_kind="smtp_transient",
        )
        run_audit.event(
            "report_outbox",
            "send_failed",
            f"报告任务 {job.delivery_key[:12]} 邮件失败，已保留报告制品",
        )
        raise
    stats["email_sent"] = email_sent
    if email_sent:
        store.mark_delivery_delivered(job.delivery_key, report_path)
    else:
        store.record_delivery_failure(
            job.delivery_key,
            "SMTP 未确认发送，保留为待交付",
            rendered=rendered,
            failure_kind="smtp_unconfirmed",
        )
        if config.EMAIL_PUSH_REQUIRED:
            raise RuntimeError("SMTP 未确认发送，必需邮件交付失败；报告保持待投递，研究判断未回滚")
    return stats


async def _run_pipeline_once(*, resume_only: bool = False, expected_campaign_id: str = "") -> dict:
    """执行一次流水线；研究检查点与正式交付使用独立状态。"""

    from run_audit import run_audit

    run_audit.reset()
    _check_env()
    _print_model_banner()
    if expected_campaign_id and not resume_only:
        raise RuntimeError("指定批次身份只能用于严格研究续跑")
    if resume_only and config.PIPELINE_MODE == "legacy":
        raise RuntimeError("--resume-research 仅适用于范式研究")
    if config.PIPELINE_MODE == "legacy":
        from agents.orchestrator import Orchestrator

        orchestrator = Orchestrator()
    else:
        from agents.paradigm_orchestrator import ParadigmOrchestrator
        from reports.paradigm_generator import ParadigmReportGenerator

        orchestrator = ParadigmOrchestrator()
        if resume_only:
            active = orchestrator.store.campaigns.active(load_discovery=False)
            if active is None:
                raise RuntimeError("没有待续跑研究批次；拒绝创建新期或发送其他历史报告")
            if expected_campaign_id and active.campaign_id != expected_campaign_id:
                raise RuntimeError("续跑批次身份不匹配；拒绝读取新期或发送其他批次报告")
        generator = ParadigmReportGenerator()
        quarantined_recovery: dict = {}
        pending_job = orchestrator.store.load_pending_report_job()
        if pending_job is not None:
            if resume_only and (pending_job.stats.get("research_campaign") or {}).get("campaign_id") != active.campaign_id:
                raise RuntimeError("待投递报告不属于续跑批次；拒绝发送其他历史报告")
            logger.warning(
                "发现未完成交付 %s（状态=%s），本次只复用研究结果完成报告/邮件",
                pending_job.delivery_key[:12],
                pending_job.status,
            )
            result = await _deliver_paradigm_job(
                orchestrator.store,
                generator,
                pending_job,
                recovered=True,
            )
            if not result.get("delivery_quarantined"):
                result["recovered_delivery_only"] = True
                run_audit.event(
                    "report_outbox",
                    "recovered",
                    f"已完成历史待交付任务 {pending_job.delivery_key[:12]}；"
                    "为避免恢复耗时与新研究叠加触发云端硬超时，本次不再启动新研究",
                )
                return result
            quarantined_recovery = {
                "recovered_delivery_quarantined": True,
                "recovered_delivery_key": pending_job.delivery_key,
                "recovered_delivery_failure_kind": result.get(
                    "delivery_failure_kind", ""
                ),
            }
            logger.warning(
                "历史交付 %s 已隔离，研究快照已保留；本轮继续执行新研究",
                pending_job.delivery_key[:12],
            )

    if resume_only:
        if config.PIPELINE_MODE == "legacy":
            raise RuntimeError("--resume-research 仅适用于范式研究")
        stats = await orchestrator.run(resume_only=True)
    else:
        stats = await orchestrator.run()
    if config.PIPELINE_MODE != "legacy" and quarantined_recovery:
        stats.update(quarantined_recovery)
    if config.PIPELINE_MODE != "legacy":
        from paradigms.completion import ResearchNotCompleteError, require_completed_research

        try:
            require_completed_research(stats)
            report_date = stats.get("report_date") or scheduled_date()
            from paradigms.weekly_delivery import prepare_weekly_delivery
            selected, stats, fragments = await prepare_weekly_delivery(
                orchestrator.store, generator, orchestrator.pending_delivery,
                stats, report_date=report_date,
            )
            with orchestrator.store.transaction():
                job = orchestrator.store.enqueue_report(
                    selected, stats, report_date=report_date,
                )
                for fragment_key, content in fragments.items():
                    orchestrator.store.save_report_fragment(job.delivery_key, fragment_key, content)
        except ResearchNotCompleteError as exc:
            stats.update({
                "result_kind": "research_blocked", "email_sent": False,
                "delivery_failure_kind": "research_not_complete",
                "delivery_blocking_reasons": exc.violations,
                "delivery_last_error": str(exc),
            })
            run_audit.checkpoint(stats)
            run_audit.event("research_completion_gate", "failed", str(exc))
            run_audit.write(stats, status="research_blocked")
            _write_pipeline_result(stats)
            raise
        delivery_result = await _deliver_paradigm_job(
            orchestrator.store,
            generator,
            job,
            recovered=False,
        )
        if delivery_result.get("delivery_quarantined"):
            raise RuntimeError(
                "本轮新报告未通过交付契约，任务已隔离；状态已保存，"
                "研究判断不因交付失败回滚；本轮没有完成报告/邮件交付"
            )
        return delivery_result

    report_path = stats.get("report_path")
    if not report_path:
        report_path = await orchestrator.report_gen.generate(
            orchestrator.store.get_today_projects(),
            orchestrator.store.get_stats(),
            stats,
        )
        stats["report_path"] = str(report_path)

    audit_summary = run_audit.write(stats)
    stats.update(audit_summary)
    stats["audit_attachments"] = [
        audit_summary["audit_markdown_path"],
        "logs/current_run.log",
    ]
    from notifications.email_notifier import send_report_email

    stats["email_sent"] = await send_report_email(Path(report_path), stats)
    return stats


async def run_pipeline(*, resume_only: bool = False, expected_campaign_id: str = "") -> dict:
    """执行流水线；失败时保留研究检查点和未完成交付供下次续跑。"""

    try:
        with _pipeline_lock():
            return await _run_pipeline_once(resume_only=resume_only, expected_campaign_id=expected_campaign_id) if resume_only or expected_campaign_id else await _run_pipeline_once()
    except Exception:
        logger.exception("本次任务失败；保留已完成研究检查点供下次续跑")
        from run_audit import run_audit

        try:
            run_audit.event(
                "pipeline",
                "failed",
                "本轮失败；研究检查点未回滚，未成功发送的报告仍处于待交付状态",
            )
            run_audit.write(
                run_audit.last_stats
                or {"pipeline_mode": config.PIPELINE_MODE},
                status="failed",
            )
        except Exception:
            # 审计属于故障证据，写盘失败必须可见，但不能覆盖原始业务异常。
            logger.exception("失败审计写盘失败")
        raise


def _write_pipeline_result(result: dict) -> Path:
    """Write a non-secret workflow marker, including blocked research runs."""

    output = Path("logs/pipeline_result.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    recovered_only = bool(result.get("recovered_delivery_only"))
    research_executed = not recovered_only
    research_incomplete = bool(
        result.get("research_incomplete", result.get("run_incomplete", False))
    )
    coverage_incomplete = bool(result.get("coverage_incomplete"))
    from paradigms.completion import research_completion_violations
    from paradigms.run_summary import execution_summary
    summary = execution_summary(result)
    payload = {
        "runtime": runtime_provenance(),
        "recovered_delivery_only": recovered_only,
        "execution_summary": summary,
        "research_executed": research_executed,
        # Backwards-compatible names now mean a NEW discovery/research batch,
        # not any invocation that happens to do one more research step.
        "fresh_research_executed": summary["run_kind"] == "new_research",
        "fresh_research_completed": bool(
            summary["run_kind"] == "new_research" and not research_completion_violations(result)
            and not result.get("delivery_quarantined")
            and (result.get("delivery_contract_version") != 5 or
                 not (result.get("research_campaign") or {}).get("pending_total_count", 0)
                 and not result.get("research_stage_interrupted") and not coverage_incomplete)
        ),
        "research_health": result.get("research_health", "unknown"),
        "research_stage_interrupted": bool(result.get("research_stage_interrupted")),
        "delivery_ready": bool(result.get("delivery_ready")),
        "execution_complete": bool(result.get("execution_complete")),
        "publication_excluded": result.get("publication_excluded", {}),
        "published_route_count": result.get("published_route_count", 0),
        "research_incomplete": research_incomplete,
        "coverage_incomplete": coverage_incomplete,
        "pending_work_count": int(result.get("pending_work_count", 0) or 0),
        "delivery_quarantined": bool(result.get("delivery_quarantined")),
        "delivery_failure_kind": str(result.get("delivery_failure_kind", "")),
        "delivery_blocking_reasons": result.get("delivery_blocking_reasons", []),
        "research_campaign": result.get("research_campaign", {}),
        "delivery_contract_version": result.get("delivery_contract_version"),
        "delivery_scope": result.get("delivery_scope", {}),
        "recovered_delivery_quarantined": bool(
            result.get("recovered_delivery_quarantined")
        ),
        "result_kind": str(result.get("result_kind", "")),
        "email_sent": bool(result.get("email_sent")),
        "report_path": str(result.get("report_path", "")),
    }
    for field in ("run_budget_exhausted", "analysis_failed_count", "candidate_execution_deferred_count", "candidate_input_deferred_count",
                  "candidate_research_incomplete_count", "refresh_execution_deferred_count", "evidence_checkpoint_rejected_count",
                  "delivery_profile_deferred_count", "delivery_source_deferred_count", "analysis_safety_deferred_count",
                  "candidate_safety_deferred_count", "refresh_safety_deferred_count", "report_safety_deferred_count"):
        payload[field] = result.get(field, False if field == "run_budget_exhausted" else 0)
    output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return output


async def regenerate_report() -> dict:
    """续投待交付任务，或基于最近已交付候选重新生成报告。"""
    with _pipeline_lock():
        return await _regenerate_report_once()


async def _regenerate_report_once() -> dict:
    from run_audit import run_audit

    run_audit.reset()
    if config.PIPELINE_MODE == "legacy":
        from database.store import ProjectStore
        from reports.generator import ReportGenerator
        store = ProjectStore()
        generator = ReportGenerator()
        stats = store.get_stats()
        report_path = await generator.generate(
            store.get_today_projects(), stats
        )
    else:
        from database.paradigm_store import ParadigmStore
        from reports.paradigm_generator import ParadigmReportGenerator
        store = ParadigmStore()
        generator = ParadigmReportGenerator()
        pending_job = store.load_pending_report_job()
        if pending_job is not None:
            logger.info(
                "--report 发现待交付任务 %s，优先复用研究快照/报告制品续投",
                pending_job.delivery_key[:12],
            )
            result = await _deliver_paradigm_job(
                store, generator, pending_job, recovered=True
            )
            if result.get("delivery_quarantined"):
                raise RuntimeError("旧报告未满足当前完整交付契约，已隔离；请先完成正式研究")
            return result
        job = store.latest_completed_report_job()
        if job is None:
            raise RuntimeError("没有已闭合的历史报告可重生成；请先完成正式研究")
        candidates, stats = job.candidates, dict(job.stats)
        fragments = {}
        if stats.get("delivery_contract_version") == 5:
            from reports.paradigm_generator import _route_fragment_key
            fragments = {key: value.get("content", "") for key, value in store.campaigns.cache_get_many(
                "weekly_publication_draft", [_route_fragment_key(item) for item in candidates]).items()
                if isinstance(value, dict)}
        report_path = await generator.generate(candidates, stats, report_date=job.report_date, route_fragments=fragments)
    logger.info(f"报告已重新生成: {report_path}")
    from notifications.email_notifier import send_report_email
    stats["report_path"] = str(report_path)
    audit_summary = run_audit.write(stats)
    stats.update(audit_summary)
    stats["audit_attachments"] = [
        audit_summary["audit_markdown_path"],
        "logs/current_run.log",
    ]
    stats["email_sent"] = await send_report_email(Path(report_path), stats)
    return stats


async def _run_scheduler() -> None:
    """在当前事件循环中启动每周定时任务。"""
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    _check_env()
    timezone = ZoneInfo(config.SCHEDULE_TIMEZONE)
    logger.info(
        "定时任务启动: 每周 %s %02d:%02d (%s)，回看 %s 天",
        config.SCHEDULE_DAY_OF_WEEK,
        config.SCHEDULE_HOUR,
        config.SCHEDULE_MINUTE,
        config.SCHEDULE_TIMEZONE,
        config.SOURCING_LOOKBACK_DAYS,
    )
    scheduler = AsyncIOScheduler(timezone=timezone)
    scheduler.add_job(
        run_pipeline,
        "cron",
        day_of_week=config.SCHEDULE_DAY_OF_WEEK,
        hour=config.SCHEDULE_HOUR,
        minute=config.SCHEDULE_MINUTE,
        id="weekly_sourcing",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.start()
    try:
        await asyncio.Event().wait()
    finally:
        scheduler.shutdown(wait=False)


def run_scheduler() -> None:
    """启动定时任务模式。"""
    try:
        asyncio.run(_run_scheduler())
    except (KeyboardInterrupt, SystemExit):
        logger.info("定时任务已停止")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="AI Paradigm Radar — 技术范式捕捉与关键人物追踪系统"
    )
    parser.add_argument(
        "--setup",
        action="store_true",
        help="交互式配置环境变量（首次使用推荐）",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="查看当前环境变量配置状态",
    )
    parser.add_argument(
        "--schedule",
        action="store_true",
        help="启动定时任务模式（默认每周一 08:00 自动执行）",
    )
    parser.add_argument(
        "--inspect-state",
        action="store_true",
        help="输出研究批次/队列/outbox 健康度；不请求网络，旧库初始化可迁移",
    )
    parser.add_argument(
        "--report",
        action="store_true",
        help="优先续投失败报告；否则不拉取新数据，重生成最近报告并发送邮件",
    )
    parser.add_argument(
        "--resume-research", action="store_true",
        help="仅续跑已存在的固定研究批次；不启动新期发现，闭合后才交付",
    )
    parser.add_argument("--expected-campaign-id", default="", help="续跑链的批次身份保护；仅与 --resume-research 同用")
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="只做配置体检，不请求任何外部 API",
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help="小成本真实检查各接口；不会运行完整流水线或发送邮件",
    )
    parser.add_argument(
        "--smoke-skip-llm",
        action="store_true",
        help="smoke test 中跳过研究模型请求",
    )
    parser.add_argument(
        "--smoke-skip-smtp",
        action="store_true",
        help="smoke test 中跳过 SMTP 连接与登录",
    )
    parser.add_argument(
        "--smoke-skip-tavily",
        action="store_true",
        help="smoke test 中跳过 Tavily，避免重复消耗 basic request credit",
    )
    parser.add_argument(
        "--notify-failure",
        action="store_true",
        help="仅发送云端任务失败提醒；不运行研究流水线",
    )
    args = parser.parse_args()
    if args.expected_campaign_id and not args.resume_research:
        parser.error("--expected-campaign-id 需要 --resume-research")
    if args.resume_research and any((args.setup, args.status, args.inspect_state, args.schedule, args.report, args.doctor, args.smoke_test, args.notify_failure)):
        parser.error("--resume-research 不得与其他执行模式混用")

    if args.setup:
        from setup_env import run_setup
        run_setup()
    elif args.status:
        from setup_env import _print_status
        _print_status()
    elif args.inspect_state:
        if config.PIPELINE_MODE != "paradigm":
            raise SystemExit("--inspect-state 仅适用于 PIPELINE_MODE=paradigm")
        from database.paradigm_store import ParadigmStore

        if not config.PARADIGM_DB_PATH.is_file():
            raise SystemExit(f"状态数据库不存在: {config.PARADIGM_DB_PATH}")
        store = ParadigmStore(config.PARADIGM_DB_PATH)
        print(
            json.dumps(
                {
                    "database": str(config.PARADIGM_DB_PATH),
                    "stats": store.stats(),
                    "outbox": store.delivery_queue_snapshot(),
                    "research_campaign": store.campaigns.snapshot(store.campaigns.active().campaign_id) if store.campaigns.active() else None,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    elif args.schedule:
        setup_logging()
        run_scheduler()
    elif args.report:
        setup_logging()
        asyncio.run(regenerate_report())
    elif args.resume_research:
        setup_logging()
        result = asyncio.run(run_pipeline(resume_only=True, expected_campaign_id=args.expected_campaign_id))
        _write_pipeline_result(result)
    elif args.doctor:
        from healthcheck import blocking_checks, print_checks

        checks = print_checks()
        if blocking_checks(checks):
            raise SystemExit(1)
    elif args.smoke_test:
        setup_logging()
        from smokecheck import print_smoke_results, run_smoke_checks, smoke_failed

        results = asyncio.run(
            run_smoke_checks(
                include_llm=not args.smoke_skip_llm,
                include_smtp=not args.smoke_skip_smtp,
                include_tavily=not args.smoke_skip_tavily,
            )
        )
        print_smoke_results(results)
        if smoke_failed(results):
            raise SystemExit(1)
    elif args.notify_failure:
        from notifications.email_notifier import send_failure_email

        asyncio.run(send_failure_email())
    else:
        setup_logging()
        result = asyncio.run(run_pipeline())
        _write_pipeline_result(result)


if __name__ == "__main__":
    main()
