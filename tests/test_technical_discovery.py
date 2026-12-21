"""Technical discovery under contention, with private work-scoped byline lookup."""
import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import config
from database.paradigm_store import ParadigmStore
from paradigms.analyzer import ParadigmAnalyzer, _bounded_synthesis_evidence, _reading_material
from paradigms.paper_author_gate import PaperAuthorGate
from paradigms.paper_history import byline_index, observed_byline
from paradigms.research_agenda import Agenda
from paradigms.research_focus import assess, eligibility_excerpt, probe, trial_lead
from runtime_clock import research_window
from scripts.replay_agenda import matches_investigation
from tests.test_agenda_budget import comparison
from tests.test_agenda_replay import NOW, mention
from tests.test_paper_history import example
from tests.test_research_focus import focus_process


METHOD = "We introduce a residual controller for updating the latent state."
ABLATION = "In controlled ablations, removing the residual controller reduces accuracy from 83% to 64%."


class TechnicalDiscovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(research_window(NOW, lookback_days=7))
        self.enterContext(patch.object(config, "PARADIGM_DIRECTION_SIGNALS_ENABLED", False))
        self.enterContext(patch.object(config, "PARADIGM_RESEARCH_FOCUS_ENABLED", True))
        self.enterContext(patch.object(config, "PARADIGM_RESEARCH_ORIGIN_LIMIT", 2))
        self.options = dict(reference_time=NOW, days=30, ordinary_days=7)

    async def test_quiet_mechanism_and_attention_share_early_turns_in_both_stages(self):
        trials = [comparison(i, known=False) for i in range(31, 34)]
        for item in trials:
            item.summary = METHOD + " " + ABLATION
        popular = [comparison(i) for i in range(41, 52)]
        support = []
        for n, item in enumerate(popular):
            item.summary = "We study a family of latent controllers."
            item.title = f"Attention under varying network conditions {n}"
            signal = mention(item.title)
            signal.url = f"https://news.ycombinator.com/item?id={700+n}"
            signal.identifiers["arxiv"] = item.identifiers["arxiv"]
            support.append(signal)
        records = popular + trials
        quiet = {x.fingerprint for x in trials}
        runs = []
        for order in (records, list(reversed(records))):
            proc = focus_process()
            proc.paper_author_gate = PaperAuthorGate(request_limit=0)
            proc.enricher.preflight_community = AsyncMock()
            chosen = await proc._select_origin_scope(copy.deepcopy(order), time.monotonic()+8, {},
                                                     supporting=support)
            sent = [i.fingerprint for call in proc.analyzer.prefetch_origin_eligibility.await_args_list
                    for i in call.args[0]]
            selected = [i.fingerprint for i in chosen]
            for sequence in (sent, selected):
                self.assertCountEqual(sequence, [i.fingerprint for i in records])
                self.assertEqual(len(quiet.intersection(sequence[:2])), 1)
            self.assertEqual({proc._review_rows[key]["research_lane"] for key in quiet}, {"comparison"})
            runs.append((sent, selected))
        self.assertEqual(runs[0], runs[1])

    def test_ablation_must_isolate_the_authors_component_and_measured_gain(self):
        item = comparison(31, known=False)
        for trial in [ABLATION, ABLATION.replace("reduces accuracy from 83% to 64%",
                                                 "increases latency from 31ms to 54ms")]:
            item.summary = METHOD + " " + trial
            self.assertEqual(trial_lead(item)["result_quote"], trial)
            focus = assess(probe(item))
            self.assertEqual([r["kind"] for r in focus["basis"]], ["author_reported_trial_lead"])
        for bad in [ABLATION.replace("83%", "40%"), ABLATION.replace("64%", "64ms"),
                    ABLATION.replace("83%", "183%"), ABLATION.replace("removing", "we predict removing"),
                    ABLATION.replace("residual controller", "baseline encoder"),
                    ABLATION.replace("reduces accuracy", "increases accuracy"),
                    "On benchmarks the previous system outperforms our model in accuracy."]:
            item.summary = METHOD + " " + bad
            self.assertFalse(trial_lead(item), bad)
            self.assertEqual(assess(probe(item))["decision"], "watch")

    def test_late_result_visible_in_sub_extraction_and_main_without_new_text(self):
        item = comparison(1)
        for intro, gap in [(0, 150), (89, 38), (89, 400)]:
            item.summary = "We describe the task. " * intro + METHOD + " " + "A technical detail. " * gap + ABLATION
            original = copy.deepcopy(item.to_dict())
            self.assertNotIn(ABLATION, item.summary[:2400])
            excerpt = eligibility_excerpt(item)
            self.assertLessEqual(len(excerpt), 2400)
            self.assertTrue(all(chunk in item.summary for chunk in excerpt.split("\n[…]\n")))
            request = ParadigmAnalyzer().eligibility_prompt([item])
            screening = _reading_material(item.summary, "Body. " * 3000, limit=10000, label="正文", origin=item)
            main = _bounded_synthesis_evidence([item])["records"][0]["summary"]
            for text in (excerpt, request, screening, main):
                self.assertIn(METHOD, text)
                self.assertIn(ABLATION, text)
            self.assertLessEqual(len(screening), 10000)
            self.assertEqual(item.to_dict(), original)

    async def test_direction_trace_keeps_per_author_links_on_unselected_papers(self):
        item = example(22)
        item.raw["author_openalex_map"]["Ryan Jones"] = "https://openalex.org/A87"
        item.raw["author_affiliations"]["Ryan Jones"] = ["NVIDIA Corporation"]
        gate = PaperAuthorGate(request_limit=0)
        await gate.check([item], time.monotonic()+3)
        agenda = Agenda([item], options=self.options)
        agenda.record_identities(gate)
        agenda.finish([item], {}, [], {})
        store = ParadigmStore(Path(self.enterContext(tempfile.TemporaryDirectory())) / "state.db")
        store.checkpoint_work_reviews("unit", NOW, agenda.rows)
        with store._connect() as db:
            row = json.loads(db.execute("SELECT receipt FROM work_reviews WHERE campaign='unit'").fetchone()[0])
        self.assertTrue(matches_investigation(item, row, "recursive-token routing"))
        self.assertTrue(matches_investigation(item, row, "sample_domain"))
        self.assertFalse(matches_investigation(item, row, "NVIDIA Corporation"))
        self.assertEqual(observed_byline(item, row), [
            {"byline_name": "Alice Chen", "affiliations_on_work": ["Example Institute"],
             "author_id": "https://openalex.org/A10"},
            {"byline_name": "Ryan Jones", "affiliations_on_work": ["NVIDIA Corporation"],
             "author_id": "https://openalex.org/A87"}])
        self.assertFalse(observed_byline(item, {**row, "byline_index": None}))
        self.assertNotIn("Alice Chen", str(row["byline_index"]))
        for change in ("order", "update", "edition", "correction"):
            other = copy.deepcopy(item)
            if change == "order": other.authors.reverse()
            if change == "update": other.summary += " New result."
            if change == "edition": other.raw["arxiv_id"] += "2"
            if change == "correction": other.raw["author_affiliations"]["Ryan Jones"] = []
            self.assertEqual(observed_byline(other, row), [])
        item.authors.append("Alice Chen")
        self.assertFalse(byline_index(item, [dict(status="verified", author="Alice Chen",
                                                  institutions=["One University"])]))
