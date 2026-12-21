"""Bounded, public, commit-pinned comparisons for author-declared projects.

No repository discovery or popularity lookup. The receipt buys a technical
reading only. Never append a README to the primary text or the evidence list.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from datetime import datetime
from decimal import Decimal

import httpx

from database.origin_state import source_signature
from paradigms.models import EvidenceType
from paradigms.work_identity import declared, publisher_proof
from runtime_clock import research_days, research_now

KIND = "author_reported_repository_trial"
KEY = "repository_trial"
LIMIT = 128 * 1024
_SCOPE = re.compile(r"规模|数据集|任务|输入长度|size|dataset|task|context length|input size", re.I)
_METHOD = re.compile(r"(?:方法|模型|系统|引擎|实现)(?:与(?:配置|版本|阶数|参数))?|"
                     r"(?:method|model|system|engine|implementation)(?: and (?:version|order|configuration))?", re.I)
# A heading, unit and direction must describe the same physical quantity.
_METRICS = (
    (re.compile(r"(?:峰值)?(?:内存|显存)|(?:peak )?memory", re.I), "↓", {"KB", "MB", "GB", "KiB", "MiB", "GiB"}),
    (re.compile(r"延迟|耗时|时延|latency|time|runtime", re.I), "↓", {"ns", "us", "ms", "s"}),
    (re.compile(r"吞吐(?:量)?|throughput", re.I), "↑", {"tokens/s", "KB/s", "MB/s", "GB/s", "QPS"}),
    (re.compile(r"准确率|精度|accuracy|precision|recall", re.I), "↑", {"%"}),
)
_SCALAR = re.compile(r"(\d{1,10}(?:\.\d{1,10})?) *(ns|us|ms|s|[KMG]i?B|%|tokens/s|[KMG]B/s|QPS)")
_MEASURED = re.compile(r"实测|测试结果|实验结果|\b(?:measured|benchmark results|experimental results)\b", re.I)
_PROJECTED = re.compile(r"预测|示例|估计|预计|预期|计划|模拟|未实测|\b(?:not|planned|estimated|projected|"
                        r"example|mock|synthetic example|expected|hypothetical)\b", re.I)


def project(item):
    if item.evidence_type != EvidenceType.CONCEPT_ESSAY or not publisher_proof(item):
        return ""
    pages, alias = declared(item)
    if not alias or len(pages) != 1 or not re.fullmatch(
            r"https://github.com/[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z][a-zA-Z0-9-]{4,40}", pages[0]):
        return ""
    # A review that cites someone else's code is not an author introduction.
    intro, link, _ = item.summary[:1200].partition(pages[0])
    claim = (r"(?:\b(?:we|I) (?:introduce|present|release|built|developed|created|propose)\b|"
             r"(?:我们|我|笔者|本文|这篇文章)[^。！？\n]{0,24}(?:开发|设计|构建|实现|发布|提出|做出|出来))"
             r"[^。！？.!?\n]{0,65}(?<![a-z0-9_/-])" + re.escape(alias) + r"(?![a-z0-9_/-])")
    claim_match = re.search(claim, intro, re.I)
    if (link and pages[0].split("/")[-1].casefold() == alias and claim_match
            and not _PROJECTED.search(claim_match[0])
            and not re.search(r"别人的|他们|他人|并未|没有|计划|将要|\b(?:their|another|based on|using|will)\b",
                              claim_match[0], re.I)):
        return pages[0].removeprefix("https://github.com/")
    return ""


def _cells(line):
    line = line.strip()
    if not (line.startswith("|") and line.endswith("|") and 3 <= line.count("|") <= 20):
        return []
    return [c.strip().removeprefix("**").removesuffix("**") for c in line[1:-1].split("|")]


def _table(header, rows, alias):
    if not (_SCOPE.fullmatch(header[0]) and _METHOD.fullmatch(header[1])):
        return
    # Reject unmodelled dimensions (e.g. hardware or different test sets).
    if any(not c.endswith(("↓", "↑")) for c in header[2:]) or len(set(header)) != len(header):
        return
    for col, heading in enumerate(header[2:], 2):
        metric, direction = heading[:-1].strip(), heading[-1]
        allowed = next((units for pattern, sign, units in _METRICS
                        if direction == sign and pattern.fullmatch(metric)), None)
        if not allowed:
            continue
        groups = {}
        for n, cells in rows:
            scope, method = cells[:2]
            label = re.split(r"[（(]", method, maxsplit=1)[0].strip()
            value = _SCALAR.fullmatch(cells[col])
            if not (value and value[2] in allowed and Decimal(value[1]) > 0
                    and (value[2] != "%" or Decimal(value[1]) <= 100)
                    and re.fullmatch(r"[\w][\w. -]{0,47}", scope)
                    and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9._-]{1,48}", label)
                    and len(method) <= 100 and not _PROJECTED.search(method)):
                continue
            groups.setdefault((scope, value[2]), []).append((label, value[1], n))
        for (scope, unit), group in groups.items():
            own = [(v, n) for model, v, n in group if model.casefold() == alias]
            if len(own) != 1 or len({model.casefold() for model, _, _ in group}) != len(group):
                continue
            value, line = own[0]
            peers = [(v, name, n) for name, v, n in group if name.casefold() != alias
                     and not name.casefold().startswith(alias + "-")]
            if not peers:
                continue
            lower = direction == "↓"
            base, peer, peer_line = (min if lower else max)(peers, key=lambda row: Decimal(row[0]))
            improved = Decimal(value) < Decimal(base) if lower else Decimal(value) > Decimal(base)
            if improved:
                return dict(condition=scope, metric=metric, direction=direction, unit=unit,
                            method=alias, value=value, baseline=peer, baseline_value=base,
                            line=line, baseline_line=peer_line)


def _prose(text):
    """Preserve source line numbers without matching code or HTML comments."""
    fence = ""
    for line in text.splitlines():
        marker = line.lstrip()[:3]
        if fence == "<!--":
            if "-->" in line:
                fence = ""
        elif fence:
            if line.strip() == fence:
                fence = ""
        elif marker in {"```", "~~~"}:
            fence = marker
        elif "<!--" in line:
            if "-->" not in line:
                fence = "<!--"
        elif not line.startswith(("    ", "\t")):
            yield line
            continue
        yield ""


def measured_table(text, alias):
    lines = list(_prose(text))
    titles = [line[2:].strip().casefold() for line in lines if line.startswith("# ")]
    if titles != [alias] or not any(line.startswith("# ") for line in lines[:12]):
        return
    for pos, line in enumerate(lines[:-3]):
        if not (header := _cells(line)):
            continue
        sep = _cells(lines[pos+1])
        if len(sep) != len(header) or not all(re.fullmatch(r":?-{3,}:?", c) for c in sep):
            continue
        context = " ".join(lines[max(0, pos-4):pos])
        if not _MEASURED.search(context) or _PROJECTED.search(context):
            continue
        rows = []
        for n in range(pos+2, len(lines)):
            if not lines[n].strip().startswith("|"):
                break
            cells = _cells(lines[n])
            if len(cells) != len(header) or len(rows) >= 100:
                rows.clear()
                break
            rows.append((n+1, cells))
        if result := _table(header, rows, alias):
            return result


def _binding(origin, repo, result):
    data = [1, source_signature(origin), research_now().isoformat(), research_days(), repo, result]
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def checked(origin, checkpoint=None):
    if checkpoint is None:
        checkpoint = origin.raw.get("work_search_checkpoint")
    row = checkpoint.get(KEY) if isinstance(checkpoint, dict) else None
    if not isinstance(row, dict) or not (repo := project(origin)):
        return {}
    result = row.get("result")
    if not isinstance(result, dict) or row.get("binding") != _binding(origin, repo, result):
        return {}
    return result


def commits_url(repo):
    until = research_now().strftime("%Y-%m-%dT%H:%M:%SZ")
    return f"https://api.github.com/repos/{repo}/commits?until={until}&per_page=1"


class RepositoryTrialReader:
    def __init__(self, transport=None):
        self.transport = transport
        self._lock = asyncio.Lock()
        self._limited = False
        self._cache = {}

    async def attach(self, origin, deadline):
        checkpoint = origin.raw.get("work_search_checkpoint")
        if receipt := await self.lookup(origin, checkpoint, deadline):
            if not isinstance(checkpoint, dict):
                checkpoint = origin.raw["work_search_checkpoint"] = {}
            checkpoint[KEY] = receipt

    async def _get(self, client, url):
        async with client.stream("GET", url) as response:
            if response.status_code in {403, 429} or response.headers.get("x-ratelimit-remaining") == "0":
                self._limited = True
            if response.status_code != 200:
                raise ValueError("unavailable")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > LIMIT:
                    raise ValueError("oversize")
                data.extend(chunk)
            return data.decode("utf-8")

    async def _read(self, repo):
        async with httpx.AsyncClient(transport=self.transport, follow_redirects=False, timeout=5,
                                     headers={"Accept-Encoding": "identity"}) as client:
            rows = json.loads(await self._get(client, commits_url(repo)))
            if not isinstance(rows, list) or len(rows) != 1:
                return {"status": "unknown_revision"}
            sha = rows[0]["sha"]
            stamp = rows[0]["commit"]["committer"]["date"]
            date = datetime.fromisoformat(stamp)
            if (not re.fullmatch("[a-f0-9]{40}", sha) or date.tzinfo is None or date > research_now()
                    or rows[0]["url"] != f"https://api.github.com/repos/{repo}/commits/{sha}"):
                return {"status": "unknown_revision"}
            text = await self._get(client, f"https://raw.githubusercontent.com/{repo}/{sha}/README.md")
            test = measured_table(text, repo.split("/")[1].casefold())
            if not test:
                return {"status": "no_bound_comparison"}
            url = f"https://github.com/{repo}/blob/{sha}/README.md#L{test['line']}"
            return {"status": "measured", "basis": dict(kind=KIND, url=url, committed_at=stamp,
                    boundary="项目自报的单组对照，仅供选材。不能推断全面领先、独立承接或本周事件，不可作为摘要引文", **test)}

    async def lookup(self, origin, prior, deadline):
        if not (repo := project(origin)):
            return None
        result = checked(origin, prior)
        key = _binding(origin, repo, {})
        async with self._lock:
            if result.get("status") not in {"measured", "no_bound_comparison"}:
                result = self._cache.get(key)
            if not result:
                if self._limited or deadline <= time.monotonic():
                    result = {"status": "rate_limited" if self._limited else "not_executed"}
                else:
                    try:
                        result = await asyncio.wait_for(self._read(repo), min(10, deadline-time.monotonic()))
                    except (httpx.HTTPError, TimeoutError, ValueError, TypeError, LookupError, RecursionError):
                        result = {"status": "rate_limited" if self._limited else "unavailable"}
                    self._cache[key] = result
        return {"result": result, "binding": _binding(origin, repo, result)}
