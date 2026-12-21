"""Offline counterexamples for the identity → opportunity → SUB boundary."""
import tempfile
import copy
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import config
from database.paradigm_store import ParadigmStore
from paradigms.authorship import candidate_authorship
from paradigms.paper_author_gate import PaperAuthorGate, KNOWN_TEAM_MEMBER
from paradigms.research_agenda import Agenda
from paradigms.research_focus import probe
from reports.paradigm_generator import _ungrounded_url_violations
from runtime_clock import research_window
from scripts.replay_agenda import review_funnel
from sources.paper_byline_source import (locations, pdf_bindings, project_bindings, _first_page,
                                         PROJECT, PDF)
from tests.test_agenda_replay import NOW
from tests.test_official_repository_reports import pdf_fixture
from tests.test_paper_author_gate import graph_peer
from tests.test_research_focus import focus_process
from tests.test_v0_delivery import origin


def paper(n=1):
    item = origin(n)
    item.authors = ["Alice Chen", "Bob Lee"]
    item.title = "Block gated stream processing"
    item.identifiers["arxiv"] = item.url.rsplit("/", 1)[-1]
    item.raw.update(arxiv_id=item.identifiers["arxiv"] + "v2", frontier_domains=["core_models"])
    item.summary = ("We introduce a new stream gating rule for decoding. Across benchmarks, "
                    "our model achieves lower latency than autoregressive models.")
    return item


PAGE = """<h1>Block gated stream processing</h1>
<span class="author-block"><a>Bob Lee</a><sup>2</sup>,</span>
<span class="author-block"><sup>2</sup>NVIDIA</span>
<a href="https://arxiv.org/abs/2610.00001">Paper</a>"""

FRONT = """2026-10-01
Block gated stream processing
Alice Chen*,†,1,2 Bob Lee⋆,1
1NVIDIA 2Cornell University †Work done during internship at NVIDIA.
*Equal contribution.
This is the start of the paper, not part of the authorship block.
arXiv:2610.00001v2"""


class BylineRecovery(unittest.IsolatedAsyncioTestCase):
    async def test_sealed_graph_reused_before_network_only_for_same_first_edition(self):
        import json
        from datetime import timedelta
        from paradigms.discovery import _merge_origins
        from paradigms.paper_author_gate import OPENALEX_AUTHORSHIP, graph_observations
        source = paper()
        source.raw["arxiv_id"] = source.identifiers["arxiv"] + "v1"
        graph = graph_peer(source)
        graph.identifiers["doi"] = "10.48550/arxiv." + source.identifiers["arxiv"]
        def seal(name, item, stamp):
            with self.store._connect() as db:
                db.execute("""INSERT INTO research_campaigns
                    (campaign_id,reference_time,ordinary_days,high_signal_days,bootstrap,seeds_json,status,
                     discovery_json,created_at,updated_at) VALUES (?,?,7,30,0,'[]','delivered',?,?,?)""",
                    (name, stamp, json.dumps({"origins":[item.to_dict()]}), stamp, stamp))
        seal("old", graph, (NOW-timedelta(days=1)).isoformat())
        current, = _merge_origins([source])
        self.assertIsNone(current.raw[OPENALEX_AUTHORSHIP])
        self.store.observe_origins([current])
        cache = self.store.campaigns
        self.assertEqual(cache.paper_work_links(NOW-timedelta(days=1)), {})
        gate = PaperAuthorGate(cache, request_limit=0)
        await gate.check([current], time.monotonic()+10)
        self.assertEqual(gate.result(current)["binding"], "same_work_graph")
        self.assertEqual(gate.requests, 0)
        from scripts.replay_agenda import graph_handoff
        self.assertTrue(graph_handoff(current, gate))
        self.assertNotIn("document_source_url", current.raw)
        # Production hydrates selected work between eligibility and extraction.
        # A document without machine-readable affiliations is not a revocation.
        from sources.arxiv_document_source import ArxivDocumentClient
        hydrated = probe(current).evidence[0]
        url = "https://arxiv.org/html/" + current.raw["arxiv_id"]
        response = httpx.Response(200, request=httpx.Request("GET", url),
            text=f"<html><head><title>{current.title}</title></head>"
                 f"<body><article><h1>{current.title}</h1><p>{current.summary}</p></article></body></html>")
        with patch.object(httpx.AsyncClient, "get", AsyncMock(return_value=response)):
            await ArxivDocumentClient().hydrate(hydrated)
        self.assertEqual(hydrated.raw["document_source_url"], url)
        self.assertTrue(gate.admits(hydrated))
        hydrated.raw["document_source_url"] = url.replace("/html/", "/pdf/")
        self.assertTrue(gate.admits(hydrated))
        hydrated.raw["document_source_url"] = url.replace("v1", "v2")
        self.assertFalse(gate.admits(hydrated))
        hydrated.raw["document_source_url"] = url
        hydrated.raw["author_affiliations"] = {"Alice Chen": ["Other University"]}
        self.assertFalse(gate.admits(hydrated))
        candidate = probe(current)
        gate.project(candidate)
        self.assertTrue(gate.route_ready(candidate))
        self.assertIn("Example Institute", candidate_authorship(candidate)[0].affiliations)
        from paradigms.paper_author_gate import presentation_proof
        stale = copy.deepcopy(candidate.evidence[0])
        stale.raw["arxiv_id"] = stale.identifiers["arxiv"] + "v2"
        self.assertIsNone(presentation_proof(stale))
        self.assertFalse(gate.admits(stale))
        self.assertIsNone(current.raw[OPENALEX_AUTHORSHIP])
        for edit in ("title", "authors", "version", "doi", "graph", "institution", "duplicate"):
            changed = copy.deepcopy(current)
            if edit == "title": changed.title += " revised"
            if edit == "authors": changed.authors.reverse()
            if edit == "version": changed.raw["arxiv_id"] = changed.identifiers["arxiv"] + "v2"
            if edit == "doi": changed.identifiers["doi"] = "10.1234/unrelated"
            if edit == "graph": changed.raw["also_seen_on"] = ["openalex"]
            if edit == "institution": changed.raw["author_affiliations"] = {"Alice Chen":["Other University"]}
            if edit == "duplicate": changed.authors.append(changed.authors[0])
            await gate.check([changed], time.monotonic()+10)
            self.assertFalse(gate.admits(changed), edit)
        graph.raw["author_affiliations"].clear()
        seal("withdrawn", graph, NOW.isoformat())
        self.assertTrue(cache.paper_work_links(NOW)[current.identifiers["arxiv"]])
        self.assertEqual(cache.paper_work_links(NOW+timedelta(days=1)), graph_observations([graph]))
        with research_window(NOW+timedelta(days=1)):
            gate.reset()
            await gate.check([current], time.monotonic()+10)
            self.assertFalse(gate.admits(current))

    async def test_new_work_by_recurring_team_only_gets_an_investigation_lead(self):
        from datetime import timedelta
        old = graph_peer(paper())
        old.authors.append("Third Person")
        new = paper(2)
        new.authors = ["Third Person", "Different Person", "Alice Chen"]
        for item in (old, new):
            item.raw.pop("frontier_domains")
            item.summary = "Background. " * 65 + "We study diffusion language models."
        gate = PaperAuthorGate(request_limit=0)
        await gate.check([old, new], time.monotonic()+10)
        first = Agenda([old], options=self.options)
        first.record_identities(gate)
        self.store.checkpoint_work_reviews("old", NOW-timedelta(days=7), first.rows)
        later = Agenda([new], options=self.options, store=self.store)
        later.record_identities(gate)
        row = later.rows[new.fingerprint]
        self.assertIn("prior_roster_lead", row["reasons"])
        self.assertNotIn("team_continuity", row["reasons"])
        self.assertFalse(gate.admits(new))
        verified = graph_peer(new)
        verified.raw["author_openalex_map"] = {"Alice Chen": "https://openalex.org/A10"}
        verified.raw["author_affiliations"] = {"Alice Chen": ["NVIDIA"]}
        verified.identifiers["openalex"] = "https://openalex.org/W33"
        await gate.check([verified], time.monotonic()+10)
        later = Agenda([verified], options=self.options, store=self.store)
        later.record_identities(gate)
        self.assertEqual(later.rows[verified.fingerprint]["prior_direction_counts"], {"direction:diffusion_language":1})

    def setUp(self):
        self.enterContext(research_window(NOW, lookback_days=7))
        self.enterContext(patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", True))
        self.enterContext(patch.object(config, "PARADIGM_DIRECTION_SIGNALS_ENABLED", False))
        self.options = dict(reference_time=NOW, days=30, ordinary_days=7, include_recent_arxiv_revisions=True)
        self.store = ParadigmStore(Path(self.enterContext(tempfile.TemporaryDirectory())) / "state.db")

    async def test_secondary_member_retained_without_overwriting_the_first_author(self):
        from datetime import timedelta
        from paradigms.discovery import _merge_origins
        value = graph_peer(paper())
        value.raw["author_affiliations"]["Bob Lee"] = ["NVIDIA"]
        value.raw["author_openalex_map"]["Bob Lee"] = "https://openalex.org/A29"
        merged, = _merge_origins([paper(), value])
        gate = PaperAuthorGate(request_limit=0)
        await gate.check([merged], time.monotonic()+5)
        receipt = gate.result(merged)
        self.assertEqual(receipt["author"], "Alice Chen")
        self.assertEqual(receipt["institutions"], ["Example Institute"])
        self.assertEqual(receipt["team_members"][0]["author"], "Bob Lee")
        old = Agenda([merged], options=self.options)
        old.record_identities(gate)
        row = old.rows[merged.fingerprint]
        self.assertEqual(row["team_basis"], "registered_institution_on_work")
        self.assertEqual(row["bound_author_count"], 2)
        self.store.checkpoint_work_reviews("old", NOW-timedelta(days=1), old.rows)
        peer = paper(2)
        peer.authors = ["Bob Lee", "Other Person"]
        peer = graph_peer(peer)
        peer.identifiers["openalex"] = "https://openalex.org/W29"
        peer.raw["author_openalex_map"]["Bob Lee"] = "https://openalex.org/A29"
        await gate.check([peer], time.monotonic()+5)
        agenda = Agenda([peer], options=self.options, store=self.store)
        agenda.record_identities(gate)
        self.assertEqual(agenda.rows[peer.fingerprint]["prior_work_count"], 1)
        self.assertNotIn("known_institution", agenda.rows[peer.fingerprint]["reasons"])

    async def test_graph_only_work_survives_roundtrip_and_rejects_reassigned_or_withdrawn_binding(self):
        from paradigms.discovery import _merge_origins
        from paradigms.paper_author_gate import openalex_authorship, OPENALEX_AUTHORSHIP
        item = graph_peer(paper())
        item.url = "https://example.org/paper"
        item.identifiers = {"openalex": "https://openalex.org/W10"}
        item.raw.pop("arxiv_id")
        item, = _merge_origins([item])
        self.assertEqual(openalex_authorship(item)["work"], item.identifiers)
        repeated, = _merge_origins(copy.deepcopy([item, item]))
        self.assertEqual(openalex_authorship(repeated)["work"], item.identifiers)
        item.raw[OPENALEX_AUTHORSHIP]["work"] = {}  # old native receipt
        self.assertEqual(openalex_authorship(item)["work"], item.identifiers)
        for edit in ("different", "withdrawn", "duplicate", "generic"):
            changed = copy.deepcopy(item)
            if edit == "different":
                changed.identifiers["openalex"] = "https://openalex.org/W29"
            elif edit == "withdrawn":
                changed.raw["author_affiliations"].clear()
            elif edit == "duplicate":
                changed.authors.append("Alice Chen")
            else:
                changed.raw["also_seen_on"] = ["other"]
            self.assertIsNone(openalex_authorship(changed))

    async def test_prefolded_graph_keeps_only_members_present_on_primary_byline(self):
        from paradigms.discovery import _merge_origins
        original = paper()
        graph = graph_peer(original)
        graph.authors[0] = "Other Author"
        graph.raw.update(author_openalex_map={"Other Author": "https://openalex.org/A12",
                                             "Bob Lee": "https://openalex.org/A34"},
                         author_affiliations={"Other Author": ["Other University"], "Bob Lee": ["NVIDIA"]})
        archived, = _merge_origins([graph])
        merged, = _merge_origins([original, archived])
        gate = PaperAuthorGate(request_limit=0)
        await gate.check([merged], time.monotonic()+5)
        self.assertEqual(gate.result(merged)["author"], "Bob Lee")
        self.assertNotIn("team_members", gate.result(merged))

    async def test_atom_uses_only_exact_version_and_author_node(self):
        from sources.arxiv_source import ArxivSource
        from paradigms.discovery import _raw_to_origin
        feed = """<feed xmlns="http://www.w3.org/2005/Atom" xmlns:a="http://arxiv.org/schemas/atom">
            <entry><id>https://arxiv.org/abs/2610.00001v2</id><title>Block gated stream processing</title>
            <author><name>Alice Chen</name></author><author><name>Bob Lee</name>
            <a:affiliation>NVIDIA</a:affiliation></author><a:affiliation>Example Institute</a:affiliation>
            </entry></feed>"""
        source = ArxivSource(reference_time=NOW)
        for change in ("ok", "version", "name", "duplicate", "domain", "title"):
            item = _raw_to_origin(source._parse_atom_feed(feed, ignore_lookback=True)[0])
            if change == "version":
                item.raw["arxiv_id"] = "2610.00001v3"
            elif change == "name":
                item.authors.reverse()
            elif change == "duplicate":
                item.authors.append("Bob Lee")
            elif change == "domain":
                item.raw["atom_byline"]["bindings"][0][2] = ["nvidia.com"]
            elif change == "title":
                item.title += " different"
            gate = PaperAuthorGate(request_limit=0)
            await gate.check([item], time.monotonic()+3)
            self.assertEqual(gate.admits(item), change == "ok")
            if change == "ok":
                self.assertEqual(gate.result(item)["author"], "Bob Lee")
                self.assertEqual(gate.result(item)["provider"], "arxiv_atom")
                self.assertEqual(gate.requests, 0)

    async def test_corresponding_author_requires_an_unambiguous_source_row(self):
        from sources.openalex_source import OpenAlexSource
        work = {"id": "https://openalex.org/W123", "display_name": "World Model for Agent Planning",
                "doi": "https://doi.org/10.1234/test", "authorships": [
                    {"author": {"display_name": "Alice Chen", "id": "https://openalex.org/A1"}},
                    {"author": {"display_name": "Bob Lee", "id": "https://openalex.org/A2"},
                     "is_corresponding": True, "institutions": [{"display_name": "Example Institute"}]}]}
        source = OpenAlexSource(searches=["world model"])
        gate = PaperAuthorGate(request_limit=0)
        item, = source._parse([work])
        await gate.check([item], time.monotonic()+4)
        self.assertEqual(gate.result(item)["author"], "Bob Lee")
        self.assertEqual(gate.result(item)["role"], "通讯作者")
        item.raw["author_affiliations"].clear()
        self.assertFalse(gate.admits(item))
        work["authorships"].append({"author": {"display_name": "Bob Lee", "id": "https://openalex.org/A3"}})
        duplicate, = source._parse([work])
        await gate.check([duplicate], time.monotonic()+4)
        self.assertFalse(gate.admits(duplicate))
        self.assertNotIn("Bob Lee", duplicate.raw["author_openalex_map"])

    async def test_nested_navigation_and_inline_author_numbers(self):
        page = ('<title>Block gated stream processing</title><nav class="ltx_page_navbar">'
                '<nav class="ltx_TOC"><span class="ltx_ref_title">Abstract</span></nav>'
                '<span class="ltx_text">Abstract</span>' + ' ' * 8500 +
                '</nav><article class="ltx_document"><div class="ltx_creator">'
                '<span class="ltx_personname">Alice Chen<sup>1</sup>, Bob Lee<sup>2</sup></span>'
                '<span class="ltx_role_affiliation"><sup>1</sup>Brown University '
                '<sup>2</sup>NVIDIA</span></div><div class="ltx_abstract">')
        for variant, expected in (
            (page, ["Brown University"]),
            (page.replace("Brown University", "Brown University <sup>1</sup>Meta"), ["NVIDIA"]),
            (page.replace("Brown University", "Brown University <sup>1</sup>Meta")
                 .replace("NVIDIA", "NVIDIA <sup>2</sup>Harvard University"), []),
        ):
            item = paper()
            gate = PaperAuthorGate(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=variant)))
            await gate.check([item], time.monotonic()+10)
            self.assertEqual(gate.result(item).get("institutions", []), expected)
            if expected == ["NVIDIA"]:
                self.assertEqual(gate.result(item)["author"], "Bob Lee")

    async def test_collective_requires_work_signature_and_two_named_core_contributors(self):
        page = ('<title>Untitled Document</title><div id="watermark-tr">arXiv:2610.00001v2 [cs.AI]</div>'
                '<article class="ltx_document"><a href="https://blocks.github.io/">Homepage</a>'
                '<h1 class="ltx_title_document"><object data="2610.00001v2/blocks_logo.svg"></object></h1>'
                '<div class="ltx_authors"><span class="ltx_personname">Example Team</span></div>'
                '<div class="ltx_abstract">Abstract</div>' + " " * 270000 +
                '<section class="ltx_section"><h2>Contributors (Alphabetical order)</h2>'
                '<p>Core Contributors</p><p>Alice Chen, Bob Lee</p></section></article>')
        with patch.dict("paradigms.paper_author_gate._COLLECTIVES", {"Example Team": "Example Research"}):
            for old, new in (("", ""), ("Bob Lee", "Other Name"), ("Example Team", "Unknown Group"),
                             ("Contributors (", "Acknowledgements ("), ("Core Contributors", "Other Contributors"),
                             ("v2 [", "v1 ["), ("blocks_logo", "other_logo"), ("blocks.github", "other.github")):
                item = paper()
                item.title = "Blocks: Block gated stream processing"
                def get(req):
                    return httpx.Response(200, text=page.replace(old, new))
                gate = PaperAuthorGate(transport=httpx.MockTransport(get))
                await gate.check([item], time.monotonic()+10)
                self.assertEqual(gate.admits(item), not old, old)
                self.assertEqual(gate.requests, 1)
                if not old:
                    result = gate.result(item)
                    self.assertEqual(result["basis"], "verified_collective")
                    self.assertNotIn("author", result)
                    self.assertEqual(result["contributors"], item.authors)
                    other = PaperAuthorGate()
                    self.assertEqual(other.result(item, prefetched={gate._key(item):result}), result)
                    route = probe(item)
                    gate.project(route)
                    facts = candidate_authorship(route)
                    self.assertEqual(len(facts), 2)
                    for fact in facts:
                        self.assertEqual(fact.role, "核心贡献者；集体署名：Example Team")
                        self.assertFalse(fact.affiliations)
                    item = route.evidence[0]
                    item.raw["arxiv_id"] = "2610.00001v3"
                    self.assertFalse(gate.admits(item))
                    self.assertFalse(any("Example Team" in f.role for f in candidate_authorship(route)))
                    self.assertFalse(PaperAuthorGate().result(item, prefetched={
                        gate._key(item): result}).get("team"))

    async def test_legacy_headers_require_version_and_actual_author(self):
        for version, name, expected in (("v2", "Alice Chen", True), ("v1", "Alice Chen", False),
                                        ("", "Alice Chen", False), ("v2", "Different Name", False)):
            item = paper()
            gate = PaperAuthorGate(self.store.campaigns, request_limit=0)
            from paradigms.paper_author_gate import POLICY
            self.store.campaigns.cache_save(POLICY, gate._legacy_header_key(item), {
                "status": "verified", "provider": "arxiv_byline", "author": name,
                "source_url": "https://arxiv.org/html/2610.00001" + version,
                "institutions": ["Brown University"], "basis": "key_author"})
            await gate.check([item], time.monotonic()+10)
            self.assertEqual(gate.admits(item), expected)
            self.assertEqual(gate.requests, 0)

    async def test_pdf_bound_matches_document_limit(self):
        from sources.document_limits import PDF_BYTE_LIMIT
        from sources.paper_byline_source import PDF_LIMIT, read_bindings
        self.assertEqual(PDF_LIMIT, PDF_BYTE_LIMIT)
        item = paper()
        for size, expected in [(16, "unqualified_binding"), (17, "size_limit")]:
            data = b"%PDF-" + b" " * (size - 5)
            transport = httpx.MockTransport(lambda r: httpx.Response(200, content=data))
            with patch("sources.paper_byline_source.PDF_LIMIT", 16), patch(
                    "sources.paper_byline_source._first_page", AsyncMock(return_value=FRONT)) as read:
                async with httpx.AsyncClient(transport=transport) as client:
                    _, status = await read_bindings(client, item, "2610.00001", PDF,
                                                    "https://arxiv.org/pdf/2610.00001v2", lambda r: None)
                self.assertEqual(status, expected)
                self.assertEqual(read.await_count, int(size == 16))

    async def test_transient_retry_only_after_peers_and_within_limit(self):
        for cap, status, attempts in [(2, 200, 2), (4, 200, 3), (4, 403, 3), (4, 429, 3), (4, 404, 4)]:
            seen = []
            def get(req):
                seen.append(req.url.path)
                if len(seen) == 1:
                    raise httpx.ReadError("reset")
                return httpx.Response(403 if len(seen) == 2 else status, text=(
                    '<title>Block gated stream processing</title><div class="ltx_creator">'
                    '<span class="ltx_personname">Alice Chen</span>'
                    '<span class="ltx_affiliation">Brown University</span></div><div class="ltx_abstract">'))
            items = [paper(), paper(2)]
            gate = PaperAuthorGate(request_limit=cap, transport=httpx.MockTransport(get))
            for _ in range(2):
                await gate.check(items, time.monotonic()+30, identity_plan=list, supplement_plan=list)
            self.assertEqual(seen, ["/html/2610.00001v2", "/html/2610.00002v2",
                                    "/html/2610.00001v2", "/pdf/2610.00001v2"][:attempts])
            self.assertEqual(gate.requests, attempts)
            self.assertEqual(gate.admits(items[0]), cap > 2 and status == 200)
            self.assertEqual(gate.supplements[items[0].fingerprint]["html"], "ReadError")

    async def test_supplement_doi_cannot_graft_its_identity_on_same_title(self):
        from paradigms.discovery import _merge_origins
        for reverse in (False, True):
            primary, data = paper(), paper()
            primary.identifiers = {"doi": "10.48550/arxiv.2610.00001"}
            data.identifiers = {"doi": "10.6084/m9.figshare.123456.v1"}
            for item in (primary, data):
                item.source = "openalex"
                item.url = "https://doi.org/" + item.identifiers["doi"]
            records = _merge_origins([data, primary] if reverse else [primary, data])
            self.assertEqual(len(records), 2)
            primary.identifiers["doi"] = data.identifiers["doi"]
            gate = PaperAuthorGate(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
            await gate.check([primary], time.monotonic()+1)
            self.assertEqual(gate.result(primary)["reason"], "conflicting_work_identifiers")
            self.assertEqual(gate.requests, 0)

    def test_date_masthead_mixed_markers_and_no_abstract_heading(self):
        item = paper()
        self.assertEqual(pdf_bindings(item, FRONT, "2610.00001"),
                         [("Alice Chen", ["Cornell University", "NVIDIA"]), ("Bob Lee", ["NVIDIA"])])
        self.assertEqual(pdf_bindings(item, FRONT.replace("NVIDIA 2", "NVIDIA,2"), "2610.00001"),
                         pdf_bindings(item, FRONT, "2610.00001"))
        for invalid in (FRONT.replace("2610.00001", "2610.00002"), FRONT.replace("gated", "other"),
                        FRONT.replace("1NVIDIA", "Abstract\n1NVIDIA"), FRONT.replace("Alice Chen", "Different Name"),
                        FRONT.replace("1NVIDIA 2Cornell University", "1NVIDIA 1Other University"),
                        FRONT.replace("1NVIDIA 2Cornell University", "1alice@nvidia.com"),
                        "NVIDIA\nAlice Chen\nAbstract\n" + FRONT):
            self.assertEqual(pdf_bindings(item, invalid, "2610.00001"), [])

    async def test_pdf_worker_extracts_real_page_and_rejects_corruption(self):
        self.assertIn("Scheduling mechanism", await _first_page(pdf_fixture()))
        with self.assertRaises(ValueError):
            await _first_page(b"%PDF-not-a-document")

    def test_project_domain_backlink_and_person_are_independent_requirements(self):
        item = paper()
        for url in ("http://domain.github.io", "https://domain.github.io.attacker.org/test",
                    "https://127.0.0.1/test", "https://domain.github.io:8443", "https://user@domain.github.io"):
            item.raw["arxiv_comment"] = "Project page: " + url
            self.assertNotIn(PROJECT, locations(item, "2610.00001"))
        for invalid in (PAGE.replace("2610.00001", "2610.00002"), PAGE.replace("gated", "different"),
                        PAGE.replace("Bob Lee", "Bob Lin"), PAGE.replace("2</sup>NVIDIA", "1</sup>NVIDIA"),
                        PAGE + '<span class="author-block"><sup>2</sup>Different Lab</span>'):
            self.assertFalse(project_bindings(item, invalid, "2610.00001"))

    async def test_project_partial_team_reaches_sub_and_links_but_not_another_revision(self):
        item = paper()
        item.raw["arxiv_comment"] = "Project page: https://example.github.io/"
        seen = []
        def get(req):
            seen.append(str(req.url))
            return httpx.Response(404) if req.url.host == "arxiv.org" else httpx.Response(200, text=PAGE)
        proc = focus_process()
        gate = proc.paper_author_gate = PaperAuthorGate(self.store.campaigns, transport=httpx.MockTransport(get))
        async def screen(items):
            self.assertTrue(gate.admits(items[0]))
            return {i.fingerprint: ("full_review", "fixture") for i in items}
        proc.analyzer.prefetch_origin_eligibility.side_effect = screen
        stats = {}
        selected = await proc._select_origin_scope([item], time.monotonic()+30, stats)
        self.assertEqual(selected, [item])
        self.assertEqual(gate.result(item)["basis"], KNOWN_TEAM_MEMBER)
        self.assertEqual(seen, ["https://arxiv.org/html/2610.00001v2", "https://example.github.io/"])
        self.assertEqual(stats["work_census"]["allocation"]["supplement_recovered"], 1)
        self.assertEqual(stats["work_census"]["trial_funnel"]["answered"], 1)
        route = probe(item)
        gate.project(route)
        facts = candidate_authorship(route)
        self.assertEqual(facts[0].affiliations, ())
        self.assertEqual(facts[1].affiliations, ("NVIDIA",))
        self.assertFalse(_ungrounded_url_violations(facts[1].source_url, [route]))
        gate.reset()
        await gate.check([item], time.monotonic()+5)
        self.assertEqual(gate.requests, 0)
        item.summary += "Updated."
        self.assertFalse(gate.admits(item))

    async def test_priority_pdf_after_first_visits_no_budget_bypass_or_false_negative(self):
        for cap, status, recovered in ((2, 404, False), (3, 404, True), (5, 429, False)):
            a, b = paper(), paper(2)
            seen = []
            def get(req):
                seen.append(req.url.path)
                if req.url.path.startswith("/html/"):
                    return httpx.Response(status)
                return httpx.Response(200, content=b"%PDF-stub")
            gate = PaperAuthorGate(request_limit=cap, transport=httpx.MockTransport(get))
            agenda = Agenda([a,b], options=self.options)
            with patch("sources.paper_byline_source._first_page", AsyncMock(return_value=FRONT)):
                await gate.check([a,b], time.monotonic()+30, identity_plan=agenda.identity_plan,
                                 supplement_plan=agenda.supplement_plan)
            self.assertEqual(gate.admits(a), recovered)
            self.assertFalse(gate.admits(b))
            self.assertEqual(seen[:2], ["/html/2610.00001v2", "/html/2610.00002v2"])
            self.assertEqual(len(seen), 2 + int(recovered))
            self.assertEqual(gate.requests, len(seen))
            if recovered:
                self.assertEqual(gate.result(a)["provider"], PDF)
                self.assertEqual(seen[-1], "/pdf/2610.00001v2")

    async def test_old_unserved_dependency_gets_one_retry_and_no_extra_cap(self):
        item = paper()
        gate = PaperAuthorGate(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
        await gate.check([item], time.monotonic()+10)
        previous = gate.request_limit
        for _ in range(2):
            await gate.check([item, item], time.monotonic()+10, supplement_plan=list)
        self.assertEqual(gate.requests, 2)
        self.assertEqual(gate.request_limit, previous)
        self.assertFalse(gate.admits(item))

    async def test_cross_source_team_history_not_admission_and_no_future_leak(self):
        from datetime import timedelta
        early = graph_peer(paper())
        early.raw["author_affiliations"]["Alice Chen"] = ["Cornell University", "NVIDIA"]
        old = Agenda([early], options=self.options)
        gate = PaperAuthorGate(request_limit=0)
        await gate.check([early], time.monotonic()+5)
        old.record_identities(gate)
        self.store.checkpoint_work_reviews("a", NOW-timedelta(days=1), old.rows)
        new = paper(2)
        current = Agenda([new], options=self.options, store=self.store)
        current.record_identities(gate)
        self.assertFalse(gate.admits(new))
        self.assertIn("prior_roster_lead", current.rows[new.fingerprint]["reasons"])
        self.assertNotIn("team_continuity", current.rows[new.fingerprint]["reasons"])
        gate = PaperAuthorGate(transport=httpx.MockTransport(lambda r: httpx.Response(
            404) if r.url.path.startswith("/html") else httpx.Response(200, content=b"%PDF-stub")))
        with patch("sources.paper_byline_source._first_page", AsyncMock(return_value=FRONT.replace("00001","00002"))):
            await gate.check(current.rank([new]), time.monotonic()+30, identity_plan=current.identity_plan,
                             supplement_plan=current.supplement_plan)
        current.record_identities(gate)
        self.assertEqual(current.rows[new.fingerprint]["prior_works"], ["arxiv:2610.00001"])
        self.assertEqual(review_funnel(current, old.rows)["missing_or_changed"], 1)
        self.assertEqual(review_funnel(current, current.rows)["observed_verified"], 1)
