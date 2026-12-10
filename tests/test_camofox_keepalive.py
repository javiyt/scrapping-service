"""Tests for the Camofox keep-alive background service (ticket #260)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.camofox.config import CamofoxConfig
from app.camofox.keepalive import CamofoxKeepaliveService
from app.core.config import Settings
from app.core.errors import CamofoxTabNotFoundError, CamofoxUnavailableError


class FakeCamofoxClient:
    """Minimal stand-in for :class:`app.camofox.client.CamofoxClient`."""

    def __init__(self) -> None:
        self.base_url = "http://camofox:9377"
        self.sessions: list = []
        self.tabs: list = []
        self.navigate_calls: list[tuple] = []
        self.closed_tabs: list = []
        self.closed_sessions: list = []
        self.navigate_error: Exception | None = None
        self._tab_counter = 0

    def create_session(self, name: str | None = None, **kwargs):
        session = SimpleNamespace(user_id=f"test-{name}", name=name)
        self.sessions.append(session)
        return session

    async def create_tab(self, session, url: str | None = None):
        self._tab_counter += 1
        tab = SimpleNamespace(tab_id=f"tab-{self._tab_counter}", url=url)
        self.tabs.append(tab)
        return tab

    async def navigate(self, session, tab, url: str | None = None, **kwargs):
        if self.navigate_error is not None:
            raise self.navigate_error
        self.navigate_calls.append((session, tab, url))
        return SimpleNamespace(ok=True)

    async def close_tab(self, session, tab):
        self.closed_tabs.append(tab)

    async def close_session(self, session):
        self.closed_sessions.append(session)


async def _wait_for(predicate, timeout: float = 2.0) -> None:
    """Poll until ``predicate()`` is true (or fail after ``timeout``)."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met within timeout")


@pytest.fixture
def client() -> FakeCamofoxClient:
    return FakeCamofoxClient()


class TestKeepaliveLifecycle:
    async def test_start_makes_no_http_until_first_tick(self, client):
        service = CamofoxKeepaliveService(client, interval_seconds=0.05)
        await service.start()
        try:
            # The loop task has been created but cannot have run yet.
            assert client.sessions == []
            assert client.tabs == []
            await _wait_for(lambda: len(client.tabs) == 1)
            assert len(client.sessions) == 1
            assert client.sessions[0].name == "keepalive"
            assert client.tabs[0].url is None
        finally:
            await service.stop()

    async def test_subsequent_ticks_navigate_the_tab(self, client):
        service = CamofoxKeepaliveService(client, interval_seconds=0.02)
        await service.start()
        try:
            await _wait_for(lambda: len(client.navigate_calls) >= 2)
            session, tab, url = client.navigate_calls[-1]
            assert session is client.sessions[0]
            assert tab is client.tabs[0]
            assert url == "http://camofox:9377/health"
        finally:
            await service.stop()

    async def test_tab_recreated_after_tab_not_found(self, client):
        service = CamofoxKeepaliveService(client, interval_seconds=0.02)
        await service.start()
        try:
            await _wait_for(lambda: len(client.tabs) == 1)
            first_tab = client.tabs[0]
            client.navigate_error = CamofoxTabNotFoundError("tab is gone")
            await _wait_for(lambda: len(client.tabs) == 2)
            # The stale tab is dropped and a fresh one created + pinged.
            assert client.tabs[1] is not first_tab
            client.navigate_error = None
            # Once healthy again, pings target the newest tab.
            await _wait_for(
                lambda: (
                    bool(client.navigate_calls) and client.navigate_calls[-1][1] is client.tabs[-1]
                )
            )
        finally:
            await service.stop()

    async def test_ping_failures_are_retried_not_fatal(self, client):
        service = CamofoxKeepaliveService(client, interval_seconds=0.02)
        await service.start()
        try:
            await _wait_for(lambda: len(client.tabs) == 1)
            client.navigate_error = CamofoxUnavailableError("browser is down")
            # Even with a persistent failure the loop stays alive and keeps
            # retrying (tabs are recreated each tick).
            await _wait_for(lambda: len(client.tabs) >= 3)
            assert service.is_running
        finally:
            await service.stop()

    async def test_stop_closes_tab_and_session(self, client):
        service = CamofoxKeepaliveService(client, interval_seconds=0.02)
        await service.start()
        await _wait_for(lambda: len(client.tabs) == 1)
        await service.stop()
        assert not service.is_running
        assert client.closed_tabs == [client.tabs[0]]
        assert client.closed_sessions == [client.sessions[0]]

    async def test_stop_without_start_is_noop(self, client):
        service = CamofoxKeepaliveService(client, interval_seconds=0.02)
        await service.stop()  # must not raise

    async def test_duplicate_start_is_ignored(self, client):
        service = CamofoxKeepaliveService(client, interval_seconds=0.05)
        await service.start()
        try:
            task = service._task
            await service.start()
            assert service._task is task
        finally:
            await service.stop()


class TestKeepaliveConfig:
    def test_keepalive_disabled_by_default(self):
        assert CamofoxConfig().keepalive_interval_seconds == 0.0

    def test_keepalive_bounds(self):
        assert CamofoxConfig(keepalive_interval_seconds=300).keepalive_interval_seconds == 300.0
        with pytest.raises(ValueError):
            CamofoxConfig(keepalive_interval_seconds=-1)
        with pytest.raises(ValueError):
            CamofoxConfig(keepalive_interval_seconds=86401)

    def test_from_settings_yaml_block(self):
        settings = Settings(api_key="test-key", server_api_key_required=False)
        object.__setattr__(
            settings,
            "raw_yaml_camofox",
            {"enabled": True, "base_url": "http://camofox:9377", "keepalive_interval_seconds": 120},
        )
        cfg = CamofoxConfig.from_settings(settings)
        assert cfg.keepalive_interval_seconds == 120.0

    def test_from_settings_env_override(self, monkeypatch):
        settings = Settings(api_key="test-key", server_api_key_required=False)
        object.__setattr__(
            settings,
            "raw_yaml_camofox",
            {"enabled": True, "base_url": "http://camofox:9377"},
        )
        monkeypatch.setenv("SCRAPER_CAMOFOX_KEEPALIVE_INTERVAL_SECONDS", "600")
        cfg = CamofoxConfig.from_settings(settings)
        assert cfg.keepalive_interval_seconds == 600.0
