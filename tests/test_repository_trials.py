"""Author-bound public repository evidence is separate from diffusion and SUB quotes."""
import asyncio
import copy
import json
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from database.origin_state import source_signature
from paradigms.analyzer import ParadigmAnalyzer
from paradigms.models import assess_candidate_freshness
from paradigms.research_agenda import OBSERVED_SIGNALS, WORK_SIGNALS
from paradigms.research_focus import assess, probe, receipt_current
from runtime_clock import research_window
from scripts.replay_agenda import archived_trials
from sources.repository_trial_source import (KEY, KIND, LIMIT, RepositoryTrialReader, checked, measured_table, project)
from sources.work_evidence_cache import CHECKPOINT, WorkEvidenceCache
from tests.test_agenda_replay import NOW
from tests.test_public_source_acceptance import essay

REPO = "coauthor/vectorpool"
SHA = "a" * 40
README = """# VectorPool

```python
# This is not a heading.
```

Benchmark results
| Dataset | Method | Peak memory ↓ |
| --- | --- | ---: |
| Long | Reference | 14 GB |
| Short | Reference | 8 GB |
| Long | **VectorPool** | **10 GB** |
"""


def article():
    item = essay()
    item.title = "VectorPool: Compression for sparse memory"
    item.summary = "We developed VectorPool to store directions in a shared buffer. Code: https://github.com/" + REPO
    item.published_at = (NOW - timedelta(days=20)).isoformat()
    return item


def commit(when=NOW, repo=REPO, sha=SHA):
    return {"sha": sha, "url": f"https://api.github.com/repos/{repo}/commits/{sha}",
            "commit": {"committer": {"date": when.isoformat(), "email": "unused@example.org"}}}


class RepositoryTrials(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(research_window(NOW, lookback_days=7))
        self.deadline = time.monotonic()+15
        self.requests = []
        def respond(req):
            self.requests.append(req)
            if req.url.host == "api.github.com":
                return httpx.Response(200, json=[commit()])
            return httpx.Response(200, text=README)
        self.transport = httpx.MockTransport(respond)

    def test_positive_binding_requires_ownership_and_exact_declared_root(self):
        self.assertEqual(project(article()), REPO)
        for change in ("We reviewed", "Others developed", "We did not build", "We developed a model using"):
            item = article()
            item.summary = item.summary.replace("We developed", change)
            self.assertFalse(project(item))
        for suffix in ("/wiki", ".extra", "?key=secret", " Code: https://github.com/other/vectorpool"):
            item = article()
            item.summary += suffix
            self.assertFalse(project(item))
        missing = article()
        missing.authors = []
        self.assertFalse(project(missing))

    def test_no_cross_condition_unit_direction_or_example_leak(self):
        result = measured_table(README, "vectorpool")
        self.assertEqual(result["baseline_value"], "14")
        self.assertEqual(result["line"], 12)
        self.assertTrue(measured_table(README.replace("Peak memory ↓", "Throughput ↑")
                        .replace(" GB", " tokens/s").replace("10 tokens/s", "18 tokens/s"), "vectorpool"))
        for before, after in [("14 GB", "9 GB"), ("14 GB", "14 MB"), ("14 GB", "14 / 17 GB"),
                              ("14 GB", "14 GB ± 1"), ("10 GB", "0 GB"), ("10 GB", "14 GB"),
                              ("# VectorPool", "# Collection"), ("**VectorPool**", "VectorPool-xl"),
                              ("Long | **VectorPool", "Short | **VectorPool"),
                              ("Dataset", "Method"), ("↓", "↑"), ("↓", ""), (" GB", " ms"),
                              ("Benchmark results", "Estimated benchmark results"),
                              ("Benchmark results", "Example"), ("Benchmark results", "```\nBenchmark results"),
                              ("Benchmark results", "<!--\nBenchmark results")]:
            self.assertIsNone(measured_table(README.replace(before, after), "vectorpool"), before)

    async def test_work_cache_reuse_qualification_and_independent_time_boundary(self):
        item = article()
        before = source_signature(item)
        community = SimpleNamespace(search=AsyncMock(return_value=[]))
        cache = WorkEvidenceCache(repository_transport=self.transport)
        copies = [probe(item), probe(item)]
        await asyncio.gather(*(cache.attach(c, community, deadline=self.deadline) for c in copies))
        self.assertEqual(len(self.requests), 2)
        community.search.assert_awaited_once()
        self.assertEqual(self.requests[0].url.params["until"], NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(str(self.requests[1].url), f"https://raw.githubusercontent.com/{REPO}/{SHA}/README.md")
        self.assertTrue(all("authorization" not in req.headers for req in self.requests))
        candidate = copies[0]
        self.assertEqual(len(candidate.evidence), 1)
        origin = candidate.evidence[0]
        origin.raw["research_focus"] = receipt = assess(candidate)
        self.assertTrue(receipt_current(origin))
        self.assertEqual([row["kind"] for row in receipt["basis"]], [KIND])
        self.assertIn(KIND, WORK_SIGNALS)
        self.assertNotIn(KIND, OBSERVED_SIGNALS)
        self.assertEqual(receipt["preflight_status"][KEY], "measured")
        self.assertEqual(receipt["read_event_leads"], [])
        self.assertEqual(assess_candidate_freshness(candidate, reference_time=NOW, window_days=7)["decision"],
                         assess_candidate_freshness(probe(item), reference_time=NOW, window_days=7)["decision"])
        self.assertEqual(before, source_signature(origin))
        metadata = json.dumps(origin.raw[CHECKPOINT])
        self.assertNotIn("unused@example", metadata)
        self.assertNotIn("Benchmark results", metadata)
        analyzer = ParadigmAnalyzer()
        self.assertIn(KIND, analyzer.eligibility_prompt([origin]))
        self.assertNotIn(KIND, analyzer.eligibility_prompt([item]))
        await WorkEvidenceCache(repository_transport=self.transport).attach(candidate, community, deadline=self.deadline)
        self.assertEqual(len(self.requests), 2)
        with research_window(NOW, lookback_days=3):
            self.assertFalse(checked(origin))
        with research_window(NOW + timedelta(seconds=1), lookback_days=7):
            self.assertFalse(checked(origin))
        changed = copy.deepcopy(origin)
        changed.summary += " Revised."
        self.assertFalse(checked(changed))
        origin.raw[CHECKPOINT][KEY]["result"]["basis"]["value"] = "1"
        self.assertFalse(checked(origin))
        self.assertFalse(receipt_current(origin))

    async def test_unknown_is_not_a_negative_or_a_selection(self):
        for response in (httpx.Response(200, json=[commit(when=NOW+timedelta(seconds=1))]),
                         httpx.Response(200, json=[commit(repo="other/vectorpool")]),
                         httpx.Response(200, json=[commit(sha="main")]),
                         httpx.Response(302, headers={"Location": "https://example.org/"}),
                         httpx.Response(200, content=b"x"*(LIMIT+1)), httpx.Response(429)):
            calls = []
            def give(req):
                calls.append(req)
                return response
            reader = RepositoryTrialReader(httpx.MockTransport(give))
            item = article()
            await reader.attach(item, self.deadline)
            self.assertIn(checked(item)["status"], {"unknown_revision", "unavailable", "rate_limited"})
            self.assertEqual(assess(probe(item))["decision"], "watch")
            if response.status_code == 429:
                other = article()
                other.summary += " Revision."
                await reader.attach(other, self.deadline)
                self.assertEqual(checked(other)["status"], "rate_limited")
            self.assertEqual(len(calls), 1)

    async def test_archived_missing_and_expired_budgets_do_not_trigger_network(self):
        candidate = probe(article())
        item = candidate.evidence[0]
        await RepositoryTrialReader(self.transport).attach(item, time.monotonic()-1)
        self.assertEqual(checked(item)["status"], "not_executed")
        self.assertFalse(self.requests)
        with tempfile.TemporaryDirectory() as tmp:
            from collections import Counter
            counts = Counter()
            await archived_trials(Path(tmp), counts)(candidate, self.deadline)
            self.assertEqual(counts, {"unavailable": 1})
            self.assertFalse(assess(candidate)["basis"])
