"""Offline checks for the optional US job source."""

import asyncio

import httpx

from adapters import thejobsapi
from schema import SearchQuery


def test_sample_ignores_key_and_rotates_titles(monkeypatch):
    monkeypatch.setenv("THEJOBSAPI_KEY", "unused")
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"jobs": [
            {"title": "Incomplete"},
            {"title": "Engineer", "organization": "Acme", "source": "Board",
             "url": "https://example.org/job", "locations": [{"label": "Denver, CO"}],
             "employment_types": ["FULL_TIME"], "description_text": "Build tools",
             "salary": {"min": 40, "period": "HOUR", "currency": "USD"}},
        ]})

    monkeypatch.setattr(thejobsapi, "http_client",
                        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    adapter = thejobsapi.TheJobsAPIAdapter()
    query = SearchQuery(keywords=["Developer", "Engineer"], locations=["Denver"], page=2)
    job, = asyncio.run(adapter.search(query))
    assert (job.company, job.location, job.publisher) == ("Acme", "Denver, CO", "Board")
    assert job.employment_type == "full-time" and job.salary_min is None
    assert job.description == "Build tools"
    query.page = 3
    assert asyncio.run(adapter.search(query)) == []
    request, = requests
    assert request.url.path == "/v1/demo/jobs"
    assert dict(request.url.params) == {"title": "Engineer", "city": "Denver", "limit": "25"}
    assert "authorization" not in request.headers


def test_account_never_falls_back_to_sample(monkeypatch, tmp_path):
    monkeypatch.delenv("THEJOBSAPI_KEY", raising=False)
    monkeypatch.setattr(thejobsapi, "ENV_FILE", tmp_path / ".env")
    query = SearchQuery(keywords=["Engineer"], locations=["Remote US"])
    adapter = thejobsapi.TheJobsAPIAdapter(mode="account")
    assert adapter.requires_key and not adapter.available()
    assert asyncio.run(adapter.search(query)) == []

    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(429)

    monkeypatch.setattr(thejobsapi, "http_client",
                        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    thejobsapi.ENV_FILE.write_text("THEJOBSAPI_KEY=test-key\n")
    assert asyncio.run(adapter.search(query)) == []
    request, = requests
    assert request.url.path == "/v1/jobs"
    assert request.headers["authorization"] == "Bearer test-key"
    assert dict(request.url.params) == {"title": "Engineer", "country": "US",
                                        "remote": "true", "description": "text", "limit": "25"}


def test_account_maps_annual_pay_and_remote_jobs(monkeypatch):
    monkeypatch.setenv("THEJOBSAPI_KEY", "test-key")

    def handle(request):
        return httpx.Response(200, json={"jobs": [{
            "title": "Engineer", "organization": "Acme", "remote": True,
            "apply_url": "https://example.org/apply", "posted_at": "2026-12-01T00:00:00Z",
            "salary": {"min": 90000, "max": 120000, "period": "YEAR", "currency": "USD"},
        }]})

    monkeypatch.setattr(thejobsapi, "http_client",
                        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    adapter = thejobsapi.TheJobsAPIAdapter(mode="account")
    job, = asyncio.run(adapter.search(SearchQuery(keywords=["Engineer"], remote_only=True)))
    assert job.url == "https://example.org/apply" and job.remote == "remote"
    assert (job.salary_min, job.salary_max) == (90000, 120000)
    assert job.posted_at.isoformat() == "2026-12-01T00:00:00"


def test_weekly_ceiling_is_annualized_without_inventing_a_floor():
    job = thejobsapi.TheJobsAPIAdapter()._normalize({
        "title": "Engineer", "organization": "Acme", "url": "https://example.org/apply",
        "salary": {"min": 0, "max": 1500, "period": "WEEK", "currency": "USD"},
    })
    assert (job.salary_min, job.salary_max) == (None, 78000)
