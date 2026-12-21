"""Work-linked public metadata only. No live requests and no inferred adoption."""
import asyncio
import copy
import json
import time
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import config

from database.origin_state import source_signature
from paradigms.enrichment import EvidenceEnricher
from paradigms.evidence_validation import certify_synthesis_discussion
from paradigms.models import TechnicalEvidence, EvidenceType, scrub_ephemeral_evidence
from paradigms.momentum import momentum_assessment
from paradigms.propagation import certify_diffusion, verified_diffusion
from paradigms.research_agenda import Agenda
from paradigms.research_focus import assess, assess_candidates, probe
from paradigms.search_receipts import search_signature
from runtime_clock import research_window
from scripts.replay_agenda import archived_github
from sources.hn_paper_source import PaperStories, index_url, STORY
from sources.work_evidence_cache import CHECKPOINT, work_probe
from tests.test_propagation_policy import route, NOW
from tests import test_v0_delivery as fixture


def submission(n, work=1, *, actor=None):
    url = f"https://arxiv.org/abs/2609.{work:05d}"
    stamp = int((NOW - timedelta(hours=1)).timestamp())
    author = actor or "poster" + str(n)
    return (dict(objectID=str(n), _tags=["story"], created_at_i=stamp, url=url, author=author,
                 title="private index heading", points=1000, num_comments=900),
            dict(id=n, type="story", time=stamp, url=url, by=author,
                 title="unrelated short headline", score=1000, descendants=900))


def client(pairs, *, fail=False):
    calls = []
    items = {STORY.format(h["objectID"]): item for h, item in pairs}
    def respond(request):
        address = str(request.url)
        calls.append(address)
        if address == index_url():
            if fail:
                return httpx.Response(429)
            return httpx.Response(200, json={"hits": [h for h, _ in pairs], "exhaustiveNbHits": False})
        response = items[address]
        return httpx.Response(503) if response is None else httpx.Response(200, json=response)
    return PaperStories(transport=httpx.MockTransport(respond)), calls


class NativeStories(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(research_window(NOW, lookback_days=7))

    async def test_one_request_per_window_and_only_matching_items_once(self):
        stories, calls = client([submission(1), submission(2, 2), submission(3, 3)])
        a, b = route(1), route(2)
        for group in ([a], [a, b], [b, a]):
            stats = await stories.collect(group, time.monotonic()+5)
        self.assertEqual(calls, [index_url(), STORY.format(1), STORY.format(2)])
        self.assertEqual(stats["index_incomplete"], 1)
        self.assertEqual(stats["verified"], 2)
        for item in (a,b):
            stories.attach(item)
            stories.attach(item)
            self.assertEqual(len(item.evidence), 2)
            share = item.evidence[-1]
            self.assertEqual(assess(item)["decision"], "watch")
            self.assertTrue(verified_diffusion(item, share))
            self.assertEqual(share.metrics, {})
            self.assertFalse(certify_synthesis_discussion(item, share))
            scrub_ephemeral_evidence(share)
            self.assertTrue(verified_diffusion(item, share))
            for private in ("poster", "unrelated short", "private index", "referenced_url"):
                self.assertNotIn(private, json.dumps(share.to_dict()))
        self.assertFalse(verified_diffusion(b, a.evidence[-1]))
        with research_window(NOW+timedelta(days=1)):
            fresh = route(1)
            stories.attach(fresh)
            self.assertEqual(len(fresh.evidence), 1)
            await stories.collect([fresh], time.monotonic()+5)
            self.assertEqual(len(calls), 5)

    async def test_early_locator_rotates_a_byline_only_without_promoting_work(self):
        options = dict(reference_time=NOW, days=30, ordinary_days=7, include_recent_arxiv_revisions=True)
        papers = [route(i).evidence[0] for i in range(1, 81)]
        original = Agenda(papers, options=options)
        old_plan = original.identity_plan(papers)
        other = next(i for i in papers if i not in old_plan)
        stories, calls = client([submission(10, int(other.identifiers["arxiv"].split(".")[1]))])
        new = Agenda(papers, options=options)
        await new.prepare_paper_links(stories, time.monotonic()+5)
        plan = new.identity_plan(papers)
        self.assertEqual(len(plan), len(old_plan))
        self.assertIn(other, plan)
        self.assertIn("paper_link", new.rows[other.fingerprint]["identity_hints"])
        self.assertEqual(new.investigation_tier(other), original.investigation_tier(other))
        self.assertEqual(new.rows[other.fingerprint]["outcome"], "identity_wait")
        self.assertEqual(calls, [index_url()])
        await stories.collect([route(999)], time.monotonic()+5)
        self.assertEqual(calls, [index_url()])
        self.assertFalse(new.signals(other))

    async def test_no_request_after_deadline_and_no_negative_search_on_failure(self):
        stories, calls = client([], fail=True)
        self.assertEqual(await stories.index_works(time.monotonic()-1), set())
        self.assertFalse(calls)
        self.assertEqual(await stories.index_works(time.monotonic()+2), set())
        status = await stories.collect([route()], time.monotonic()+2)
        self.assertEqual(status["index_failed"], 1)
        self.assertNotIn("verified", status)
        self.assertEqual(calls, [index_url()])

    async def test_no_borrowed_author_vote_title_or_work(self):
        pairs = [submission(i) for i in range(1, 12)]
        for i, mutation in enumerate([{"dead":True}, {"type":"comment"}, {"time":1}, {"id":True},
                                     {"by":"another"}, {"url":"https://arxiv.org/abs/2609.00002"},
                                     {"title":"Different work 2609.00002"}]):
            pairs[i][1].update(mutation)
        pairs[7] = (pairs[7][0], None)
        pairs[8] = submission(9, actor="Unknown Researcher 1")
        pairs[9][0]["created_at_i"] = int(NOW.timestamp()+1)
        pairs[10][0]["url"] += "?redirect=https://example.test"
        stories, calls = client(pairs)
        value = route(1)
        stats = await stories.collect([value], time.monotonic()+5)
        self.assertEqual(stats["not_confirmed"], 7)
        self.assertEqual(stats["item_failed"], 1)
        self.assertEqual(len(calls), 10)
        stories.attach(value)
        self.assertEqual(len(value.evidence), 1)

    async def test_scope_limits_and_source_conflicts(self):
        pairs = [submission(i) for i in range(1, 30)]
        pairs.append(submission(1, 2))
        stories, calls = client(pairs)
        value = route(1)
        conflict = route(1)
        conflict.evidence[0].identifiers["doi"] = "10.48550/arXiv.2609.00002"
        self.assertFalse(await stories.collect([conflict], time.monotonic()+5))
        stats = await stories.collect([value], time.monotonic()+5)
        self.assertEqual(stats["conflicts"], 1)
        self.assertEqual(stats["limit_reached"], 1)
        self.assertNotIn(STORY.format(1), calls)
        self.assertEqual(len(calls), 17)
        stories.attach(conflict)
        self.assertEqual(len(conflict.evidence), 1)
        excluded = route(1)
        stories.attach(excluded)
        excluded.excluded_evidence.extend(excluded.evidence[1:])
        excluded.evidence[:] = excluded.evidence[:1]
        stories.attach(excluded)
        self.assertEqual(len(excluded.evidence), 1)

    async def test_shared_posts_reach_unscheduled_papers_without_buying_search(self):
        self.enterContext(patch.object(config, "PARADIGM_DIRECTION_SIGNALS_ENABLED", False))
        for same_actor in (False, True):
            stories, calls = client([submission(1), submission(2, actor="poster1" if same_actor else None)])
            value, other = route(1), route(2)
            visited = []
            async def preflight(candidate, deadline):
                visited.append(candidate.key)
            stats = {}
            result = await assess_candidates([value, other], [], stats=stats, analyzer=object(),
                enricher=SimpleNamespace(paper_stories=stories, preflight_community=preflight,
                                         _attach_support=lambda *_:None),
                deadline=time.monotonic()+5, query_keys={other.evidence[0].fingerprint})
            self.assertEqual(visited, [other.key])
            self.assertEqual(result, ["watch" if same_actor else "research", "watch"])
            self.assertEqual(stats["hn_paper_links"]["item_requests"], 2)
            self.assertEqual(stats["hn_paper_links"]["attached"], 2)
            self.assertEqual(momentum_assessment(value)["counts"]["external_action"], 0)
            self.assertEqual(value.evidence[0].raw["research_focus"]["preflight_status"]
                             ["community_preflight"], "not_executed")

    async def test_cold_deep_resume_and_existing_index_share_one_native_read(self):
        stories, calls = client([submission(19)])
        value = route(1)
        value.evidence.append(TechnicalEvidence(
            source="tavily-web", evidence_type=EvidenceType.COMMUNITY_DISCUSSION,
            title="Index only", url="https://news.ycombinator.com/item?id=19",
            summary="", raw={"indexed_discovery_only": True}))
        enricher = EvidenceEnricher()
        enricher.work_evidence = SimpleNamespace(attach=AsyncMock())
        enricher.paper_stories = stories
        await enricher.preflight_community(value)
        await enricher.preflight_community(value)
        self.assertEqual(calls, [index_url(), STORY.format(19)])
        self.assertEqual(len(value.evidence), 2)
        self.assertEqual(value.evidence[-1].source, "hackernews")
        self.assertTrue(verified_diffusion(value, value.evidence[-1]))
        self.assertEqual(assess(value)["decision"], "watch")

    async def test_duplicate_title_search_is_not_an_extra_actor_or_lost_counters(self):
        stories, calls = client([submission(42)])
        value = route(1)
        await stories.collect([value], time.monotonic()+5)
        existing = TechnicalEvidence(
            source="hackernews", evidence_type=EvidenceType.COMMUNITY_DISCUSSION,
            url="https://news.ycombinator.com/item?id=42", title=value.evidence[0].title,
            summary="", published_at=(NOW-timedelta(hours=1)).isoformat(),
            authors=["poster42"], metrics={"score": 4})
        value.evidence.append(existing)
        stories.attach(value)
        certify_diffusion(value)
        self.assertEqual(len(value.evidence), 2)
        self.assertEqual(assess(value)["decision"], "watch")
        self.assertEqual(existing.metrics, {"score": 4})
        self.assertTrue(verified_diffusion(value, existing))

    async def test_failed_and_interrupted_index_do_not_close_other_sources(self):
        stories, calls = client([], fail=True)
        stats = await stories.collect([route()], time.monotonic()+5)
        self.assertEqual(stats["index_failed"], 1)
        await stories.collect([route()], time.monotonic()+5)
        self.assertEqual(len(calls), 1)
        async def stall(_):
            await asyncio.Event().wait()
        stories = PaperStories(transport=httpx.MockTransport(stall))
        stats = await stories.collect([route()], time.monotonic()+.02)
        self.assertEqual(stats["deadline"], 1)


class CrossWindowLinks(unittest.IsolatedAsyncioTestCase):
    process = fixture.V0DeliveryTests.process

    def setUp(self):
        fixture.V0DeliveryTests.setUp(self)
        self.enterContext(research_window(NOW, lookback_days=7))
        self.enterContext(patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", True))
        self.enterContext(patch.object(config, "PARADIGM_DIRECTION_SIGNALS_ENABLED", False))
        self.enterContext(patch.object(config, "PARADIGM_RESEARCH_REFRESH_LIMIT", 0))

    def test_old_unread_work_shares_rotation_without_changing_its_date_or_judgment(self):
        items = [route(n, age=70).evidence[0] for n in range(1, 8)]
        saved = self.store.observe_origins(items)[0]
        opts = dict(reference_time=NOW, days=30, ordinary_days=7)
        self.store.checkpoint_work_reviews("prior", NOW-timedelta(days=21), Agenda(saved, options=opts).rows)
        args = dict(reference_time=NOW, window_days=7)
        initial = self.store.revisit_origins(set(), 3, **args)
        missing = next(i for i in saved if i.fingerprint not in {x.fingerprint for x in initial})
        args["work_hints"] = {"arxiv:" + missing.identifiers["arxiv"]}
        rotated = self.store.revisit_origins(set(), 3, **args)
        self.assertEqual(len(rotated), 3)
        self.assertEqual(rotated[0].fingerprint, missing.fingerprint)
        self.assertEqual(rotated[0].published_at, missing.published_at)
        self.assertNotIn("event_recall_key", rotated[0].raw)
        self.assertEqual(assess(probe(rotated[0]))["decision"], "watch")
        self.store.mark_evidence([missing], analyzed=True)
        self.assertNotIn(missing.fingerprint, {i.fingerprint for i in self.store.revisit_origins(set(), 3, **args)})

    async def test_unlisted_route_wakes_only_on_new_verified_posts_and_does_not_rebuy_them(self):
        for n in range(1, 5):
            value = route(n)
            value.evidence = self.store.observe_origins(value.evidence)[0]
            self.store.mark_evidence(value.evidence, analyzed=True)
            value.status = "observe"
            if n == 1:
                value.evidence.append(TechnicalEvidence(source="tavily-web",
                    evidence_type=EvidenceType.COMMUNITY_DISCUSSION, title="Locator",
                    url="https://news.ycombinator.com/item?id=101", raw={"indexed_discovery_only": True}))
            self.store.save_candidates([value])
        bad = submission(102, 2)
        bad[1]["deleted"] = True
        stories, calls = client([submission(101), bad, submission(103, 3, actor="Unknown Researcher 3"),
                                 submission(104, 99)])
        process = self.process(fixture.batch([]))
        process.delivery_contract_version = 5
        actual = process.enricher
        actual.paper_stories = stories
        actual.refresh = EvidenceEnricher.refresh.__get__(actual)
        actual.preflight_community = EvidenceEnricher.preflight_community.__get__(actual)
        actual.work_evidence = SimpleNamespace(attach=AsyncMock())
        actual.secondary_pages = SimpleNamespace(read=AsyncMock())
        process.synthesizer.run = AsyncMock()
        result = await process.run(reference_time=NOW)
        self.assertEqual(result["history_recall"]["event_recalled_routes"], 1)
        self.assertEqual(result["history_recall"]["background_selected"], 0)
        self.assertEqual(result["refresh_analysis_count"], 1)
        self.assertEqual(calls.count(index_url()), 1)
        self.assertEqual(calls.count(STORY.format(101)), 1)
        self.assertNotIn(STORY.format(104), calls)
        process.synthesizer.run.assert_not_awaited()
        self.assertFalse(process.pending_delivery)
        refreshed = self.store.load_candidate_snapshots(["route-1"])[0]
        self.assertTrue(verified_diffusion(refreshed, refreshed.evidence[-1]))
        self.assertNotIn(STORY.format(103), calls)
        restarted, reads = client([submission(101)])
        keys, status = await restarted.recall_history([refreshed], time.monotonic()+1)
        self.assertFalse(keys)
        self.assertEqual(reads, [index_url()])

    async def test_history_index_cannot_buy_identity_or_bypass_an_unconfirmed_byline(self):
        from paradigms.paper_author_gate import PaperAuthorGate
        stories, calls = client([submission(101)])
        gate = PaperAuthorGate(transport=httpx.MockTransport(lambda req: self.fail("byline request")))
        keys, status = await stories.recall_history([route(1)], time.monotonic()+2, gate=gate)
        self.assertFalse(keys)
        self.assertEqual(calls, [index_url()])
        self.assertEqual(gate.requests, 0)
        self.assertNotIn("item_requests", status)


def reciprocal_pair():
    value = route(1, age=1)
    paper = value.evidence[0]
    paper.title = "NewTrack: Learning Latent Plans from Observations"
    url = "https://github.com/ExampleLab/NewTrack"
    paper.raw.update(arxiv_id="2609.00001v1", arxiv_comment="10 pages. Code: " + url)
    stamp = (NOW - timedelta(days=1)).isoformat()
    repo = TechnicalEvidence(source="github", evidence_type=EvidenceType.IMPLEMENTATION,
        title="ExampleLab/NewTrack", url=url, summary="Code for " + paper.title, authors=["ExampleLab"],
        identifiers={"github":"ExampleLab/NewTrack"}, metrics={"stars":57,"forks":3}, published_at=stamp,
        raw={"created_at":stamp,"updated_at":stamp,"relationship":"name_and_mechanism_match",
             "independence":"unverified"})
    value.evidence.append(repo)
    return value


class ProjectInterest(unittest.TestCase):
    def setUp(self):
        self.enterContext(research_window(NOW, lookback_days=7))

    def test_linked_counters_are_selection_only(self):
        value = reciprocal_pair()
        before = copy.deepcopy(value.to_dict())
        result = assess(value)
        self.assertEqual([b["kind"] for b in result["basis"]], ["repository_interest"])
        self.assertEqual(result["basis"][0]["association"], "reciprocal_code_reference")
        self.assertEqual(momentum_assessment(value)["records"], [])
        self.assertEqual(before, value.to_dict())
        value.evidence[1].summary = "Release for arXiv:2609.00001"
        self.assertEqual(assess(value)["decision"], "research")

    def test_no_transfer_from_one_way_shared_catalog_wrong_version_or_future(self):
        for change in ("comment", "shared", "index", "name_only", "conflict", "owner", "missing",
                       "edition", "future", "unrelated", "bad_number", "catalog", "unverified"):
            value = reciprocal_pair()
            paper, repo = value.evidence
            if change == "comment": paper.raw["arxiv_comment"] = ""
            if change == "shared": paper.raw["arxiv_comment"] += "; Code: https://github.com/Lab/Other"
            if change == "index": repo.raw["indexed_discovery_only"] = True
            if change == "name_only": repo.summary = "NewTrack"
            if change == "conflict": repo.summary += " 2609.00002"
            if change == "owner": repo.authors = ["Different"]
            if change == "missing": repo.raw.pop("created_at")
            if change == "edition": paper.raw["arxiv_id"] = "2609.00003v3"
            if change == "future": repo.raw["updated_at"] = (NOW+timedelta(minutes=2)).isoformat()
            if change == "unrelated": repo.url = "https://github.com/Other/NewTrack"
            if change == "bad_number": repo.metrics = {"stars": "200"}
            if change == "catalog": repo.summary = "Curated list of papers on " + paper.title
            if change == "unverified": repo.raw["association_status"] = "unverified"
            self.assertEqual(assess(value)["decision"], "watch", change)

    def test_archived_response_needs_clock_revision_signature_and_exact_ids(self):
        paper, repo = reciprocal_pair().evidence
        paper.raw["research_focus"] = dict(source_revision=source_signature(paper),
                                            reference_time=NOW.isoformat(),window_days=7)
        with patch.object(config, "GITHUB_TOKEN", True):
            signature = search_signature(work_probe(paper), "github")
        receipt = dict(status="completed",result_count=1,input_signature=signature,
                       evidence_fingerprints=[repo.fingerprint])
        paper.raw[CHECKPOINT] = dict(version=1,receipts={"github":receipt},evidence=[repo.to_dict()])
        self.assertEqual(archived_github(paper)[0].url, repo.url)
        for change in ({"status":"failed"},{"input_signature":"old"},{"evidence_fingerprints":[]},
                       {"result_count":2}):
            other = copy.deepcopy(paper)
            other.raw[CHECKPOINT]["receipts"]["github"].update(change)
            self.assertIsNone(archived_github(other))
        with research_window(NOW+timedelta(hours=1)):
            self.assertIsNone(archived_github(paper))
        paper.summary += " revised"
        self.assertIsNone(archived_github(paper))
