"""Ad/domain/resource blocking and background network capture (ticket #183).

Covers the pure policy logic, the scrape response surface and the interactive
browser API — all with fakes, no browser or network involved.
"""

from __future__ import annotations

import logging

import pytest

from app.core.config import Settings
from app.scraper.network_policy import (
    DEFAULT_CAPTURE_MAX_BODY_BYTES,
    DEFAULT_CAPTURE_MAX_ENTRIES,
    CaptureOptions,
    DomainBlocklist,
    NetworkCaptureCollector,
    is_sensitive_header,
    parse_capture_options,
    parse_request_policy,
)
from app.scraper.normalizer import make_cache_key

PUBLIC_URL = "https://example.com/page"


@pytest.fixture(autouse=True)
def _no_dns_security(monkeypatch):
    """Keep the SSRF policy honest but resolver-free for unit tests.

    Private/localhost hosts are still rejected (the behaviour under test);
    everything else is allowed without a DNS lookup the unit tests must not
    perform.
    """
    from urllib.parse import urlparse

    def fake_safe(url, block_private_ips=True, block_localhost=True, **kwargs):
        if not url:
            return False
        host = (urlparse(url).hostname or "").lower()
        if block_localhost and host in {"localhost", "127.0.0.1", "::1", "[::1]"}:
            return False
        if block_private_ips and (
            host.startswith("169.254.")
            or host.startswith("10.")
            or host.startswith("192.168.")
            or host.startswith("0.")
        ):
            return False
        return True

    monkeypatch.setattr("app.core.security.is_safe_url", fake_safe)


# ------------------------------------------------------------------ blocklist


def test_bundled_blocklist_loads_and_covers_common_ad_domains():
    blocklist = DomainBlocklist.bundled()
    assert len(blocklist) > 10
    assert "doubleclick.net" in blocklist.domains


def test_matches_exact_subdomain_and_not_lookalikes():
    blocklist = DomainBlocklist(frozenset({"doubleclick.net"}))
    assert blocklist.matches("doubleclick.net")
    assert blocklist.matches("stats.DOUBLECLICK.net")  # case-insensitive
    assert blocklist.matches("cdn.ads.doubleclick.net")  # deep subdomain
    # Boundary safety — character prefixes of a blocked domain must not match.
    assert not blocklist.matches("notdoubleclick.net")
    assert not blocklist.matches("doubleclick.net.evil.com")
    assert not blocklist.matches("")


def test_from_file_and_env_override(tmp_path, monkeypatch):
    custom = tmp_path / "blocklist.txt"
    custom.write_text("# comment\nads.example.com\ntracker.org\n", encoding="utf-8")
    blocklist = DomainBlocklist.from_file(custom)
    assert blocklist.domains == frozenset({"ads.example.com", "tracker.org"})

    monkeypatch.setenv("SCRAPER_BROWSER_AD_BLOCKLIST_PATH", str(custom))
    assert DomainBlocklist.from_settings(None).domains == blocklist.domains


def test_missing_custom_file_fails_but_missing_bundled_falls_back(tmp_path):
    with pytest.raises(ValueError, match="not readable"):
        DomainBlocklist.from_file(tmp_path / "nope.txt")
    # A missing *bundled* list degrades to an empty list (ad blocking off).
    empty = DomainBlocklist(frozenset())
    assert not empty.matches("doubleclick.net")


def test_missing_bundled_blocklist_warns_once(tmp_path, monkeypatch, caplog):
    # The warning fires on every blocklist load; unthrottled it filled the
    # journal with thousands of lines (2026-12-20/21).  It must be logged
    # at most once per process while behaviour stays unchanged.
    import app.scraper.network_policy as network_policy

    monkeypatch.setattr(network_policy, "_BUNDLED_BLOCKLIST", tmp_path / "missing.txt")
    monkeypatch.setattr(network_policy, "_bundled_blocklist_missing_warned", False)

    with caplog.at_level(logging.WARNING, logger="scraper-api.network_policy"):
        first = DomainBlocklist.bundled()
        second = DomainBlocklist.bundled()

    assert len(first) == 0
    assert len(second) == 0
    warnings = [
        record for record in caplog.records if "Bundled ad blocklist missing" in record.getMessage()
    ]
    assert len(warnings) == 1


# ------------------------------------------------------------------ policy


def test_request_policy_patterns_include_subdomains():
    blocklist = DomainBlocklist(frozenset({"ads.example.com"}))
    policy = parse_request_policy(
        {"block_ads": True, "block_domains": ["Tracker.Example", "ads.example.com"]},
        blocklist,
    )
    assert policy.is_active
    patterns = policy.blocked_url_patterns()
    assert "*://*.tracker.example/*" in patterns
    assert "*://tracker.example/*" in patterns
    # The bundled/listed ad domains are folded in when block_ads is on.
    assert "*://*.ads.example.com/*" in patterns


def test_request_policy_inactive_by_default():
    policy = parse_request_policy(None, DomainBlocklist.bundled())
    assert not policy.is_active
    assert policy.blocked_url_patterns() == []


def test_unsupported_resources_are_reported_not_dropped_silently():
    policy = parse_request_policy(
        {"block_domains": ["a.example"], "block_resources": ["image", "media"]},
        DomainBlocklist.bundled(),
    )
    assert policy.block_resources == ("image", "media")
    unsupported = policy.unsupported_resources(honoured=("image",))
    assert unsupported == ["media"]


# ------------------------------------------------------------------ capture


def test_capture_defaults_and_parsing():
    options = parse_capture_options({"capture_requests": True})
    assert options.is_active
    assert options.resource_types == ("xhr", "fetch")
    assert options.max_entries == DEFAULT_CAPTURE_MAX_ENTRIES
    assert options.max_body_bytes == DEFAULT_CAPTURE_MAX_BODY_BYTES
    assert not parse_capture_options(None).is_active


def test_collector_filters_private_urls_and_unsafe_hosts():
    collector = NetworkCaptureCollector(CaptureOptions(enabled=True))
    assert collector.record(url="http://127.0.0.1/admin") is False
    assert collector.record(url="http://169.254.169.254/latest/meta-data") is False
    assert collector.record(url="") is False
    assert collector.to_list() == []


def test_collector_keeps_text_bodies_and_caps_them():
    collector = NetworkCaptureCollector(CaptureOptions(enabled=True, max_body_bytes=10))
    collector.record(
        url="https://api.example.com/data",
        method="post",
        status=200,
        content_type="application/json; charset=utf-8",
        body="0123456789abcdef",
    )
    (entry,) = collector.to_list()
    assert entry["body"] == "0123456789"
    assert entry["body_truncated"] is True
    assert entry["content_type"] == "application/json"  # parameters stripped
    assert entry["method"] == "POST"


def test_collector_drops_binary_and_unknown_content_type_bodies():
    """Entries stay visible (the call happened) but their bodies are only
    captured for textual content types."""
    collector = NetworkCaptureCollector(CaptureOptions(enabled=True))
    collector.record(
        url="https://cdn.example.com/blob",
        content_type="image/png",
        body="\x89PNG-binary",
    )
    collector.record(
        url="https://cdn.example.com/unknown",
        content_type="",
        body="x" * 100,
    )
    entries = collector.to_list()
    assert len(entries) == 2
    assert all(entry["body"] is None for entry in entries)


def test_collector_entry_cap_marks_truncation():
    collector = NetworkCaptureCollector(
        CaptureOptions(enabled=True, max_entries=2, max_body_bytes=0)
    )
    assert collector.record(url="https://api.example.com/1") is True
    assert collector.record(url="https://api.example.com/2") is True
    assert collector.record(url="https://api.example.com/3") is False
    assert collector.truncated is True
    assert len(collector.to_list()) == 2


def test_collector_url_contains_requires_all_substrings():
    collector = NetworkCaptureCollector(CaptureOptions(enabled=True, url_contains=("api", "v2")))
    assert collector.record(url="https://x.example/api/v2/items") is True
    assert collector.record(url="https://x.example/api/v1/items") is False


def test_collector_resource_type_filter():
    collector = NetworkCaptureCollector(CaptureOptions(enabled=True, resource_types=("xhr",)))
    assert collector.record(url="https://x.example/a", resource_type="xhr") is True
    assert collector.record(url="https://x.example/b", resource_type="fetch") is False


def test_captured_entries_never_carry_headers():
    collector = NetworkCaptureCollector(CaptureOptions(enabled=True))
    collector.record(url="https://api.example.com/data", status=200)
    (entry,) = collector.to_list()
    assert "headers" not in entry
    assert set(entry) == {
        "url",
        "method",
        "status",
        "content_type",
        "resource_type",
        "body",
        "body_truncated",
    }


def test_sensitive_header_detection():
    assert is_sensitive_header("Authorization")
    assert is_sensitive_header("cookie")
    assert is_sensitive_header("Set-Cookie")
    assert not is_sensitive_header("Content-Type")


# ------------------------------------------------------------------ cache key


def test_cache_key_folds_blocking_and_capture_options():
    base = make_cache_key(PUBLIC_URL)
    blocked = make_cache_key(PUBLIC_URL, fetch_options={"block_ads": True})
    captured = make_cache_key(PUBLIC_URL, fetch_options={"capture": True})
    assert base != blocked != captured
    # Order-independent folding.
    assert make_cache_key(PUBLIC_URL, fetch_options={"a": 1, "b": 2}) == make_cache_key(
        PUBLIC_URL, fetch_options={"b": 2, "a": 1}
    )


# ------------------------------------------------------------------ schemas


def test_scrape_request_defaults_do_not_change_existing_behaviour():
    from app.schemas.scrape import ScrapeRequest

    request = ScrapeRequest(url=PUBLIC_URL)
    assert request.block.block_ads is False
    assert request.block.block_domains == []
    assert request.block.block_resources == []
    assert request.capture.capture_requests is False
    assert request.capture.resource_types == ["xhr", "fetch"]


def test_block_and_capture_validators_reject_unknown_values():
    from app.schemas.scrape import BlockConfig, CaptureConfig

    with pytest.raises(ValueError):
        BlockConfig(block_resources=["video"])
    with pytest.raises(ValueError):
        CaptureConfig(resource_types=["websocket"])


# ------------------------------------------------------------------ scraper service


def _scraper_service(settings: Settings, backend):
    from app.cache import create_cache
    from app.scraper.service import ScraperService

    service = ScraperService(settings=settings, cache=create_cache(settings))
    service._browser_backend = backend
    return service


def _browser_settings() -> Settings:
    return Settings(
        api_key="***",
        cache_backend="memory",
        security_block_private_ips=False,  # PUBLIC_URL stays fetchable in tests
        cache_default_ttl_seconds=3600,
    )


async def test_scrape_browser_forwards_blocking_and_capture_to_backend():
    from tests.fakes import FakeBrowserBackend, ok_fetch

    backend = FakeBrowserBackend("botasaurus")
    backend._fetch_result = ok_fetch(PUBLIC_URL, backend="botasaurus")
    service = _scraper_service(_browser_settings(), backend)

    await service.scrape(
        url=PUBLIC_URL,
        mode="browser",
        block_config={"block_ads": True, "block_resources": ["image"]},
        capture_config={"capture_requests": True},
    )

    assert len(backend.calls) == 1
    kwargs = backend.last_kwargs
    assert kwargs["block_patterns"] and kwargs["block_patterns"][0].startswith("*://*.")
    assert kwargs["block_resources"] == ["image"]
    assert kwargs["capture_options"]["capture_requests"] is True


async def test_scrape_response_surfaces_warnings_and_captured_requests():
    from app.scraper.http_fetcher import FetchResult
    from tests.fakes import FakeBrowserBackend

    result = FetchResult(
        html="<html><body>" + "content " * 60 + "</body></html>",
        status_code=200,
        final_url=PUBLIC_URL,
        headers={},
        warnings=["camofox backend cannot block requests; options were ignored."],
        network_requests=[
            {
                "url": "https://api.example.com/data",
                "method": "GET",
                "status": 200,
                "content_type": "application/json",
                "resource_type": "xhr",
                "body": "{}",
                "body_truncated": False,
            }
        ],
    )
    backend = FakeBrowserBackend("camofox")
    backend._fetch_result = result
    service = _scraper_service(_browser_settings(), backend)

    response = await service.scrape(
        url=PUBLIC_URL,
        mode="browser",
        block_config={"block_ads": True},
        capture_config={"capture_requests": True},
    )

    assert response["warnings"] == ["camofox backend cannot block requests; options were ignored."]
    assert response["network_requests"][0]["url"] == "https://api.example.com/data"


async def test_blocking_options_change_the_cache_key():
    from tests.fakes import FakeBrowserBackend, ok_fetch

    backend = FakeBrowserBackend("botasaurus")
    backend._fetch_result = ok_fetch(PUBLIC_URL, backend="botasaurus")
    service = _scraper_service(_browser_settings(), backend)

    plain = await service.scrape(url=PUBLIC_URL, mode="browser")
    blocked = await service.scrape(url=PUBLIC_URL, mode="browser", block_config={"block_ads": True})
    # Different options must not share a cache entry.
    assert plain["metadata"]["cache_key"] != blocked["metadata"]["cache_key"]
    assert len(backend.calls) == 2


async def test_cached_hit_with_capture_warns_no_capture_data():
    from tests.fakes import FakeBrowserBackend, ok_fetch

    backend = FakeBrowserBackend("botasaurus")
    backend._fetch_result = ok_fetch(PUBLIC_URL, backend="botasaurus")
    service = _scraper_service(_browser_settings(), backend)

    capture = {"capture_requests": True}
    await service.scrape(url=PUBLIC_URL, mode="browser", capture_config=capture)
    second = await service.scrape(
        url=PUBLIC_URL, mode="browser", capture_config=capture, force_refresh=False
    )
    assert second["from_cache"] is True
    assert any("cache" in warning for warning in second["warnings"])


async def test_blocking_metrics_count_per_backend():
    from app.metrics.prometheus import MetricsCollector
    from tests.fakes import FakeBrowserBackend, ok_fetch

    metrics = MetricsCollector()
    backend = FakeBrowserBackend("botasaurus")
    backend._fetch_result = ok_fetch(PUBLIC_URL, backend="botasaurus")
    service = _scraper_service(_browser_settings(), backend)

    import app.scraper.service as service_module

    original = service_module.get_metrics
    service_module.get_metrics = lambda: metrics
    try:
        await service.scrape(url=PUBLIC_URL, mode="browser", block_config={"block_ads": True})
        await service.scrape(
            url=PUBLIC_URL,
            mode="browser",
            capture_config={"capture_requests": True},
            force_refresh=True,
        )
    finally:
        service_module.get_metrics = original

    assert metrics.get("browser_block_requests_total", backend="botasaurus") == 1
    assert metrics.get("browser_network_capture_total", backend="botasaurus") == 1


# ------------------------------------------------------------------ metrics docs


def test_prometheus_exposes_blocking_metrics():
    from app.metrics.prometheus import MetricsCollector

    metrics = MetricsCollector()
    metrics.inc("browser_block_requests_total", backend="botasaurus")
    metrics.inc("browser_network_capture_total", backend="botasaurus")
    text = metrics.render()
    assert 'browser_block_requests_total{backend="botasaurus"} 1' in text
    assert 'browser_network_capture_total{backend="botasaurus"} 1' in text


# ------------------------------------------------------------------ browser API


def _fake_provider():
    from tests.test_agent_browser_service import FakeProvider

    return FakeProvider()


def _browser_svc(provider, **overrides):
    from tests.test_agent_browser_service import _svc

    return _svc(provider, **overrides)


async def _open_tab(svc, profile="alice"):
    session = await svc.create_session(profile)
    tab = await svc.create_tab(profile, session.session_id)
    return session, tab


async def test_browser_network_requests_reads_and_filters_capture():
    from app.browser.providers.base import ProviderEvaluateResult
    from tests.test_agent_browser_service import FakeProvider

    class CapturingProvider(FakeProvider):
        async def evaluate(self, *args, **kwargs):
            expression = args[2] if len(args) > 2 else kwargs.get("expression")
            if "__scraperCapture" in str(expression):
                return ProviderEvaluateResult(
                    ok=True,
                    result=[
                        {
                            "url": "https://api.example.com/data",
                            "method": "GET",
                            "status": 200,
                            "content_type": "application/json",
                            "resource_type": "xhr",
                            "body": '{"ok":true}',
                        },
                        {
                            "url": "https://api.example.com/other",
                            "method": "GET",
                            "status": 200,
                        },
                        {"headers": {"Cookie": "secret"}},  # malformed → skipped
                    ],
                    result_type="array",
                )
            return ProviderEvaluateResult(ok=True, result=True, result_type="boolean")

    provider = CapturingProvider()
    svc = _browser_svc(provider, agent_browser_allow_evaluate=True)
    session, tab = await _open_tab(svc)

    data = await svc.network_requests(
        "alice", session.session_id, tab.tab_id, url_contains=["api.example"]
    )
    assert [entry["url"] for entry in data["entries"]] == [
        "https://api.example.com/data",
        "https://api.example.com/other",
    ]
    assert data["truncated"] is False


async def test_browser_capture_requires_evaluate_capability():
    provider = _fake_provider()
    svc = _browser_svc(provider, agent_browser_allow_evaluate=False)
    session, tab = await _open_tab(svc)

    from app.core.errors import EvaluateDisabledError

    with pytest.raises(EvaluateDisabledError):
        await svc.network_requests("alice", session.session_id, tab.tab_id)


async def test_navigate_spy_installation_is_best_effort():
    """A failing evaluate must never break navigation or tab creation."""
    from app.browser.providers.base import ProviderError
    from tests.test_agent_browser_service import FakeProvider

    class BrokenEvaluateProvider(FakeProvider):
        async def evaluate(self, *args, **kwargs):
            raise ProviderError("spy install failed")

    provider = BrokenEvaluateProvider()
    svc = _browser_svc(provider, agent_browser_allow_evaluate=True)
    session = await svc.create_session("alice")
    tab = await svc.create_tab("alice", session.session_id, url="https://example.com/page")
    assert tab.tab_id


async def test_tab_creation_installs_capture_spy_when_evaluate_enabled():
    from tests.test_agent_browser_service import FakeProvider

    class RecordingProvider(FakeProvider):
        def __init__(self, **kwargs) -> None:
            super().__init__(**kwargs)
            self.expressions: list[str] = []

        async def evaluate(self, *args, **kwargs):
            expression = args[2] if len(args) > 2 else kwargs.get("expression")
            self.expressions.append(str(expression))
            from app.browser.providers.base import ProviderEvaluateResult

            return ProviderEvaluateResult(ok=True, result=True, result_type="boolean")

    provider = RecordingProvider()
    svc = _browser_svc(provider, agent_browser_allow_evaluate=True)
    session = await svc.create_session("alice")
    await svc.create_tab("alice", session.session_id, url="https://example.com/page")

    assert any("__scraperCapture" in expression for expression in provider.expressions)


async def test_navigate_installs_capture_spy_when_evaluate_enabled():
    from tests.test_agent_browser_service import FakeProvider

    class RecordingProvider(FakeProvider):
        def __init__(self, **kwargs) -> None:
            super().__init__(**kwargs)
            self.expressions: list[str] = []

        async def evaluate(self, *args, **kwargs):
            expression = args[2] if len(args) > 2 else kwargs.get("expression")
            self.expressions.append(str(expression))
            from app.browser.providers.base import ProviderEvaluateResult

            return ProviderEvaluateResult(ok=True, result=True, result_type="boolean")

    provider = RecordingProvider()
    svc = _browser_svc(provider, agent_browser_allow_evaluate=True)
    session = await svc.create_session("alice")
    tab = await svc.create_tab("alice", session.session_id)
    provider.expressions.clear()

    await svc.navigate("alice", session.session_id, tab.tab_id, "https://example.com/page")

    assert any("__scraperCapture" in expression for expression in provider.expressions)


async def test_no_spy_when_evaluate_disabled():
    from tests.test_agent_browser_service import FakeProvider

    class RecordingProvider(FakeProvider):
        def __init__(self, **kwargs) -> None:
            super().__init__(**kwargs)
            self.expressions: list[str] = []

        async def evaluate(self, *args, **kwargs):
            self.expressions.append(str(args[2] if len(args) > 2 else kwargs.get("expression")))
            from app.browser.providers.base import ProviderEvaluateResult

            return ProviderEvaluateResult(ok=True, result=True, result_type="boolean")

    provider = RecordingProvider()
    svc = _browser_svc(provider, agent_browser_allow_evaluate=False)
    session = await svc.create_session("alice")
    await svc.create_tab("alice", session.session_id, url="https://example.com/page")

    assert provider.expressions == []
