"""Held-out work labels, discovery metadata, and bounded free topic queries."""
import copy
from datetime import timedelta
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx
import config
from database.paradigm_store import ParadigmStore
from database.research_campaign import paper_history
from paradigms.paper_author_gate import PaperAuthorGate
from paradigms.paper_history import investigate, phrases
from paradigms.research_agenda import Agenda
from paradigms.research_focus import _investigations, assess, probe, receipt_current
from runtime_clock import research_window
from scripts.selection_benchmark import blind_sample, evaluate, validate
from sources.direction_signal_source import DirectionSignalClient, context_for_report
from tests.test_direction_signals import NOW, atom, feed, jobs, registry
from tests.test_paper_author_gate import graph_peer
from tests.test_research_focus import focus_process
from tests.test_v0_delivery import origin


TERM = "recursive token routing"


def example(n, *, age=1, author="Alice Chen", verified=True, term=TERM):
    value = origin(n)
    value.authors = [author, "Ryan Jones"]
    value.title = f"Study {n}: {term} for inference"
    value.summary = f"The proposed {term} changes the token stream."
    value.published_at = (NOW - timedelta(days=age)).isoformat()
    value.raw.update(frontier_domains=["sample_domain"], arxiv_id=f"2610.{n:05d}v1")
    value.identifiers["arxiv"] = f"2610.{n:05d}"
    if verified:
        value = graph_peer(value)
        value.identifiers["openalex"] = f"https://openalex.org/W{n}"
        if author != "Alice Chen":
            value.raw["author_openalex_map"][author] = f"https://openalex.org/A{100+n}"
    return value


def cohort():
    return [example(1), example(2, author="Bob Li"), example(3, verified=False)]


class DiscoveryHistory(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(research_window(NOW, lookback_days=7))
        self.store = ParadigmStore(Path(self.enterContext(tempfile.TemporaryDirectory())) / "state.db")
        self.options = dict(reference_time=NOW, days=30, ordinary_days=7, include_recent_arxiv_revisions=True)

    def seal(self, key, items, *, age=1, status="delivered", updated=None):
        stamp = (NOW - timedelta(days=age)).isoformat()
        with self.store._connect() as db:
            db.execute("""INSERT INTO research_campaigns
                (campaign_id,reference_time,ordinary_days,high_signal_days,bootstrap,seeds_json,status,
                 discovery_json,created_at,updated_at) VALUES (?,?,7,30,0,'[]',?,?,?,?)""",
                (key, stamp, status, json.dumps({"origins":[item.to_dict() for item in items]}), stamp, updated or stamp))

    async def agenda(self, records):
        agenda = Agenda(records, options=self.options, store=self.store)
        gate = PaperAuthorGate(request_limit=0)
        await gate.check(agenda.rank(records), time.monotonic()+10)
        agenda.record_identities(gate)
        return agenda

    async def test_unselected_history_deduplicates_and_only_investigates(self):
        earlier = example(8, age=9)
        self.seal("first", [earlier], age=5)
        self.seal("repeat", [earlier], age=3)
        self.seal("late", [example(10, age=4)], updated=NOW.isoformat())
        self.seal("unfinished", [example(11, age=5)], status="researching")
        self.seal("future", [example(12, age=6)], age=-1, updated=(NOW - timedelta(seconds=1)).isoformat())
        a, b, missing = cohort()
        data = await self.agenda([a, b, missing])
        self.assertEqual(data.cohorts["terms"], {TERM: {"recent": 3, "previous": 1}})
        self.assertEqual(data.cohorts["investigation_topics"], [TERM])
        row = data.rows[a.fingerprint]
        self.assertEqual(row["prior_works"], ["arxiv:2610.00008"])
        self.assertEqual(row["prior_evidence"]["same_author_works"], 1)
        self.assertEqual(row["prior_evidence"]["same_pair_works"], 1)
        self.assertEqual(row["team_basis"], "same_term_prior_works")
        self.assertEqual(row["prior_direction_counts"], {})
        self.assertEqual(data.rows[b.fingerprint]["prior_work_count"], 0)
        gap = data.rows[missing.fingerprint]
        self.assertIn("prior_roster_lead", gap["reasons"])
        self.assertNotIn("team_basis", gap)
        self.assertEqual(assess(probe(a))["decision"], "watch")
        self.assertFalse(a.raw.get("research_focus"))
        self.assertEqual((await self.agenda([earlier])).rows[earlier.fingerprint]["prior_work_count"], 0)
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM work_reviews").fetchone()[0], 0)
            cached = db.execute("SELECT result_json FROM research_stage_cache WHERE stage LIKE 'paper-history-%'").fetchall()
            self.assertEqual(len(cached), 2)
            self.assertNotIn(earlier.summary, str(cached))
            self.assertNotIn(earlier.authors[0], str(cached))
            db.execute("PRAGMA query_only=ON")
            memo = {}
            self.assertEqual(len(paper_history(db, NOW, registry(), memo=memo)), 1)
            self.assertEqual(len(memo), 2)

    async def test_withdrawal_mirror_and_ambiguous_graph_are_not_continuity(self):
        previous = example(8, age=9)
        copy_title = example(1)
        copy_title.title = previous.title
        self.seal("good", [previous], age=4)
        self.assertEqual((await self.agenda([copy_title])).rows[copy_title.fingerprint]["prior_work_count"], 0)
        previous.raw["author_affiliations"] = {}
        self.seal("withdrawn", [previous], age=3)
        first = example(1)
        self.assertEqual((await self.agenda([first])).rows[first.fingerprint]["prior_work_count"], 0)
        old = example(7, age=10)
        conflict = copy.deepcopy(old)
        conflict.raw["author_openalex_map"][old.authors[0]] = "https://openalex.org/A99"
        self.seal("conflict", [old, conflict])
        self.assertEqual((await self.agenda([first])).rows[first.fingerprint]["prior_work_count"], 0)

    async def test_different_collaborators_do_not_make_one_repeating_team(self):
        first, second = example(4, age=20), example(5, age=12, author="Bob Li")
        self.seal("prior", [first, second])
        current = example(6)
        current.authors.insert(1, "Bob Li")
        current.raw["author_openalex_map"]["Bob Li"] = second.raw["author_openalex_map"]["Bob Li"]
        current.raw["author_affiliations"]["Bob Li"] = ["NVIDIA"]
        row = (await self.agenda([current])).rows[current.fingerprint]
        self.assertEqual(row["team_basis"], "same_domain_prior_works")
        self.assertEqual(row["prior_work_count"], 2)
        self.assertEqual(row["prior_evidence"]["same_author_works"], 1)
        self.assertEqual(row["prior_evidence"]["same_pair_works"], 1)

    async def test_cache_isolation_replacement_and_replay_order(self):
        older = example(4, age=12)
        self.seal("one", [older])
        a = await self.agenda(cohort())
        b = await self.agenda(list(reversed(cohort())))
        self.assertEqual(a.cohorts, b.cohorts)
        self.assertEqual(a.rows, b.rows)
        changed = registry()
        changed["specialized_topics"][0]["media_terms"] = [TERM]
        updated = self.store.paper_history(NOW, changed)
        self.assertIn("direction:diffusion_language", updated["arxiv:2610.00004"]["team"]["domains"])
        self.assertNotIn("direction:diffusion_language", a.past["arxiv:2610.00004"]["team"]["domains"])
        replacement = example(4, age=12, verified=False)
        replacement.authors[-1] = "Another Person"
        self.seal("two", [replacement], age=0.5)
        self.assertNotIn("team", self.store.paper_history(NOW, registry())["arxiv:2610.00004"])

    async def test_repeat_term_needs_distinct_works_and_current_verified_recipients(self):
        a, b, c = cohort()
        for rows in ([a, b, copy.deepcopy(a)], [a, b, example(4, age=-1)], [a, b, example(5, age=7)],
                     [a, c, example(6)], [example(n, author=str(n)+" Lee", term="foundation models") for n in range(3)]):
            self.assertFalse(investigate(rows, {}, NOW, 7, registry())[2]["terms"])
        self.assertNotIn(TERM, phrases("Recursive, token routing", TERM))
        self.assertNotIn(TERM, phrases(TERM, "recursive token. Routing"))
        self.assertIn(TERM, phrases("Recursive-token routing", TERM))
        data = await self.agenda([c, a, example(5, author="Bob Li", verified=False)])
        self.assertIn(TERM, data.cohorts["terms"])
        self.assertFalse(data.cohorts["investigation_topics"])
        self.assertEqual(data.investigation_tier(a), 2)

    def client(self, *, media=True, hiring=True):
        calls = []
        def handler(request):
            calls.append(request)
            host = request.url.host
            if host == "export.arxiv.org":
                return httpx.Response(200, text=atom())
            if host == "boards-api.greenhouse.io":
                board = jobs()
                if hiring:
                    board["jobs"][0]["title"] = "Research Scientist " + TERM
                return httpx.Response(200, json=board)
            title = (TERM if media else "unrelated hardware") + " startup raises $1M"
            return httpx.Response(200, text=feed(title, url=f"https://{host}/funding"))
        factory = lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)
        return DirectionSignalClient(client_factory=factory, registry=registry()), calls

    async def test_no_model_admission_from_terms_or_one_dimension_and_shared_provider_bound(self):
        self.enterContext(patch.object(config, "PARADIGM_DIRECTION_SIGNALS_ENABLED", True))
        self.enterContext(patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", True))
        self.enterContext(patch.object(config, "PARADIGM_RESEARCH_ORIGIN_LIMIT", 1))
        for media, hiring in [(False, False), (True, False), (True, True)]:
            items = cohort()
            process = focus_process()
            process.paper_author_gate = PaperAuthorGate(request_limit=0)
            client, calls = self.client(media=media, hiring=hiring)
            process.enricher.direction_signals = client
            process.enricher.preflight_community = AsyncMock()
            stats = {}
            selected = await process._select_origin_scope(items, time.monotonic()+10, stats)
            self.assertEqual(stats["work_census"]["sampled_paper_terms"]["investigation_topics"], [TERM])
            self.assertEqual(process.enricher.preflight_community.await_count, 1)
            self.assertEqual(sum(r.url.host == "export.arxiv.org" for r in calls), int(media or hiring))
            self.assertNotIn("research_focus", items[-1].raw)
            if media and hiring:
                # The two verified papers have no recognized institution or
                # prior team record. The same cross-checked direction is
                # sufficient to investigate both beyond the single base slot.
                self.assertEqual({p.fingerprint for p in selected}, {p.fingerprint for p in items[:2]})
                self.assertEqual({process._review_rows[p.fingerprint]["research_lane"]
                                  for p in selected}, {"direction"})
                prompt = process.analyzer.prefetch_origin_eligibility.call_args.args[0]
                self.assertEqual({x.fingerprint for x in prompt}, {x.fingerprint for x in items[:2]})
                for item in items[:2]:
                    basis, = item.raw["research_focus"]["basis"]
                    self.assertEqual(basis["kind"], "direction_resource_activity")
                    self.assertEqual(basis["dimensions"], ["media", "jobs"])
                    self.assertTrue(receipt_current(item))
                    item.raw["arxiv_id"] = item.identifiers["arxiv"] + "v2"
                    self.assertFalse(receipt_current(item))
            else:
                process.analyzer.prefetch_origin_eligibility.assert_not_awaited()
                if not media:
                    self.assertIn("not_executed_no_resource_match", items[0].raw["research_focus"]["preflight_status"].values())

    async def test_session_binding_is_versioned_and_cannot_lend_report_urls(self):
        items = cohort()
        sample = (await self.agenda(items)).cohorts
        client, _ = self.client()
        candidate = probe(items[0])
        candidates = [candidate, probe(items[1])]
        extra = _investigations(candidates, sample, registry())
        await client.attach(candidates, investigations=extra)
        self.assertEqual(assess(candidate, investigations=extra)["decision"], "research")
        self.assertFalse(context_for_report(candidate))
        self.assertEqual(assess(candidate)["decision"], "watch")
        for key, value in [("arxiv_id", "2610.00001v2"), ("title", "Changed: "+TERM), ("source_revision", "other")]:
            changed = copy.deepcopy(candidate)
            if key == "arxiv_id":
                changed.evidence[0].raw[key] = value
            else:
                setattr(changed.evidence[0], key, value)
            self.assertEqual(assess(changed, investigations=extra)["decision"], "watch")
        with research_window(NOW + timedelta(days=1)):
            self.assertFalse(_investigations(candidates, sample, registry()))
            self.assertEqual(assess(candidate, investigations=extra)["decision"], "watch")


class BlindBenchmark(unittest.TestCase):
    def test_blind_sample_uses_distinct_works_and_no_decision_or_identity_fields(self):
        rows = cohort()
        rows[0].raw["research_focus"] = {"decision":"research"}
        panel = blind_sample([*rows, rows[0]], NOW.isoformat(), 10)
        self.assertEqual(panel, blind_sample(reversed(rows), NOW.isoformat(), 10))
        self.assertEqual(len(panel["cases"]), 3)
        self.assertNotIn("research_focus", json.dumps(panel))
        self.assertNotIn("Alice Chen", json.dumps(panel))
        with self.assertRaises(ValueError):
            validate(panel)
        for case in panel["cases"]:
            case.update(label="read", reason="test")
        panel["cases"].append(panel["cases"][0])
        with self.assertRaises(ValueError):
            validate(panel)

    def test_unknown_drift_alias_and_ambiguous_inputs_do_not_inflate_metrics(self):
        labels = ["read", "skip", "read", "uncertain", "read", "read", "read", "read"]
        panel = {"reference_time":NOW.isoformat(), "cases":[
            dict(work_id=str(n), label=label, reason="test", revision="a") for n,label in enumerate(labels)]}
        rows = [dict(work_id=str(n), stage=stage, revision="b" if n == 4 else "a")
                for n,stage in enumerate(["positive_prompt","comparison_probe","identity_unresolved",
                    "positive_prompt","positive_prompt","alias","no_local_signal"])]
        rows.append(rows[-1])
        result = evaluate(panel, rows)
        self.assertEqual(result["counts"]["excluded"], 5)
        self.assertEqual(result["prompt_precision"], 0.5)
        self.assertEqual(result["prompt_recall"], 0.5)
        self.assertEqual(result["by_label"]["read"]["version_changed"], 1)
        self.assertIsNone(evaluate(panel, [])["prompt_precision"])

    def test_unchanged_text_with_different_edition_does_not_reuse_labels(self):
        item = example(1)
        sample = blind_sample([item], NOW.isoformat(), 1)
        sample["cases"][0].update(label="read", reason="original")
        item.raw["arxiv_id"] = "2610.00001v2"
        observed = blind_sample([item], NOW.isoformat(), 1)["cases"][0]
        observed["stage"] = "positive_prompt"
        self.assertEqual(evaluate(sample, [observed])["by_label"]["read"], {"version_changed":1})
