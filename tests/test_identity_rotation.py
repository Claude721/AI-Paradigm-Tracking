"""Actual first visits after cache filtering, including weak and unhinted leads."""
from collections import Counter
from datetime import timedelta
import time
import unittest

import httpx

from paradigms.paper_author_gate import PaperAuthorGate
from paradigms.research_agenda import Agenda, _identity_leads
from paradigms.research_focus import assess, probe
from runtime_clock import research_window
from tests.test_agenda_replay import NOW
from tests.test_v0_delivery import origin


class IdentityRotation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(research_window(NOW, lookback_days=7))
        self.options = dict(reference_time=NOW, days=90, ordinary_days=7, include_recent_arxiv_revisions=True)
        self.hot = [origin(n) for n in range(100)]
        for item in self.hot:
            item.raw["event_recall_key"] = "review"
        self.cold = [origin(n) for n in range(100, 160)]
        for index, item in enumerate(self.cold):
            if index % 3 == 0:
                item.published_at = (NOW - timedelta(days=1)).isoformat()
            elif index % 3 == 1:
                item.raw["updated_at"] = (NOW - timedelta(days=1)).isoformat()
            if index < 30:
                item.raw["arxiv_comment"] = "Accepted as oral presentation"
            elif index < 45:
                item.summary = "Success rates were 81% on familiar objects and 51% on unseen objects."

    def test_post_cache_rotation_preserves_guarantees_and_unhinted_visits(self):
        traces = []
        for records in [self.hot + self.cold, list(reversed(self.hot + self.cold))]:
            agenda = Agenda(records, options=self.options)
            # A bolus of local hits already consumed the nominal rotation.
            pending = self.hot + sorted(self.cold, key=lambda x: agenda.ordinal[x.fingerprint])
            plan = agenda.identity_plan(pending)
            turns = [i for i in plan if i in self.cold]
            self.assertEqual(Counter(agenda.rows[i.fingerprint]["identity_rotation"] for i in turns),
                             {"current": 4, "revision": 4, "backfill": 4})
            self.assertEqual(agenda.budget["identity_rotation_extra"], 12)
            self.assertEqual(len(set(i.fingerprint for i in plan)), 112)
            self.assertTrue(all(i in plan for i in self.hot))
            self.assertTrue(all(i in plan[:48] for i in turns))
            self.assertEqual(sum(not list(_identity_leads(i)) for i in turns), 3)
            for item in turns:
                self.assertEqual(assess(probe(item))["decision"], "watch")
                agenda.visited[item.fingerprint, agenda.rows[item.fingerprint]["revision"]] = NOW.isoformat()
            traces.append([i.fingerprint for i in turns])
            self.assertFalse(set(traces[-1]).intersection(i.fingerprint for i in agenda.identity_plan(pending)))
        self.assertEqual(*traces)

    async def test_explicit_cap_and_spare_capacity(self):
        agenda = Agenda(self.cold, options=self.options)
        self.assertEqual(len(agenda.identity_plan(self.cold)), 48)
        self.assertEqual(agenda.budget["identity_rotation_extra"], 0)
        self.assertEqual(len(agenda.identity_plan(self.cold[:4])), 4)
        items = self.hot + self.cold
        gate = PaperAuthorGate(request_limit=4, transport=httpx.MockTransport(lambda req: httpx.Response(404)))
        agenda = Agenda(items, options=self.options)
        await gate.check(agenda.rank(items), time.monotonic()+10, identity_plan=agenda.identity_plan,
                         supplement_plan=agenda.supplement_plan)
        self.assertEqual(gate.requests, 4)
        self.assertFalse(any(gate.admits(item) for item in items))

    def test_unconfirmed_or_single_condition_is_not_a_lead(self):
        item = origin(88)
        item.raw["arxiv_comment"] = "Submitted for an oral presentation, decision pending"
        item.summary = "We report 79% on unseen samples, with 90% confidence."
        self.assertEqual(list(_identity_leads(item)), [])
