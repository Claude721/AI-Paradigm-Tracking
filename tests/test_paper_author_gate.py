"""Check the real author adapter and prove screening never sends pending papers."""
import asyncio
import copy
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

import config
from database.origin_state import source_signature
from database.paradigm_store import ParadigmStore, _deep_checkpoint_input_signature
from paradigms.analyzer import ParadigmAnalyzer, ParadigmSynthesizer
from paradigms.models import EvidenceType, assess_candidate_freshness
from paradigms.discovery import ParadigmDiscovery, _merge_origins
from paradigms.paper_author_gate import AUTHOR_HOLD, KNOWN_TEAM_MEMBER, OPENALEX_AUTHORSHIP, PaperAuthorGate
from runtime_clock import research_window
from tests.test_research_focus import focus_process
from tests import test_v0_delivery as fixture
from tests import test_production_failure_regressions as synthesis_fixture
from tests.test_v0_delivery import NOW, batch, origin
from tests.test_paradigm_pipeline import candidate


def page(item, *, affiliation="Affiliation: Example Institute", author=None):
    return (f'<html><head><title>{item.title}</title></head><body>'
            f'<div class="ltx_creator"><span class="ltx_personname">{author or item.authors[0]}</span>'
            f'<span class="ltx_affiliation">{affiliation}</span></div>'
            '<div class="ltx_abstract">Content below this point is not identity evidence.</div></body></html>')


def partial_page(item, affiliation):
    # This view did not expose the first author's identity. The remaining
    # person's byline order in the original source must not silently change.
    return page(item, author=item.authors[-1], affiliation=affiliation)


def graph_peer(item):
    graph = copy.deepcopy(item)
    graph.source = 'openalex'
    graph.identifiers['openalex'] = 'https://openalex.org/W10'
    graph.raw.update(author_openalex_map={graph.authors[0]: 'https://openalex.org/A10'},
                     author_affiliations={graph.authors[0]: ['Example Institute']})
    return graph


class PaperAuthorGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_date_lookup_keeps_verified_byline_through_queue_and_restart(self):
        from sources.publication_dates import resolve_origin_dates
        paper = origin()
        paper.source = "huggingface-papers"
        paper.published_at = "2026-10-07T00:00:00.000Z"
        preview = copy.deepcopy(paper)
        helper = fixture.V0DeliveryTests()
        helper.store = ParadigmStore(Path(self.enterContext(tempfile.TemporaryDirectory())) / "state.db")
        process = helper.process(batch([paper]), accepted=True)
        process.delivery_contract_version = 5
        discover = process.discovery.run
        process.discovery = ParadigmDiscovery()
        gate = process.paper_author_gate = PaperAuthorGate(helper.store.campaigns,
            request_limit=1, transport=httpx.MockTransport(lambda r: httpx.Response(200, text=page(paper))))
        landing = "[v1] Wed, 7 Oct 2026 10:20:30 UTC"
        async def resolve(items):
            return await resolve_origin_dates(items, client_factory=lambda **kwargs: httpx.AsyncClient(
                transport=httpx.MockTransport(lambda r: httpx.Response(200, text=landing)), **kwargs))
        with patch.object(ParadigmDiscovery, "run", discover), \
                patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", False), \
                patch("sources.publication_dates.resolve_origin_dates", side_effect=resolve):
            result = await process.run(reference_time=NOW)
        self.assertEqual(result["date_verified_byline_reuse"], 1)
        self.assertEqual(result["analysis_count"], 1)
        self.assertEqual(len(process.pending_delivery), 1)
        self.assertEqual(gate.requests, 1)
        stored = process.pending_delivery[0].evidence[0]
        self.assertEqual(stored.published_at, "2026-10-07T10:20:30+00:00")
        self.assertNotEqual(stored.source_revision, source_signature(preview))
        fresh = PaperAuthorGate(helper.store.campaigns, request_limit=0)
        await fresh.check([stored], time.monotonic()+5)
        self.assertTrue(fresh.admits(stored))
        self.assertEqual(fresh.result(stored), fresh.result(preview))

    async def test_date_proof_requires_same_work_edition_and_unchanged_byline(self):
        paper = origin()
        paper.raw.update(arxiv_id="2610.00001v1", arxiv_last_revised_at="prior")
        gate = PaperAuthorGate(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=page(paper))))
        await gate.check([paper], time.monotonic()+5)
        self.assertTrue(gate.admits(paper))
        dated = copy.deepcopy(paper)
        dated.published_at = "2026-10-07T00:00:00.000Z"
        dated.raw.update(publication_date_source="arxiv_submission_history", publication_date_status="verified")
        for change in (
            lambda i: i.raw.update(arxiv_id="2610.00001v2"),
            lambda i: i.raw.update(arxiv_last_revised_at="changed"),
            lambda i: i.raw.update(author_affiliations={i.authors[0]: ["Other University"]}),
            lambda i: i.raw.update(publication_date_status="unresolved_pending"),
            lambda i: i.authors.append("Different Author"),
            lambda i: i.identifiers.update(arxiv="2610.00002"),
            lambda i: setattr(i, "summary", "different"),
            lambda i: setattr(i, "source_revision", "bound"),
        ):
            changed = copy.deepcopy(dated)
            change(changed)
            self.assertFalse(gate.retain_dated_proof(paper, changed))
            self.assertFalse(gate.admits(changed))
        self.assertFalse(PaperAuthorGate().retain_dated_proof(paper, dated))
        self.assertTrue(gate.retain_dated_proof(paper, dated))
        self.assertTrue(gate.admits(dated))

    async def test_rate_limit_keeps_dispatched_peers_and_stops_the_tail(self):
        limited, healthy, waiting = origin(1), origin(2), origin(3)
        for order in ([limited, healthy, waiting], [healthy, limited, waiting]):
            for deferred in (False, True):
                with self.subTest(first=order[0].url, deferred=deferred):
                    seen = []
                    async def handler(request):
                        seen.append(request.url.path)
                        if deferred:
                            await asyncio.sleep(0)  # A real I/O suspension vs inline MockTransport.
                        if request.url.path.endswith("00001"):
                            return httpx.Response(429)
                        return httpx.Response(200, text=page(healthy))

                    gate = PaperAuthorGate(concurrency=2, transport=httpx.MockTransport(handler))
                    await gate.check(order, time.monotonic()+5, identity_plan=list)
                    self.assertCountEqual(seen, ["/html/2610.00001", "/html/2610.00002"])
                    self.assertEqual(gate.result(limited), {"status": "unavailable", "reason": "http_429"})
                    self.assertTrue(gate.admits(healthy))
                    self.assertEqual(gate.result(waiting), {
                        "status": "not_executed", "reason": "identity_rate_limited"})

    async def test_cooldown_honors_provider_delay_and_keeps_local_proofs(self):
        limited, waiting, graph = origin(1), origin(2), graph_peer(origin(3))
        def handler(request):
            if gate.requests == 1:
                return httpx.Response(429, headers={"Retry-After": "125"})
            return httpx.Response(200, text=page(limited if request.url.path.endswith("00001") else waiting))
        gate = PaperAuthorGate(concurrency=1, transport=httpx.MockTransport(handler))
        with patch("paradigms.paper_author_gate.time") as clock:
            clock.monotonic.return_value = 100
            await gate.check([limited], 300, identity_plan=list)
            clock.monotonic.return_value = 224
            await gate.check([waiting, graph, limited], 300)
            self.assertTrue(gate.admits(graph))
            self.assertFalse(gate.admits(waiting))
            self.assertEqual(gate.requests, 1)
            clock.monotonic.return_value = 226
            await gate.check([limited, waiting], 300)
            self.assertEqual(gate.requests, 3)
            self.assertTrue(all(gate.admits(i) for i in [limited, waiting, graph]))

    async def test_redirect_never_spends_an_already_assigned_peer_slot(self):
        redirect, healthy = origin(1), origin(2)
        def handler(request):
            if request.url.path.endswith("00001"):
                return httpx.Response(302, headers={"location": str(request.url)+"v2"})
            return httpx.Response(200, text=page(healthy))
        gate = PaperAuthorGate(concurrency=2, request_limit=2, transport=httpx.MockTransport(handler))
        await gate.check([redirect, healthy], time.monotonic()+5)
        self.assertEqual(gate.requests, 2)
        self.assertEqual(gate.result(redirect)["reason"], "identity_request_limit")
        self.assertTrue(gate.admits(healthy))

    async def test_cancelled_dispatch_drains_tasks_and_releases_slots(self):
        started, closed = asyncio.Event(), asyncio.Event()
        first, peer = origin(1), origin(2)
        async def handler(request):
            if request.url.path.endswith("00001"):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    closed.set()
            return httpx.Response(200, text=page(peer))
        gate = PaperAuthorGate(concurrency=1, request_limit=2, transport=httpx.MockTransport(handler))
        task = asyncio.create_task(gate.check([first, peer], time.monotonic()+5))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(closed.is_set())
        self.assertEqual(gate.requests, 1)
        await gate.check([peer], time.monotonic()+5)
        self.assertTrue(gate.admits(peer))
        self.assertEqual(gate.requests, 2)

    async def test_partial_team_receipt_uses_only_current_author_and_institution(self):
        for affiliation in ("Affiliation: NVIDIA Corporation", "School of Computing, Cornell University", "MIT", "清华大学"):
            with self.subTest(affiliation=affiliation):
                item = origin()
                item.authors = ["Alice Chen", "Bob Lee"]
                gate = PaperAuthorGate(transport=httpx.MockTransport(lambda r: httpx.Response(
                    200, text=partial_page(item, affiliation))))
                await gate.check([item], time.monotonic()+5)
                result = gate.result(item)
                self.assertTrue(gate.admits(item), result)
                self.assertEqual(result["basis"], KNOWN_TEAM_MEMBER)
                self.assertEqual((result["author"], result["role"]), ("Bob Lee", "共同署名作者"))
                self.assertEqual(len(result["institutions"]), 1)
                self.assertEqual(item.authors, ["Alice Chen", "Bob Lee"])
                self.assertNotIn("author_affiliations", item.raw)

    async def test_unbound_or_spoofed_known_affiliations_do_not_unlock_paper(self):
        item = origin()
        item.authors = ["Alice Chen", "Bob Lee"]
        item.organization = "NVIDIA"
        item.raw["author_profile_urls"] = {"Bob Lee": "https://example.org/NVIDIA/Bob"}
        ambiguous = partial_page(item, "NVIDIA").replace(
            '<span class="ltx_personname">Bob Lee</span>',
            '<span class="ltx_personname">Bob Lee</span><span class="ltx_personname">Carol Park</span>')
        acknowledgement = partial_page(item, "").replace(
            'Bob Lee</span>', 'Bob Lee<sup><a href="#note">1</a></sup></span>').replace(
            '<div class="ltx_abstract">', '<p id="note">NVIDIA</p><div class="ltx_abstract">')
        for html in (
            partial_page(item, "NVIDIA alumni association"),
            partial_page(item, "Example Institute"),
            partial_page(item, "bob@nvidia.com"),
            page(item, author="Unrelated Person", affiliation="NVIDIA"),
            partial_page(item, ""),
            ambiguous,
            acknowledgement,
        ):
            with self.subTest(html=html):
                gate = PaperAuthorGate(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=html)))
                await gate.check([item], time.monotonic()+5)
                self.assertFalse(gate.admits(item), gate.result(item))

    async def test_explicit_numbered_and_shared_byline_links_can_supply_partial_proof(self):
        item = origin()
        item.authors = ["Alice Chen", "Bob Lee", "Carol Park"]
        grouped = partial_page(item, "NVIDIA").replace("Carol Park</span>", "Bob Lee, Carol Park</span>")
        numbered = partial_page(item, "").replace(
            'Carol Park</span>', 'Carol Park<sup><a href="#inst">1</a></sup></span>').replace(
            '<div class="ltx_abstract">',
            '<span class="ltx_affiliation" id="inst">NVIDIA</span><div class="ltx_abstract">')
        for html, author in ((grouped, "Bob Lee"), (numbered, "Carol Park")):
            with self.subTest(author=author):
                gate = PaperAuthorGate(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=html)))
                await gate.check([item], time.monotonic()+5)
                result = gate.result(item)
                self.assertEqual((result.get("basis"), result.get("author")), (KNOWN_TEAM_MEMBER, author))

    async def test_graph_partial_proof_survives_exact_fold_not_title_merge(self):
        for same_work in (True, False):
            with self.subTest(same_work=same_work):
                paper = origin()
                paper.title = "Research method with a sufficiently specific title"
                paper.authors = ["Alice Chen", "Bob Lee"]
                graph = graph_peer(paper)
                # The nominal graph first author is absent from the canonical
                # byline. It must not hide a qualified common coauthor.
                graph.authors = ["Foreign Person", "Bob Lee"]
                graph.raw.update(author_openalex_map={"Foreign Person": "https://openalex.org/A11",
                                                       "Bob Lee": "https://openalex.org/A12"},
                                 author_affiliations={"Foreign Person": ["Example Institute"], "Bob Lee": ["MIT"]})
                if not same_work:
                    graph.url = origin(2).url
                    graph.identifiers["arxiv"] = "2610.00002"
                merged = _merge_origins([paper, graph])[0]
                gate = PaperAuthorGate(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
                await gate.check([merged], time.monotonic()+5)
                self.assertEqual(gate.admits(merged), same_work)
                if same_work:
                    result = gate.result(merged)
                    self.assertEqual((result["author_id"], result["basis"]), ("https://openalex.org/A12", KNOWN_TEAM_MEMBER))
                    self.assertEqual(gate.requests, 0)

    async def test_unpublished_name_mismatch_and_brand_only_do_not_unlock(self):
        a, b = origin(1), origin(2)
        b.raw["author_profile_urls"] = {b.authors[0]: "https://linkedin.com/in/famous-name"}
        def handler(request):
            return httpx.Response(200, text=page(a, author="Unrelated Namesake") if request.url.path.endswith("00001") else page(b, affiliation=""))
        gate = PaperAuthorGate(transport=httpx.MockTransport(handler))
        await gate.check([a, b], time.monotonic()+5)
        self.assertEqual([gate.result(item)["status"] for item in (a,b)], ["unverified", "unverified"])

    async def test_revision_can_reach_only_verified_papers_before_any_sub_call(self):
        old, unknown, essay = origin(1), origin(2), origin(3)
        old.published_at = (NOW - timedelta(days=45)).isoformat()
        old.raw.update(updated_at=(NOW - timedelta(days=2)).isoformat(), arxiv_id="2610.00001v2")
        essay.evidence_type = EvidenceType.CONCEPT_ESSAY
        essay.source = "lesswrong"
        essay.url = "https://www.lesswrong.com/posts/abc123/a-new-mechanism"
        essay.raw["author_roles"] = {essay.authors[0]: "论坛文章作者/机制提出者"}
        observed = []
        def handler(request):
            observed.append(request.url.path)
            return httpx.Response(429) if request.url.path.endswith('00002') else httpx.Response(200, text=page(old))
        process = focus_process()
        process.paper_author_gate = PaperAuthorGate(transport=httpx.MockTransport(handler))
        stats = {}
        with research_window(NOW), patch.object(config,"PARADIGM_RESEARCH_FOCUS_ENABLED",False):
            result=await process._select_origin_scope([old,unknown,essay],time.monotonic()+5,stats)
        self.assertEqual({item.fingerprint for item in result}, {old.fingerprint, essay.fingerprint})
        prefetched = [e for call in process.analyzer.prefetch_origin_eligibility.await_args_list for e in call.args[0]]
        self.assertNotIn(unknown.fingerprint, {item.fingerprint for item in prefetched})
        self.assertIn('/html/2610.00001v2',observed)
        self.assertEqual(stats['paper_author_selection']['deferred'][0]['status'],'unavailable')
        self.assertEqual(assess_candidate_freshness(candidate([old]),reference_time=NOW,window_days=7)['decision'],'defer')

    async def test_candidate_author_check_survives_disabled_momentum_filter(self):
        a,b=origin(1),origin(2)
        process=focus_process()
        process.paper_author_gate=PaperAuthorGate(transport=httpx.MockTransport(lambda r:
            httpx.Response(200,text=page(a)) if r.url.path.endswith('00001') else httpx.Response(200,text='<title>Sign in</title>')))
        first,second=candidate([a]),candidate([b]); second.key='other'
        with patch.object(config,'PARADIGM_RESEARCH_FOCUS_ENABLED',False):
            ready,watched,failed=await process._focus_before_deep([first,second],[],time.monotonic()+5,{})
        self.assertEqual(ready,[first]);self.assertEqual(watched,[second]);self.assertEqual(failed,[])
        process.analyzer.prefetch_origin_eligibility.assert_not_awaited()

    async def test_analyzer_is_fail_closed_for_direct_prefetch_and_extraction(self):
        item=origin()
        gate=PaperAuthorGate(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
        analyzer=ParadigmAnalyzer(enable_batch_prefilter=True, paper_author_gate=gate)
        with patch.object(analyzer,'_get_client',side_effect=AssertionError('must not access model')):
            self.assertEqual(await analyzer.prefetch_origin_eligibility([item]),{})
            values=await analyzer.extract(item)
            self.assertFalse(values[0].rubric_assessment)
            self.assertIn('未调用技术模型',values[0].rejection_reason)

    async def test_synthesis_does_not_send_unverified_historical_inputs(self):
        item=candidate([origin()])
        main=ParadigmSynthesizer(paper_author_gate=PaperAuthorGate(request_limit=0))
        with patch.object(main,'_get_client',side_effect=AssertionError('must not access MAIN')):
            await main.run([item])
        self.assertIn('未调用综合模型',item.rubric_assessment['failure_reason'])
        self.assertFalse(item.rubric_assessment['decision'] in {'report','reject'})

    async def test_header_probe_budget_counts_same_work_redirect(self):
        item=origin()
        class Cache:
            receipts={}
            def cache_get(self, stage, key): return self.receipts.get((stage,key))
            def cache_save(self, stage, key, result): self.receipts[(stage,key)]=result
        cache=Cache()
        def handler(request):
            return httpx.Response(200,text=page(item)) if request.url.path.endswith('v2') else httpx.Response(302,headers={'Location': str(request.url)+'v2'})
        gate=PaperAuthorGate(cache,request_limit=2,transport=httpx.MockTransport(handler))
        await gate.check([item,item],time.monotonic()+5,request_limit=1)
        self.assertEqual(gate.result(item)['reason'],'identity_request_limit')
        self.assertEqual(gate.requests,1)
        self.assertFalse(cache.receipts)
        gate.reset()
        await gate.check([item],time.monotonic()+5)
        self.assertEqual(gate.requests,2)
        self.assertTrue(gate.admits(item))
        item.source_revision=source_signature(item)
        gate.reset()
        await gate.check([item],time.monotonic()+5)
        self.assertTrue(gate.admits(item));self.assertEqual(gate.requests,0)
        item.source_revision='new-revision'
        self.assertFalse(gate.admits(item))

    async def test_work_graph_affiliation_needs_same_named_key_author_id(self):
        item=origin();item.source='openalex';item.identifiers['openalex']='https://openalex.org/W1'
        item.raw['author_affiliations']={item.authors[0]:['Example Laboratory']}
        item.raw['author_openalex_map']={item.authors[0]:'https://openalex.org/A1'}
        gate=PaperAuthorGate(request_limit=0)
        await gate.check([item],time.monotonic()+5)
        self.assertEqual(gate.result(item)['provider'],'openalex_work')
        self.assertEqual(gate.requests,0)

    async def test_folded_exact_work_keeps_graph_proof_even_when_html_is_down(self):
        paper = origin()
        tapped = []
        gate = PaperAuthorGate(transport=httpx.MockTransport(lambda req: tapped.append(str(req.url)) or httpx.Response(404)))
        result = _merge_origins([paper, graph_peer(paper)])[0]
        await gate.check([result], time.monotonic()+5)
        self.assertEqual(result.source, 'arxiv')
        self.assertEqual(gate.result(result)['source_url'], 'https://openalex.org/W10')
        self.assertEqual(gate.result(result)['author_id'], 'https://openalex.org/A10')
        self.assertEqual(tapped, [])

    async def test_title_only_index_does_not_erase_work_linked_partial_proof(self):
        paper = origin()
        paper.title = "An exact title appearing in multiple discovery sources"
        paper.authors = ["Alice Chen", "Bob Lee"]
        graph = graph_peer(paper)
        graph.raw.update(author_openalex_map={"Bob Lee": "https://openalex.org/A12"},
                         author_affiliations={"Bob Lee": ["Cornell University"]})
        weak = copy.deepcopy(paper)
        weak.source = "huggingface-papers"
        weak.url = "https://huggingface.co/papers/unlinked-index"
        weak.identifiers = {"index": "aggregate-17"}
        weak.raw.update(author_openalex_map={"Bob Lee": "https://openalex.org/A99"},
                        author_affiliations={"Bob Lee": ["NVIDIA"]})
        for sources in ([paper, graph, weak], [paper, weak, graph],
                        [*_merge_origins(copy.deepcopy([paper, graph])), weak]):
            with self.subTest(sources=[item.source for item in sources]):
                merged, = _merge_origins(copy.deepcopy(sources))
                gate = PaperAuthorGate(transport=httpx.MockTransport(lambda req: httpx.Response(429)))
                await gate.check([merged], time.monotonic()+5)
                result = gate.result(merged)
                self.assertEqual(result["status"], "verified", result)
                self.assertEqual(result["basis"], KNOWN_TEAM_MEMBER)
                self.assertEqual(result["author_id"], "https://openalex.org/A12")
                self.assertEqual(result["institutions"], ["Cornell University"])
                self.assertEqual(merged.url, paper.url)
                self.assertEqual(gate.requests, 0)

    async def test_unaligned_fold_that_changes_locator_does_not_carry_prior_proof(self):
        for change in ("arxiv", "doi", "openalex", "url", "canonical_source_url"):
            with self.subTest(change=change):
                paper = origin()
                paper.title = "An exact title shared by unaligned bibliographic entries"
                paper.identifiers = {"arxiv": "2610.00001", "doi": "10.1000/primary"}
                if change == "url":
                    # A stable arXiv ID exists, but the stored primary link is
                    # lower-ranked and can be displaced by a new opaque URL.
                    paper.url = "https://huggingface.co/papers/old-index"
                graph = graph_peer(paper)
                other = copy.deepcopy(paper)
                other.source = "index"
                other.url = "https://example.org/unrelated-work"
                other.identifiers = {
                    "arxiv": {"arxiv": "2610.00002"},
                    "doi": {"doi": "10.1000/different"},
                    "openalex": {"openalex": "https://openalex.org/W99"},
                }.get(change, {})
                if change == "canonical_source_url":
                    other.raw["canonical_source_url"] = other.url
                records = _merge_origins([paper, graph, other])
                if change in {"arxiv", "doi"}:
                    # Two incompatible stable works now stay separate, so
                    # the foreign record cannot revoke the original's proof.
                    self.assertEqual(len(records), 2)
                    self.assertIsNotNone(records[0].raw.get(OPENALEX_AUTHORSHIP))
                    self.assertIsNone(records[1].raw.get(OPENALEX_AUTHORSHIP))
                    continue
                merged, = records
                self.assertIsNone(merged.raw.get(OPENALEX_AUTHORSHIP))
                gate = PaperAuthorGate(transport=httpx.MockTransport(lambda req: httpx.Response(429)))
                await gate.check([merged], time.monotonic()+5)
                self.assertFalse(gate.admits(merged))

    async def test_exact_openalex_correction_supersedes_proof_in_retried_batch(self):
        paper = origin()
        paper.authors = ["Alice Chen", "Bob Lee"]
        graph = graph_peer(paper)
        for affiliations in ({}, {"Bob Lee": ["NVIDIA"]}):
            with self.subTest(affiliations=affiliations):
                earlier, = _merge_origins(copy.deepcopy([paper, graph]))
                corrected = copy.deepcopy(graph)
                corrected.raw["author_openalex_map"]["Bob Lee"] = "https://openalex.org/A12"
                corrected.raw["author_affiliations"] = affiliations
                fresh, = _merge_origins([corrected])
                merged, = _merge_origins([earlier, fresh])
                gate = PaperAuthorGate(transport=httpx.MockTransport(lambda req: httpx.Response(404)))
                await gate.check([merged], time.monotonic()+5)
                if affiliations:
                    self.assertEqual(gate.result(merged)["basis"], KNOWN_TEAM_MEMBER)
                    self.assertEqual(gate.result(merged)["author"], "Bob Lee")
                    self.assertEqual(gate.requests, 0)
                else:
                    self.assertIsNone(merged.raw.get(OPENALEX_AUTHORSHIP))
                    self.assertFalse(gate.admits(merged))

    async def test_discovery_title_match_or_foreign_author_cannot_graft_proof(self):
        for kind in ('wrong_paper', 'wrong_author', 'conflicting_doi'):
            with self.subTest(kind=kind):
                paper = origin()
                # Long title enables the existing title-based discovery fold.
                paper.title = 'A precise shared title for an unrelated work'
                graph = graph_peer(paper)
                if kind == 'wrong_paper':
                    graph.url = origin(2).url
                    graph.identifiers['arxiv'] = '2610.00002'
                elif kind == 'wrong_author':
                    graph.authors = ['Foreign Author']
                    graph = graph_peer(graph)
                else:
                    paper.identifiers['doi'] = '10.1000/one'
                    graph.identifiers['doi'] = '10.1000/two'
                result = _merge_origins([paper, graph, copy.deepcopy(graph)])[0]
                self.assertIsNone(result.raw.get(OPENALEX_AUTHORSHIP))
                gate = PaperAuthorGate(transport=httpx.MockTransport(lambda req: httpx.Response(404)))
                await gate.check([result], time.monotonic()+5)
                self.assertFalse(gate.admits(result))

    async def test_graph_metadata_correction_does_not_reuse_stale_positive_proof(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ParadigmStore(Path(directory)/'state.db')
            paper = origin()
            good = _merge_origins([copy.deepcopy(paper), graph_peer(paper)])[0]
            gate = PaperAuthorGate(store.campaigns, request_limit=0)
            await gate.check([good], time.monotonic()+5)
            self.assertTrue(gate.admits(good))
            corrected = graph_peer(paper)
            corrected.raw['author_affiliations'] = {}
            latest = _merge_origins([copy.deepcopy(paper), corrected])[0]
            self.assertEqual(source_signature(good), source_signature(latest))
            self.assertIsNone(latest.raw.get(OPENALEX_AUTHORSHIP))
            gate = PaperAuthorGate(store.campaigns, request_limit=0)
            self.assertFalse(gate.admits(latest))

    async def test_old_route_snapshot_reuses_same_version_source_receipt_not_stale_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ParadigmStore(Path(directory)/'state.db')
            paper = origin()
            paper.authors = ["Alice Chen", "Bob Lee"]
            graph = graph_peer(paper)
            graph.raw.update(author_openalex_map={"Bob Lee": "https://openalex.org/A12"},
                             author_affiliations={"Bob Lee": ["Cornell University"]})
            detached = _merge_origins([paper, graph])[0]
            detached, _, _ = store.observe_origins([detached]); detached=detached[0]
            old = copy.deepcopy(detached)
            old.raw.pop(OPENALEX_AUTHORSHIP)
            gate = PaperAuthorGate(store.campaigns, request_limit=0)
            await gate.check([old], time.monotonic()+5)
            self.assertTrue(gate.admits(old))
            self.assertEqual(gate.result(old)["basis"], KNOWN_TEAM_MEMBER)
            self.assertNotIn(OPENALEX_AUTHORSHIP, old.raw)
            latest = origin()
            latest.authors = paper.authors[:]
            corrected = graph_peer(latest)
            corrected.raw['author_affiliations'] = {}
            current = _merge_origins([latest, corrected])[0]
            current, _, _ = store.observe_origins([current]); current=current[0]
            self.assertEqual(detached.source_revision, current.source_revision)
            await gate.check([detached], time.monotonic()+5)
            self.assertFalse(gate.admits(detached))

    async def test_real_main_prompt_sees_only_verified_work_but_keeps_all_cas_inputs(self):
        healthy, uncertain, ruled_out = origin(1), origin(2), origin(3)
        uncertain.summary = 'UNREADABLE_AUTHOR_PENDING_MARKER'
        ruled_out.summary = 'EXCLUDED_HISTORICAL_PAPER_MARKER'
        checked = []
        def handler(req):
            checked.append(req.url.path)
            return httpx.Response(200, text=page(healthy)) if req.url.path.endswith('00001') else httpx.Response(404)
        with tempfile.TemporaryDirectory() as directory:
            store = ParadigmStore(Path(directory)/'state.db')
            origins, _, _ = store.observe_origins([healthy, uncertain, ruled_out])
            item = candidate(origins[:2]); item.excluded_evidence = origins[2:]; item.status='pending_deep'
            store.save_candidates([item])
            item = store.load_candidate_snapshots([item.key])[0]
            expected_revision = _deep_checkpoint_input_signature(item)
            process=focus_process()
            process.paper_author_gate=PaperAuthorGate(store.campaigns,transport=httpx.MockTransport(handler))
            with patch.object(config,'PARADIGM_RESEARCH_FOCUS_ENABLED',False):
                ready, watched, failed = await process._focus_before_deep([item], [], time.monotonic()+5, {})
            self.assertEqual((ready, watched, failed), ([item], [], []))
            self.assertNotIn('/html/2610.00003', checked)
            client, call = synthesis_fixture.client_for(synthesis_fixture.synthesis_payload([0]))
            synth = ParadigmSynthesizer(client=client, model='offline', paper_author_gate=process.paper_author_gate)
            result = copy.deepcopy(item)
            await synth.run([result])
            prompt = call.call_args.kwargs['messages'][0]['content']
            self.assertIn(healthy.url, prompt)
            self.assertNotIn(uncertain.url, prompt)
            self.assertNotIn(ruled_out.url, prompt)
            self.assertNotIn(uncertain.summary, prompt)
            self.assertNotIn(ruled_out.summary, prompt)
            self.assertEqual(result.rubric_assessment['decision'], 'report')
            self.assertEqual(_deep_checkpoint_input_signature(result), expected_revision)
            self.assertEqual([e.fingerprint for e in result.evidence], [healthy.fingerprint])
            self.assertFalse(result.excluded_evidence[0].raw.get(AUTHOR_HOLD))
            self.assertTrue(result.excluded_evidence[1].raw.get(AUTHOR_HOLD))
            result.deep_checkpoint_support_signature='test-support-signature'
            store.save_synthesized_checkpoint(item, result)
            stored=store.load_candidate_snapshots([item.key])[0]
            self.assertEqual({e.fingerprint for e in stored.input_evidence}, {e.fingerprint for e in origins})

    async def test_only_identity_holds_can_return_to_review_on_later_lookup(self):
        a,b,c=origin(1),origin(2),origin(3)
        value=candidate([a,b]);value.excluded_evidence=[c]
        gate=PaperAuthorGate(transport=httpx.MockTransport(lambda r:httpx.Response(200,text=page(a)) if r.url.path.endswith('00001') else httpx.Response(404)))
        await gate.check([a,b],time.monotonic()+5)
        gate.project(value)
        self.assertEqual([e.fingerprint for e in value.evidence],[a.fingerprint])
        new=PaperAuthorGate(transport=httpx.MockTransport(lambda r:httpx.Response(200,text=page(a if r.url.path.endswith('00001') else b))))
        await new.check(new.review_inputs(value),time.monotonic()+5)
        new.project(value)
        self.assertEqual([e.fingerprint for e in value.evidence],[a.fingerprint,b.fingerprint])
        self.assertEqual([e.fingerprint for e in value.excluded_evidence],[c.fingerprint])
        self.assertEqual(new.requests,2)

    async def test_strict_production_flow_preserves_unknown_pending_and_delivers_healthy_result(self):
        verified, pending = origin(1), origin(2)
        verified.authors = ["Alice Chen", "Bob Lee"]
        helper = fixture.V0DeliveryTests()
        helper.store = ParadigmStore(Path(self.enterContext(tempfile.TemporaryDirectory()))/'state.db')
        process=helper.process(batch([verified, pending]), accepted=True)
        process.delivery_contract_version=5
        process.paper_author_gate=PaperAuthorGate(helper.store.campaigns, transport=httpx.MockTransport(lambda r:
            httpx.Response(200,text=partial_page(verified, "NVIDIA")) if r.url.path.endswith('00001') else httpx.Response(404)))
        process.analyzer.run=AsyncMock(wraps=process.analyzer.run)
        with patch.object(config,'PARADIGM_RESEARCH_FOCUS_ENABLED',False):
            result=await process.run(reference_time=NOW)
        self.assertTrue(result['delivery_ready'])
        self.assertEqual(result['research_scope_origin_count'],1)
        self.assertEqual(result['analysis_count'],1)
        audit = result["origin_selection"]["paper_author_selection"]
        self.assertEqual(audit["verified_by_basis"], {KNOWN_TEAM_MEMBER: 1})
        self.assertEqual([e.fingerprint for call in process.analyzer.run.await_args_list for e in call.args[0]], [verified.fingerprint])
        self.assertIn(pending.fingerprint, {e.fingerprint for e in helper.store.load_pending_origins()})
        self.assertEqual(len(process.pending_delivery),1)
