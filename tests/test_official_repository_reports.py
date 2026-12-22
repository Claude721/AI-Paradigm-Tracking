"""Replay the launch page → verified repo → PDF → report-index contract offline."""

import asyncio
import copy
import io
import json
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

import config
from paradigms.analyzer import ParadigmAnalyzer
from paradigms.discovery import ParadigmDiscovery, _bind_repository_report_releases, _merge_origins
from paradigms.models import EvidenceType, primary_material_url
from runtime_clock import research_window
from sources.arxiv_document_source import ArxivDocumentClient
from sources.official_repository_release_source import (
    OfficialRepositoryReleaseSource, repository_report_documents,
)
from sources.priority_research_source import PriorityResearchPageSource
from tests.test_paradigm_pipeline import rubric_answers
from tests.test_research_focus import focus_process
from tests.test_v0_delivery import origin


CLOCK = datetime(2026, 10, 8, tzinfo=timezone.utc)
INDEX = "https://www.minimax.io/blog"
LAUNCH = INDEX + "/frontier-system"
REPO = "https://github.com/MiniMax-AI/Frontier-System"
REPORT = REPO + "/blob/main/docs/Technical_Report.pdf"
DOWNLOAD = "https://raw.githubusercontent.com/MiniMax-AI/Frontier-System/main/docs/Technical_Report.pdf"
ARXIV = "https://arxiv.org/abs/2610.01000"
README = """## Frontier System

[Technical Report](docs/Technical_Report.pdf)

Our mixture-of-experts architecture combines lookahead cache scheduling
with distributed reinforcement learning. This is a model announcement.
"""
REPOSITORY = {"name": "Frontier-System", "full_name": "MiniMax-AI/Frontier-System",
              "html_url": REPO, "default_branch": "main", "created_at": "2026-10-04T08:00:00Z",
              "pushed_at": "2026-10-05T08:00:00Z", "homepage": "", "stargazers_count": 1200}


def pdf_fixture():
    writer = PdfWriter()
    page = writer.add_blank_page(600, 800)
    name = NameObject
    page[name("/Resources")] = DictionaryObject({name("/Font"): DictionaryObject({
        name("/F1"): DictionaryObject({name("/Type"): name("/Font"), name("/Subtype"): name("/Type1"),
                                       name("/BaseFont"): name("/Helvetica")})})})
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 30 760 Td (Scheduling mechanism and expert distillation.) Tj ET")
    page[name("/Contents")] = writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


class OfficialRepositoryReportTests(unittest.IsolatedAsyncioTestCase):
    def test_malformed_readme_authorities_cannot_drop_valid_sibling_papers(self):
        from sources.official_repository_release_source import _linked_primary_material
        paper = "https://arxiv.org/abs/2601.12345"
        for bad in ("https://host.invalid）说明：", "https://[invalid", "https://doi.org:bad/example",
                    "https://user@doi.org/example"):
            text = f"[Paper]({bad})\n[Full paper]({paper})"
            self.assertEqual(_linked_primary_material("unknown", text, bad), paper)
            self.assertEqual(_linked_primary_material("unknown", f"[Paper]({bad})", bad), "")

    async def repository(self, readme=README, *, requests=None):
        def handle(request):
            if requests is not None:
                requests.append(str(request.url))
            if request.url.path.endswith("/repos"):
                return httpx.Response(200, json=[REPOSITORY])
            if str(request.url) == ARXIV:
                return httpx.Response(200, text='<meta name="citation_date" content="2026-10-04"> Original paper.')
            self.assertTrue(request.url.path.endswith("/readme"), request.url)
            return httpx.Response(200, text=readme)
        source = OfficialRepositoryReleaseSource(organizations=[{"login": "MiniMax-AI", "owner": "minimax"}],
                                                 reference_time=CLOCK)
        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        with (patch.object(config, "GITHUB_TOKEN", "offline-fixture"),
              patch("sources.official_repository_release_source.httpx.AsyncClient", return_value=client)):
            evidence = await source.safe_fetch()
        return evidence, source.coverage()

    async def announcement(self, *, launch_link=REPO, title="Introducing MiniMax Frontier System",
                           cue="Read our technical report: "):
        def handle(request):
            if str(request.url) == INDEX:
                return httpx.Response(200, text=f'<main><a href="{LAUNCH}">{title}</a></main>')
            self.assertEqual(str(request.url), LAUNCH)
            return httpx.Response(200, text=(
                f'<meta property="article:published_time" content="2026-10-06">'
                f'<main><article><h1>{title}</h1><p>'
                'Our newest model combines fast rollout with a new attention architecture. '
                'This official launch describes the architecture and performance of the system. '
                f'{cue}<a href="{launch_link}">{launch_link}</a>.'
                '</p></article></main>'))
        source = PriorityResearchPageSource(pages=[INDEX], lookback_days=7,
            client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
        records = await source.fetch()
        self.assertEqual(len(records), 1, source.coverage())
        return records[0]

    async def test_launch_chains_to_bounded_pdf_before_formal_mechanism_index(self):
        with research_window(CLOCK):
            announcement = await self.announcement(launch_link=DOWNLOAD, cue="Today we publish our technical report: ")
            records, coverage = await self.repository()
        support, report = records
        self.assertEqual(coverage["official_report_links"][0]["status"], "linked_not_read")
        self.assertNotIn("document_excerpt", report.raw)
        self.assertFalse(report.published_at)  # Repo age is not the report date.
        audit, = _bind_repository_report_releases([announcement, report])
        self.assertEqual(audit["status"], "dated_release_bound")
        self.assertEqual(report.raw["source_published_at"], "2026-10-06")
        self.assertEqual(primary_material_url(report), REPORT)
        self.assertEqual(report.raw["origin_kind"], "technical_report")
        self.assertEqual(support.evidence_type, EvidenceType.IMPLEMENTATION)

        # Preview-only rejection must not bypass the normal focus rules or
        # suppress this exact, popular, publisher-owned document.
        process = focus_process()
        process.analyzer.prefetch_origin_eligibility = AsyncMock(side_effect=lambda items: {
            item.fingerprint: ("screen_out", "简介不足") for item in items})
        stats = {}
        with research_window(CLOCK), patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", True):
            selected = await process._select_origin_scope([report, origin()], time.monotonic()+10, stats,
                                                          supporting=[support])
        self.assertEqual([item.url for item in selected], [REPORT])
        self.assertEqual(stats["formal_report_selection"][0]["preview_decision"], "screen_out")
        self.assertEqual(stats["origin_qualification_exclusions"][0]["url"], origin().url)
        self.assertEqual(stats["origin_scope_qualification"]["screened_out"], 1)
        self.assertEqual(stats["origin_scope_qualification"]["report_preview_screen_out_retained"], 1)

        def handle(req):
            self.assertEqual(str(req.url), DOWNLOAD)
            self.assertNotIn("authorization", req.headers)
            return httpx.Response(200, content=pdf_fixture())
        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        with patch("sources.arxiv_document_source.httpx.AsyncClient", return_value=client):
            await ArxivDocumentClient().hydrate(report)
        self.assertIn("expert distillation", report.raw["document_excerpt"])
        self.assertEqual(report.raw["document_source_url"], REPORT)
        def response(payload):
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])
        seeds = [
            {"canonical_name": name, "route_family": "Efficient frontier systems", "thesis": thesis,
             "problem_shift": problem, "mechanism": mechanism, "keywords": name.split(),
             "innovation_types": ["architecture"], "source_evidence": [source]}
            for name, thesis, problem, mechanism, source in (
                ("Speculative Cache Scheduling", "prediction can overlap transfer", "memory bandwidth",
                 "predict upcoming requests to prefetch", "Scheduling mechanism"),
                ("Parallel Expert Distillation", "keep training specialists parallel", "domain feedback interference",
                 "use expert outputs to score student choices", "expert distillation"),
            )
        ]
        verdict = response({"assessment": {
            "innovation_types": ["architecture"], "rubric_answers": rubric_answers(["architecture"]),
        }})
        calls = AsyncMock(side_effect=[response({"mechanisms": seeds}), verdict, verdict])
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=calls)))
        values = await ParadigmAnalyzer(client=client, model="offline-fixture").run([report])
        self.assertEqual(calls.await_count, 3)
        self.assertEqual({value.canonical_name for value in values}, {item["canonical_name"] for item in seeds})

    async def test_missing_challenge_or_malformed_pdf_is_not_a_technical_rejection(self):
        for status, body in ((404, b""), (200, b"<html>Sign in</html>"), (200, b"%PDF-1.7\ninvalid")):
            with self.subTest(status=status, body=body):
                records, _ = await self.repository()
                report = records[-1]
                client = httpx.AsyncClient(transport=httpx.MockTransport(
                    lambda _: httpx.Response(status, content=body, headers={"content-type": "application/pdf"})))
                with patch("sources.arxiv_document_source.httpx.AsyncClient", return_value=client):
                    await ArxivDocumentClient().hydrate(report)
                analyzer = ParadigmAnalyzer()
                with patch.object(analyzer, "_get_client", side_effect=AssertionError("model called before PDF")):
                    result, = await analyzer.extract(report)
                self.assertFalse(result.is_candidate)
                self.assertIn("取证待办", result.rejection_reason)
                self.assertNotIn("document_excerpt", report.raw)

    async def test_title_collision_does_not_replace_report_and_missing_chain_has_receipt(self):
        records, _ = await self.repository()
        report = records[-1]
        peer = origin()
        peer.title = report.title = "Frontier System Technical Report"
        self.assertEqual(len(_merge_origins(copy.deepcopy([peer, report]))), 2)
        with research_window(CLOCK):
            wrong_owner = await self.announcement(launch_link="https://github.com/Another/Frontier-System")
            wrong_title = await self.announcement(title="Introducing our unrelated release")
            correct = await self.announcement()
        self.assertEqual(wrong_owner.raw["linked_report_repositories"], [])
        self.assertEqual(_bind_repository_report_releases([wrong_title, report])[0]["status"],
                         "document_release_not_bound")
        self.assertFalse(report.published_at)
        self.assertEqual(_bind_repository_report_releases([correct])[0]["status"], "document_link_missing")

    async def test_discovery_follows_announcement_into_an_older_registered_repository(self):
        requested = []
        older = {**REPOSITORY, "created_at": "2025-01-01T00:00:00Z"}

        def handle(request):
            requested.append(request.url.path)
            if request.url.path.endswith("/repos"):
                return httpx.Response(200, json=[])
            if request.url.path.casefold() == "/repos/minimax-ai/frontier-system":
                return httpx.Response(200, json=older)
            self.assertTrue(request.url.path.endswith("/readme"), request.url)
            return httpx.Response(200, text=README)

        with research_window(CLOCK):
            announcement = await self.announcement()
            discovery = ParadigmDiscovery()
            discovery.priority_pages.safe_fetch = AsyncMock(return_value=[announcement])
            discovery.official_repositories.organizations = [{"login": "MiniMax-AI", "owner": "minimax"}]
            # The regular listing and the isolated supplement use separate clients.
            client_type = httpx.AsyncClient
            with (patch.object(config, "GITHUB_TOKEN", "offline-fixture"),
                  patch("sources.official_repository_release_source.httpx.AsyncClient",
                        side_effect=lambda **kwargs: client_type(transport=httpx.MockTransport(handle), **kwargs))):
                batch = await discovery.run(source_names={"priority-research-page", "official-repository-release"})
        report = next(item for item in batch.origins if item.url == REPORT)
        self.assertEqual(report.raw["date_basis"], "report_date_unknown")
        self.assertEqual(report.published_at, "")
        self.assertEqual(batch.coverage["official_report_announcements"][0]["status"], "document_release_not_bound")
        self.assertEqual(batch.coverage["official_repositories"]["official_report_repository_lookups"],
                         {"minimax-ai/frontier-system": "repository_resolved"})
        self.assertEqual(requested.count("/repos/minimax-ai/frontier-system"), 1)
        self.assertFalse(batch.supporting)  # Old repository totals are not fresh report attention.

    async def test_external_paper_still_verified_if_repo_pdf_is_unavailable(self):
        requested = []
        records, coverage = await self.repository(README + f"\n[Paper]({ARXIV})", requests=requested)
        targets = {item.url: item for item in records if item.evidence_type != EvidenceType.IMPLEMENTATION}
        self.assertEqual(set(targets), {ARXIV, REPORT})
        self.assertIn(ARXIV, requested)
        self.assertEqual(targets[ARXIV].evidence_type, EvidenceType.PRIMARY_PAPER)
        self.assertEqual(coverage["linked_primary_origins"], 1)
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(404)))
        with patch("sources.arxiv_document_source.httpx.AsyncClient", return_value=client):
            await ArxivDocumentClient().hydrate(targets[REPORT])
        result, = await ParadigmAnalyzer().extract(targets[REPORT])
        self.assertIn("取证待办", result.rejection_reason)
        self.assertNotIn("required_report_document", targets[ARXIV].raw)

    async def test_news_reference_cannot_pin_pdf_date_or_replace_existing_date(self):
        with research_window(CLOCK):
            (_, report), _ = await self.repository()
            for link, cue in (
                (REPO, "Today we publish our technical report: "),
                (REPORT, "See our earlier technical report: "),
                (REPORT, "We published our technical report: "),
                (REPORT.replace("/main/", "/release2/"), "Today we publish our technical report: "),
            ):
                with self.subTest(link=link, cue=cue):
                    announcement = await self.announcement(launch_link=link,
                        cue=cue, title="Introducing MiniMax Frontier System 2")
                    audit, = _bind_repository_report_releases([announcement, report])
                    self.assertEqual(audit["status"], "document_release_not_bound")
                    self.assertEqual(report.published_at, "")
            report.published_at = "2025-01-01T00:00:00+00:00"
            announcement = await self.announcement(launch_link=REPORT, cue="Today we publish our technical report: ")
            audit, = _bind_repository_report_releases([announcement, report])
            self.assertEqual(audit["status"], "existing_document_date_retained")
            self.assertTrue(report.published_at.startswith("2025-01-01"))

    async def test_regular_github_scan_does_not_wait_for_slow_website(self):
        website_entered, release_website, repo_started = (asyncio.Event() for _ in range(3))
        discovery = ParadigmDiscovery()
        async def fetch(source):
            if source is discovery.priority_pages:
                website_entered.set()
                await release_website.wait()
            if source is discovery.official_repositories:
                repo_started.set()
            return [], {"source": source.source_name, "status": "completed", "results": 0}
        discovery._bounded_fetch = fetch
        job = asyncio.create_task(discovery.run(source_names={"priority-research-page", "official-repository-release"}))
        try:
            await asyncio.wait_for(website_entered.wait(), 2)
            await asyncio.wait_for(repo_started.wait(), 2)
        finally:
            release_website.set()
            await job

    async def test_report_supplement_exception_cannot_drop_normal_discovery(self):
        with research_window(CLOCK):
            announcement = await self.announcement()
            records, _ = await self.repository(README + f"\n[Paper]({ARXIV})")
            discovery = ParadigmDiscovery()
            discovery.priority_pages.safe_fetch = AsyncMock(return_value=[announcement])
            discovery.official_repositories.safe_fetch = AsyncMock(return_value=records)
            discovery.official_repositories.resolve_announced_reports = AsyncMock(side_effect=TimeoutError())
            batch = await discovery.run(source_names={"priority-research-page", "official-repository-release"})
        self.assertTrue({ARXIV, REPORT, LAUNCH} <= {item.url for item in batch.origins})
        self.assertEqual(batch.coverage["official_repositories"]["official_report_repository_lookups"],
                         {"minimax-ai/frontier-system": "TimeoutError"})

    async def test_retained_report_does_not_count_as_qualification_exclusion(self):
        (_, report), _ = await self.repository()
        process = focus_process()
        process.analyzer.prefetch_origin_eligibility = AsyncMock(return_value={
            report.fingerprint: ("screen_out", "简介不足")})
        stats = {}
        with research_window(CLOCK), patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", True), patch(
                "paradigms.research_focus.select", new=AsyncMock(return_value=[report])):
            selected = await process._select_origin_scope([report], time.monotonic()+10, stats)
        self.assertEqual(len(selected), 1)
        self.assertEqual(stats["origin_scope_qualification"]["screened_out"], 0)
        self.assertEqual(stats["origin_scope_qualification"]["report_preview_screen_out_retained"], 1)

    def test_relative_blob_and_raw_forms_share_one_report_but_references_do_not(self):
        links = (
            "[Technical Report](./docs/Technical_Report.pdf)\n"
            f"[Technical Report]({REPORT})\n[Technical Report]({DOWNLOAD})\n"
            f"[Technical Report]({REPORT.replace('MiniMax-AI/Frontier-System', 'minimax-ai/frontier-system')})\n"
            "[Technical Report](../outside/other.pdf)\n"
            "[Technical Report](docs/%2e%2e/other.pdf)\n"
            "[Technical Report](https://github.com/MiniMax-AI/Other/blob/main/doc.pdf)\n"
            "[Technical Report](https://github.com/MiniMax-AI/Frontier-System/blob/main/doc.pdf?token=abc)\n"
            "[Related paper](docs/appendix.pdf)"
        )
        documents = repository_report_documents("MiniMax-AI", REPOSITORY, links)
        self.assertEqual([row["url"] for row in documents], [REPORT])
