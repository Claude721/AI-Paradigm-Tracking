"""Synthetic source contracts. No live pages, historical labels, models or mail."""
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from database.origin_state import source_signature
from paradigms.analyzer import ParadigmAnalyzer
from paradigms.authorship import candidate_authorship
from paradigms.discovery import _raw_to_origin
from paradigms.models import EvidenceType, TechnicalEvidence, scrub_ephemeral_evidence
from paradigms.paper_author_gate import PaperAuthorGate, PDF_TEAM, presentation_proof
from paradigms.propagation import certify_diffusion, verified_diffusion
from paradigms.research_focus import assess, benefit_receipt, eligibility_excerpt, probe, trial_lead
from paradigms.work_identity import article_binding, declared, release_links
from runtime_clock import research_window
from sources.hf_papers_source import HuggingFacePapersSource
from sources.official_repository_release_source import OfficialRepositoryReleaseSource, _linked_primary_material
from sources.paper_byline_source import HF_PROJECT, TeamByline, locations, pdf_bindings, project_bindings
from sources.publication_dates import arxiv_citation
from sources.secondary_page_source import SecondaryPageReader
from sources.social_web_search_source import _parse_results
from tests.test_agenda_replay import NOW
from tests.test_byline_recovery import FRONT, PAGE, paper
from tests.test_official_repository_reports import CLOCK, REPOSITORY


def essay():
    return TechnicalEvidence(source="lesswrong", evidence_type=EvidenceType.CONCEPT_ESSAY,
        title="Vector Pools: Memory compression", url="https://www.lesswrong.com/posts/example/vector-pools",
        authors=["Anne Smith"], raw={"author_roles": {"Anne Smith": "Author"}},
        summary="We propose Vector Pools for recurrent memory. " + "Training details. " * 220 +
                "Table 3: Vector Pools outperforms other pooling methods in retrieval accuracy.")


def blog():
    return TechnicalEvidence(source="priority-research-page", evidence_type=EvidenceType.TECHNICAL_BLOG,
        title="Small Vision Encoder, aka ViewNet", url="https://www.minimax.io/blog/viewnet",
        raw={"source_owner_id": "minimax"},
        summary="We release Small Vision Encoder, aka ViewNet, with pretrained weights. " +
                "Device settings. " * 200 + "On the retrieval test set, ViewNet reaches 72.2% recall, "
                "ahead of all baseline models.")


TEAM = """Quartz TECHNICAL REPORT · October 2, 2026
Block gated stream processing
Alice Chen Bob Lee
Quartz Group · Example Institute
Abstract
arXiv:2610.00001v2"""


class PublicSources(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(research_window(NOW, lookback_days=7))

    def test_numbered_columns_keep_each_person_separate(self):
        text = FRONT.replace("2026-10-01", "RESEARCH ARTICLE").replace("NVIDIA 2", "NVIDIA|2")
        self.assertEqual(pdf_bindings(paper(), text, "2610.00001"), pdf_bindings(paper(), FRONT, "2610.00001"))
        for wrong in (text.replace("NVIDIA|2", "NVIDIA|Another Institute 2"),
                      text.replace("Block gated", "Other"), text.replace("v2", "v1")):
            self.assertFalse(pdf_bindings(paper(), wrong, "2610.00001"))

    async def test_collective_is_not_an_individual_affiliation_or_a_report_pass(self):
        item = paper()
        def reply(req):
            return httpx.Response(200, content=b"%PDF-dummy" if "/pdf/" in req.url.path else
                                  b"<title>Missing</title><div class='ltx_abstract'>Abstract</div>")
        gate = PaperAuthorGate(transport=httpx.MockTransport(reply))
        with patch("sources.paper_byline_source._first_page", new=AsyncMock(return_value=TEAM)):
            await gate.check([item], time.monotonic()+10, supplement_plan=list)
        receipt = gate.result(item)
        self.assertEqual(receipt.get("provider"), PDF_TEAM, receipt)
        self.assertNotIn("author", receipt)
        self.assertNotIn("report_title_page", receipt)
        route = probe(item)
        gate.project(route)
        self.assertFalse(presentation_proof(route.evidence[0]))
        self.assertTrue(all(not fact.affiliations for fact in candidate_authorship(route)))
        item.raw["arxiv_id"] = "2610.00001v3"
        self.assertFalse(gate.admits(item))

    def test_imprint_needs_full_same_edition_byline_and_distinct_team(self):
        def parse(text):
            return pdf_bindings(paper(), text, "2610.00001", include_team=True)
        self.assertIsInstance(parse(TEAM), TeamByline)
        for bad in (TEAM.replace("Quartz Group", "Quartz"), TEAM.replace("Quartz Group", "Other Team"),
                    TEAM.replace("Alice Chen Bob Lee", "Bob Lee Alice Chen"), TEAM.replace("v2", "v3"),
                    TEAM.split("arXiv")[0], TEAM.replace("Block gated", "Other")):
            self.assertFalse(parse(bad), bad)

    def test_index_project_requires_exact_backlink_and_title(self):
        row = dict(id="2610.00001", title=paper().title, summary=paper().summary,
                   authors=[{"name": n} for n in paper().authors], projectPage="https://joint.github.io/learn/")
        def parse(data):
            project, = HuggingFacePapersSource()._parse([{"paper": data}])
            return _raw_to_origin(project)
        item = parse(row)
        self.assertEqual(locations(item, row["id"])[HF_PROJECT], row["projectPage"])
        self.assertFalse(declared(item)[0])
        self.assertTrue(project_bindings(item, PAGE, row["id"]))
        self.assertFalse(project_bindings(item, PAGE.replace(row["id"], "2610.00002"), row["id"]))
        self.assertFalse(project_bindings(paper(), PAGE.replace(row["id"], row["id"] + "v1"), row["id"]))
        self.assertNotIn(HF_PROJECT, locations(item, "2610.00002"))
        for url in ("https://joint.github.io:8040/a", "https://joint.github.io/learn?key=123", "http://127.0.0.1"):
            self.assertNotIn(HF_PROJECT, locations(parse(dict(row, projectPage=url)), row["id"]))

    async def test_multiline_reference_bibtex_and_standalone_paper(self):
        url = "https://arxiv.org/abs/2610.00400v1"
        text = "We implement our paper\n[Pool\nmemory](" + url + ")\nurl={" + url + "},"
        self.assertEqual(_linked_primary_material("minimax", text, ""), url)
        other = "https://arxiv.org/abs/2610.00009"
        self.assertFalse(_linked_primary_material("minimax", text.replace("our paper", "References")+other, ""))
        self.assertEqual(_linked_primary_material("minimax", text + "\n" + other, ""), url)
        body = ('<meta name="citation_title" content="Pool memory"><meta name="citation_author" content="Lee, Bob">'
                '<meta name="citation_arxiv_id" content="2610.00400"><meta name="citation_abstract" content="Experiments.">'
                '<meta name="citation_date" content="2026-09-10">')
        with self.assertRaises(ValueError):
            arxiv_citation(body, "2610.09999")
        def reply(req):
            if req.url.path.endswith("/repos"):
                return httpx.Response(200, json=[REPOSITORY])
            if req.url.path.endswith("/readme"):
                return httpx.Response(200, text=text)
            self.assertEqual(str(req.url), url)
            return httpx.Response(200, text=body)
        source = OfficialRepositoryReleaseSource(organizations=[{"login": "MiniMax-AI", "owner": "minimax"}],
                                                 reference_time=CLOCK)
        with patch.object(httpx, "AsyncClient", return_value=httpx.AsyncClient(transport=httpx.MockTransport(reply))):
            rows = await source.fetch()
        self.assertEqual([r.evidence_type for r in rows], [EvidenceType.IMPLEMENTATION, EvidenceType.PRIMARY_PAPER])
        result = rows[1]
        self.assertEqual((result.title, result.authors, result.summary), ("Pool memory", ["Bob Lee"], "Experiments."))
        self.assertEqual(result.published_at, "2026-09-10")
        self.assertEqual(result.raw["arxiv_id"], "2610.00400v1")

    def test_control_direction_and_ownership(self):
        item = paper()
        prefix = "We present Quartz for recurrent memory compression. "
        for result in ("Quartz improves test precision by 5 percentage points over a matched baseline.",
                       "The error rate of Quartz was 3 pp lower than the baseline.",
                       "Quartz's latency was lower than Granite's on 6 out of 7 tasks."):
            item.summary = prefix + result
            self.assertEqual(trial_lead(item)["result_quote"], result)
        for result in ("Another improves precision by 5 percentage points over the baseline.",
                       "Quartz improves error rate by 5 percentage points over the baseline.",
                       "Quartz's accuracy was lower than Granite's on 6 of 7 tasks.",
                       "Quartz's latency was lower than Granite's on 8 of 7 tasks.",
                       "The accuracy of Quartz was 0 pp higher than the baseline.",
                       "The accuracy of Quartz was 4 pp higher than the Quartz baseline.",
                       "We expect Quartz improves precision by 5 percentage points over the baseline."):
            item.summary = prefix + result
            self.assertFalse(trial_lead(item), result)

    def test_verbatim_long_article_and_signed_experiment(self):
        for item in (essay(), blog()):
            receipt = trial_lead(item)
            self.assertTrue(receipt, item.title)
            excerpt = eligibility_excerpt(item)
            self.assertLessEqual(len(excerpt), 2400)
            self.assertIn(receipt["result_quote"], ParadigmAnalyzer().eligibility_prompt([item]))
            self.assertIn(receipt["method_quote"], excerpt)
            self.assertNotIn(receipt["result_quote"], item.summary[:2400])
            self.assertEqual([b["kind"] for b in assess(probe(item))["basis"]], ["author_reported_trial_lead"])
            item.url = "https://unverified.example/releases"
            self.assertFalse(trial_lead(item))
        for phrase in ("Table 3: Another Model outperforms", "We expect Vector Pools outperforms",
                       "Table 3: Vector Pools might outperform"):
            item = essay()
            item.summary = item.summary.replace("Table 3: Vector Pools outperforms", phrase)
            self.assertFalse(trial_lead(item))
        item = blog()
        text = eligibility_excerpt(item)
        gap = text.index("[…]")
        fabricated = dict(kind="measured_comparison", baseline_quote=text[gap-15:gap+20],
                          result_quote="ViewNet reaches 72.2% recall, ahead of all baseline models.")
        self.assertFalse(benefit_receipt(fabricated, item))
        item.summary = "Our previous baseline model. " + item.summary.replace(
            "ViewNet reaches", "ViewNet improves recall over other models and reaches")
        different_sections = dict(kind="measured_comparison", baseline_quote="Our previous baseline model",
                                   result_quote="ViewNet improves recall over other models and reaches 72.2% recall")
        self.assertFalse(benefit_receipt(different_sections, item))

    def test_exact_declarations_do_not_create_independent_attention(self):
        item = essay()
        item.title = "Unipool：内存池"
        item.summary = "Github： https://github.com/sample/unipool"
        self.assertEqual(declared(item)[1], "unipool")
        self.assertFalse(assess(probe(item))["basis"])
        item.summary += " Github: https://github.com/other/unipool"
        self.assertFalse(declared(item)[0])
        item = blog()
        url = "https://huggingface.co/example/small-vision-encoder"
        before = source_signature(item)
        item.raw["declared_release_urls"] = list(release_links(item.title, [("model", url)]))
        self.assertNotEqual(source_signature(item), before)
        self.assertEqual(declared(item)[0], (url,))
        self.assertFalse(release_links(item.title, [("model", url + "-unofficial")]))
        self.assertFalse(article_binding(item, "ViewNet", "unrelated release"))
        self.assertEqual(article_binding(item, "Support Small-Vision-Encoder", "(ViewNet)"), "release_names")

    async def test_thread_bound_to_real_resource_never_becomes_technical_uptake(self):
        url = "https://github.com/example/tools/pull/12"
        endpoint = "https://api.github.com/repos/example/tools"
        stamp = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = dict(url=endpoint+"/issues/12", html_url=url, repository_url=endpoint, number=12,
                       user={"type": "User", "login": "someone"}, created_at=stamp,
                       updated_at=stamp, pull_request={"html_url": url}, title="New model",
                       body="Implement Small Vision Encoder (ViewNet) support.")
        for change, expected in (({}, "work_bound_github_pull"), ({"body": "Different model"}, "unrelated_body"),
                ({"number": 13}, "failed_ValueError"), ({"updated_at": "2027-04-01T00:00:00Z"}, "failed_ValueError")):
            item = blog()
            route = probe(item)
            lead, = _parse_results({"results": [{"url": url, "title": payload["body"]}]}, route, item.title)
            route.evidence.append(lead)
            def reply(req):
                self.assertEqual(str(req.url), payload["url"])
                return httpx.Response(200, json={**payload, **change})
            reader = SecondaryPageReader(client_factory=lambda **kw: httpx.AsyncClient(
                transport=httpx.MockTransport(reply), **kw))
            with patch("sources.secondary_page_source._public_host", new=AsyncMock()):
                await reader.read(route)
            self.assertEqual(lead.raw["secondary_read_status"], expected)
            certify_diffusion(route)
            self.assertFalse(verified_diffusion(route, lead))
            self.assertTrue(lead.raw["indexed_discovery_only"])
            scrub_ephemeral_evidence(lead)
            self.assertNotIn("ViewNet", str(lead.to_dict()))

    async def test_public_thread_cooldown_does_not_block_other_hosts(self):
        from sources.secondary_page_source import GitHubRateLimited
        hosts = []
        def reply(req):
            hosts.append(req.url.host)
            return httpx.Response(429 if req.url.host == "api.github.com" else 404)
        reader = SecondaryPageReader(client_factory=lambda **kw: httpx.AsyncClient(
            transport=httpx.MockTransport(reply), **kw))
        with patch("sources.secondary_page_source._public_host", new=AsyncMock()):
            for n in (8, 9):
                with self.assertRaises(GitHubRateLimited):
                    await reader._page(f"https://github.com/example/tools/issues/{n}")
            with self.assertRaises(httpx.HTTPStatusError):
                await reader._page("https://news.example/articles/one")
        self.assertEqual(hosts, ["api.github.com", "news.example"])
