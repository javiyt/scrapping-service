"""Optional live integration tests for the 4get and DDGS providers (ticket #157).

These are the only tests in the suite that may touch the **public
internet**: they exercise the real provider construction (from the
``search`` config) and a genuine search, which no fake can pin.

Skipped by default; enabled per provider with environment variables (CI
never sets them, so the suite stays hermetic):

- ``SCRAPER_TEST_SEARCH_LIVE_4GET=<base_url>`` — a **self-hosted** 4get
  instance URL (e.g. ``http://fourget``).  Never point this at 4get.ca:
  its API terms forbid intensive automated traffic.
- ``SCRAPER_TEST_SEARCH_LIVE_DDGS=true`` — runs the in-process DDGS
  provider against the live engines (rate-limit prone; keep volume low).

The provider config comes from the standard ``SCRAPER_SEARCH_*``
environment variables / config file, exactly like production.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from tests.test_search_api import AUTH_HEADER, VALID_API_KEY


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


@pytest.mark.skipif(
    not _flag("SCRAPER_TEST_SEARCH_LIVE_DDGS"),
    reason="live DDGS integration test is opt-in (SCRAPER_TEST_SEARCH_LIVE_DDGS=true)",
)
class TestLiveDDGS:
    """One live web search through the real DdgsProvider (library client)."""

    def test_live_text_search_returns_normalized_results(self) -> None:
        from app.search.models import SearchQuery
        from app.search.providers.ddgs import DdgsConfig, DdgsProvider

        async def run() -> None:
            provider = DdgsProvider(DdgsConfig(enabled=True))
            caps = await provider.capabilities()
            assert caps.available, "the ddgs library is not installed in this environment"
            response = await provider.search(
                SearchQuery(query="Miami Dolphins", limit=3)
            )
            assert response.metadata.provider == "ddgs"
            assert response.results, "live DDGS returned no results (rate-limited? retry later)"

        asyncio.run(run())


@pytest.mark.skipif(
    not os.environ.get("SCRAPER_TEST_SEARCH_LIVE_4GET", "").strip(),
    reason=(
        "live 4get integration test is opt-in "
        "(SCRAPER_TEST_SEARCH_LIVE_4GET=<self-hosted base url>)"
    ),
)
class TestLiveFourget:
    """One live health probe + web search against a self-hosted instance."""

    def test_live_health_probe_and_search(self) -> None:
        from app.search.models import SearchQuery
        from app.search.providers.fourget import FourgetConfig, FourgetProvider

        async def run() -> None:
            config = FourgetConfig(
                enabled=True, base_url=os.environ["SCRAPER_TEST_SEARCH_LIVE_4GET"].strip()
            )
            provider = FourgetProvider(config)
            caps = await provider.capabilities()
            assert caps.available, f"4get instance not reachable: {config.base_url}"
            response = await provider.search(
                SearchQuery(query="Miami Dolphins", limit=3)
            )
            assert response.metadata.provider == "4get"
            assert response.results, "live 4get returned no results"

        asyncio.run(run())

    def test_live_search_through_the_api(self) -> None:
        """The full HTTP chain: route -> cache -> router -> live 4get."""
        from fastapi.testclient import TestClient

        from app.core.config import Settings
        from app.main import app

        app.state.settings = Settings(
            _env_file=None,
            api_key=VALID_API_KEY,
        )
        client = TestClient(app)
        response = client.post(
            "/v1/search",
            json={"query": "Miami Dolphins", "provider": "4get", "force_refresh": True},
            headers=AUTH_HEADER,
        )
        assert response.status_code == 200, (
            f"live 4get search failed (a 4get provider must be enabled): {response.text[:500]}"
        )
