"""
HuggingFace Daily Papers 信源 - 通过 HF REST API 拉取每日精选论文
等价于 huggingface-daily-paper-mcp MCP Server 的内部实现。
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from runtime_clock import research_now

import httpx

from .base import BaseSource, RawProject

logger = logging.getLogger(__name__)

HF_PAPERS_API = "https://huggingface.co/api/daily_papers"
DAILY_LIMIT = 100


class HuggingFacePapersSource(BaseSource):
    source_name = "huggingface-papers"

    def __init__(self, lookback_days: int = 7, *, daily_window=False):
        self.lookback_days = max(lookback_days, 1)
        self.daily_window = daily_window
        self.day_status = {}
        self.partial_results = []

    async def safe_fetch(self):
        rows = await super().safe_fetch()
        if self.fetch_status == "completed" and any(v != "completed" for v in self.day_status.values()):
            self.fetch_status = "partial" if rows or "completed" in self.day_status.values() else "query_failed"
            self.fetch_error = "DailyCoverageIncomplete"
        return rows

    async def fetch(self) -> list[RawProject]:
        if self.daily_window:
            return await self._window()
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(HF_PAPERS_API)
            resp.raise_for_status()
            data = resp.json()

        return self._parse(data)

    async def _window(self):
        """Newest first, at most eight UTC days intersecting a weekly run."""
        today = research_now().astimezone(timezone.utc).date()
        days = [(today - timedelta(days=i)).isoformat() for i in range(min(self.lookback_days, 7) + 1)]
        self.day_status = dict.fromkeys(days, "not_executed")
        self.partial_results = []
        seen = set()
        async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
            for day in days:
                try:
                    response = await client.get(HF_PAPERS_API, params={"date": day, "limit": DAILY_LIMIT})
                    if response.status_code in {401, 403, 429}:
                        self.day_status[day] = f"http_{response.status_code}"
                        break
                    response.raise_for_status()
                    data = response.json()
                    if not isinstance(data, list):
                        raise ValueError("Invalid daily response")
                    self.day_status[day] = "limit_reached" if len(data) >= DAILY_LIMIT else "completed"
                    for entry in data:
                        try:
                            rows = self._parse([entry], allow_old_feature=True)
                        except (ValueError, AttributeError, TypeError):
                            self.day_status[day] = "invalid_record"
                            continue
                        for row in rows:
                            if row.extra["hf_featured_at"][:10] != day:
                                self.day_status[day] = "day_not_aligned"
                                continue
                            key = row.extra["arxiv_id"]
                            if key not in seen:
                                seen.add(key)
                                self.partial_results.append(row)
                except (httpx.HTTPError, ValueError) as exc:
                    self.day_status[day] = type(exc).__name__
        return list(self.partial_results)

    def _parse(self, data: object, *, allow_old_feature=False) -> list[RawProject]:
        if not isinstance(data, list):
            raise ValueError("Hugging Face daily papers must be a list")
        results: list[RawProject] = []
        for item in data:
            if not isinstance(item, dict) or not isinstance(item.get("paper"), dict):
                raise ValueError("Hugging Face daily paper is missing paper object")
            paper = item.get("paper", {})
            paper_id = paper.get("id", "")
            title = paper.get("title", "")
            summary = paper.get("summary", "")
            if not all(isinstance(v, str) and v.strip() for v in (paper_id, title, summary)):
                raise ValueError("Hugging Face daily paper is missing id/title/summary")

            authors = paper.get("authors", [])
            author_names = [a.get("name", "") for a in authors if a.get("name")]
            first_author = author_names[0] if author_names else ""

            # The Daily Papers feature date is NOT the original paper date.
            # A Monday feature can concern a paper first published last Friday.
            published = str(paper.get("publishedAt") or "")
            featured = str(paper.get("submittedOnDailyAt") or "")
            feature_time = datetime.fromisoformat(featured.replace("Z", "+00:00")) if featured else None
            if feature_time and (feature_time.tzinfo is None or feature_time > research_now()):
                featured, feature_time = "", None
            support_only = False
            published_raw = published
            if published:
                try:
                    published_dt = datetime.fromisoformat(
                        published.replace("Z", "+00:00")
                    ).astimezone(timezone.utc)
                    cutoff = research_now() - timedelta(
                        days=self.lookback_days
                    )
                    if published_dt > research_now():
                        continue
                    if published_dt < cutoff:
                        if not (allow_old_feature and feature_time and feature_time >= cutoff):
                            continue
                        support_only = True
                except ValueError:
                    published = ""
            upvotes = paper.get("upvotes", 0)
            github_stars = paper.get("githubStars", 0) or 0
            github_repo = paper.get("githubRepo", "")
            project = paper.get("projectPage")
            project_hint = {}
            if (isinstance(project, str) and re.fullmatch(r"\d{4}\.\d{4,5}", paper_id)
                    and re.fullmatch(r"https://[a-z0-9][a-z0-9-]{0,62}\.github\.io(?:/[\w-]+)*/?", project)):
                project_hint = {"hf_project_hint": {"work": paper_id, "url": project.rstrip("/")}}

            org_data = item.get("organization") or paper.get("organization")
            org_name = ""
            if isinstance(org_data, dict):
                org_name = org_data.get("fullname", org_data.get("name", ""))

            popularity = github_stars if github_stars > 0 else upvotes

            results.append(
                RawProject(
                    source=self.source_name,
                    name=title,
                    url=f"https://huggingface.co/papers/{paper_id}",
                    description=summary[:1500],
                    readme_summary=summary[:3000],
                    stars=popularity,
                    author=first_author,
                    created_at=published,
                    extra={
                        "arxiv_id": paper_id,
                        "all_authors": author_names,
                        "organization": org_name,
                        "upvotes": upvotes,
                        "github_stars": github_stars,
                        "github_repo": github_repo,
                        **project_hint,
                        "num_comments": item.get("numComments", 0),
                        "type": "daily_paper",
                        "source_published_at": published_raw,
                        "hf_featured_at": featured,
                        "hf_support_only": support_only,
                        "date_basis": "paper_published" if published else "unknown",
                    },
                )
            )

        logger.info(f"获取 HuggingFace Daily Papers: {len(results)} 篇")
        return results
