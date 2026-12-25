"""Optional US searches via The Jobs API. The daily sample never uses a key."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import httpx
from dotenv import dotenv_values

from .base import JobSourceAdapter, http_client, rotation_keyword
from schema import Job, SearchQuery, guess_employment_type, make_job_id, strip_html

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
BASE_URL = "https://api.thejobsapi.com/v1"


class TheJobsAPIAdapter(JobSourceAdapter):
    name = "thejobsapi"

    def __init__(self, mode: str = "demo"):
        self.mode = mode
        self.requires_key = mode == "account"

    def _key(self) -> str:
        # MCP stdio forwards a limited environment. Read only this provider's key.
        key = os.getenv("THEJOBSAPI_KEY")
        if key is None:
            key = dotenv_values(ENV_FILE).get("THEJOBSAPI_KEY")
        return (key or "").strip()

    def available(self) -> bool:
        return self.mode == "demo" or (self.requires_key and bool(self._key()))

    async def search(self, query: SearchQuery) -> list[Job]:
        title = rotation_keyword(query)
        if not title or query.limit_per_source <= 0:
            return []
        limit = min(query.limit_per_source, 100)
        params = {"title": title, "limit": limit}
        location = query.locations[0].strip() if query.locations else ""
        if query.remote_only or location.lower() in ("remote", "remote us"):
            params["remote"] = "true"
        elif location and location.lower() not in ("us", "usa", "united states"):
            params["city"] = location

        headers = {}
        path = "/demo/jobs"
        if self.requires_key:
            key = self._key()
            if not key:
                return []
            path = "/jobs"
            headers["Authorization"] = f"Bearer {key}"
            params.update(country="US", description="text")
        elif self.mode != "demo":
            return []

        try:
            async with http_client() as client:
                resp = await client.get(BASE_URL + path, params=params, headers=headers,
                                        follow_redirects=False)
                resp.raise_for_status()
                rows = resp.json().get("jobs")
        except (httpx.HTTPError, ValueError, AttributeError):
            return []
        if not isinstance(rows, list):
            return []

        jobs = []
        for row in rows[:limit]:
            try:
                job = self._normalize(row)
            except (AttributeError, TypeError, ValueError, OverflowError):
                continue
            if job:
                jobs.append(job)
        return jobs

    def _normalize(self, row: dict) -> Job | None:
        url = row.get("url") or row.get("apply_url") or ""
        title = strip_html(row.get("title"))
        company = strip_html(row.get("organization"))
        if not title or not company or not url.startswith(("https://", "http://")):
            return None
        salary = row.get("salary") or {}
        factor = 52 if salary.get("period") == "WEEK" else 1
        if salary.get("currency") != "USD" or salary.get("period") not in ("YEAR", "WEEK"):
            salary = {}
        posted = row.get("posted_at")
        types = row.get("employment_types") or []
        arrangement = row.get("work_arrangement")
        if arrangement not in ("remote", "hybrid", "onsite"):
            arrangement = "remote" if row.get("remote") else "unknown"
        locations = [loc["label"] for loc in row.get("locations") or [] if loc.get("label")]
        return Job(
            id=make_job_id(url, title, company),
            title=title, company=company, url=url, source=self.name,
            publisher=row.get("source") or None,
            employment_type=guess_employment_type(" ".join(types).replace("_", " ") or title),
            location="; ".join(locations),
            remote=arrangement,
            # The orchestrator compares these fields to an annual USD floor.
            salary_min=round(salary["min"] * factor) if salary.get("min") else None,
            salary_max=round(salary["max"] * factor) if salary.get("max") else None,
            description=strip_html(row.get("description_text"))[:4000],
            posted_at=datetime.fromisoformat(posted.replace("Z", "+00:00")).replace(
                tzinfo=None) if posted else None,
        )
