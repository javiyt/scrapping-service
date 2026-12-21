"""FastAPI route definitions for the scraper API."""

import asyncio
import datetime
import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError

from app.api.dependencies import (
    get_auth_context,
    get_cache,
    get_crawl_store,
    get_effective_settings,
    get_expose_profile,
    get_job_service,
    get_scraper,
    get_search_cache,
    get_settings,
    get_transcript_cache,
    verify_api_key,
)
from app.auth.models import AuthContext
from app.cache.contract import CacheBackend
from app.cache.crawl_store import CrawlStore
from app.cache.factory import cache_backend_label
from app.cache.models import CacheCleanupResult, CacheVacuumResult
from app.core.config import Settings
from app.core.errors import ScraperError
from app.jobs.models import Job, JobListResponse, JobResponse
from app.jobs.service import JobService
from app.metrics.prometheus import MetricsCollector, get_metrics
from app.plugins.loader import sanitize_plugin_reason
from app.schemas.crawl import (
    CrawlCancelResponse,
    CrawlJobResponse,
    CrawlPage,
    CrawlPageListResponse,
    CrawlRequest,
    CrawlResumeRequest,
    CrawlResumeResponse,
)
from app.schemas.health import HealthResponse, ReadinessResponse
from app.schemas.scrape import (
    BatchItem,
    BatchScrapeRequest,
    BatchScrapeResponse,
    CacheCleanupRequest,
    CacheStats,
    PurgeResponse,
    ScrapeRequest,
    ScrapeResponse,
    V2ScrapeRequest,
    V2ScrapeResponse,
)
from app.schemas.search import (
    SearchApiResponse,
    SearchCapabilitiesResponse,
    SearchRequest,
)
from app.schemas.transcript import TranscriptApiResponse, TranscriptQueryParams
from app.scraper.crawler import CrawlState, CrawlSummary
from app.scraper.response_processing import format_scrape_content, process_scrape_response
from app.scraper.service import ScraperService
from app.search import SearchCache, SearchCapabilities
from app.transcript.cache import TranscriptCache
from app.version import __version__

logger = logging.getLogger("scraper-api.routes")


# ------------------------------------------------------------------- helpers


def _maybe_add_auth_profile(
    result: dict,
    auth_context: AuthContext | None,
    expose_profile: bool,
) -> dict:
    """Add ``auth_profile`` to the result metadata if configured."""
    if expose_profile and auth_context is not None:
        metadata = dict(result.get("metadata", {}))
        metadata["auth_profile"] = auth_context.profile_name
        return {**result, "metadata": metadata}
    return result


# ------------------------------------------------------------------- router

router = APIRouter(dependencies=[Depends(verify_api_key)])

# Public endpoints (no auth) — see also the auth dependency exception for /health.
health_router = APIRouter()

# Plugin management endpoints
plugins_router = APIRouter(dependencies=[Depends(verify_api_key)])


# ================================================================ /health


async def _search_health_report(search_cache: SearchCache) -> dict[str, Any]:
    """Build the ``search`` section of the deep health report.

    Reports whether search is configured, the result-cache policy, the
    enabled providers (in routing priority order), per-provider
    availability, and provider diagnostics (e.g. the SearXNG ``/config``
    discovery state).  Availability comes from the router's bounded
    capabilities probe; diagnostics are a zero-I/O read of cached provider
    state.  A down provider degrades the reported ``status`` but never
    fails the overall check — external search backends must not gate the
    service's restart policy.
    """
    router = search_cache.router
    providers: list[dict[str, Any]] = []
    for provider in router.ordered_candidates():
        caps = await router.probe_capabilities(provider)
        entry: dict[str, Any] = {
            "name": provider.name,
            "available": bool(caps.available) if caps is not None else False,
            "probe": "ok" if caps is not None else "failed",
        }
        diagnostics = getattr(provider, "diagnostics", None)
        if callable(diagnostics):
            entry.update(diagnostics())
        providers.append(entry)

    if not providers:
        status = "no providers configured"
    elif any(entry["available"] for entry in providers):
        status = "ok"
    else:
        status = "degraded (no provider available)"

    return {
        "status": status,
        "configured": True,
        "cache_enabled": search_cache.config.enabled,
        "providers": providers,
    }


async def _camofox_health_report(request: Request, settings: Settings | None) -> dict[str, Any]:
    """Build the ``camofox`` section of the deep health report.

    Probes the external Camofox service with its cheap, unauthenticated
    ``GET /health`` (no browser tab is created, no credentials sent) and
    reports reachability plus the service-reported pool state.

    External-service reachability is *reported but non-fatal*: a down
    Camofox never fails the overall check, so the container restart policy
    never depends on the external service.  The entry is only emitted when
    the ``camofox`` client is enabled in the configuration.
    """
    if settings is None:
        return {"status": "not configured"}
    client = getattr(request.app.state, "camofox_client", None)
    if client is None:
        return {"status": "disabled"}
    probe = await client.probe_health()
    return {
        "status": "ok" if probe.available else "unreachable",
        "reason": probe.reason,
        "version": probe.version,
        "browser_connected": probe.browser_connected,
        "pool_size": probe.pool_size,
    }


async def _scrapling_health_report(request: Request, settings: Settings | None) -> dict[str, Any]:
    """Build the ``scrapling`` section of the deep health report.

    Probes the external Scrapling MCP service with its cheap ``initialize``
    handshake (no URL is fetched, no browser page is loaded).  Like Camofox,
    reachability is *reported but non-fatal*: a down Scrapling never fails
    the overall check (it is an optional fallback backend), but it is
    surfaced as **degraded, not unready** (ticket #184).  The entry is only
    probed when the Scrapling client is enabled in the configuration.
    """
    if settings is None:
        return {"status": "not configured"}
    client = getattr(request.app.state, "scrapling_client", None)
    if client is None:
        return {"status": "disabled"}
    probe = await client.probe_health()
    return {
        "status": "ok" if probe.available else "unreachable",
        "reason": probe.reason,
        "server": probe.server_name,
        "version": probe.server_version,
    }


async def _transcript_health_report(request: Request) -> dict[str, Any]:
    """Build the ``transcript`` section of the deep health report.

    Mirrors :func:`_search_health_report`: reports the transcript
    subsystem — result-cache policy, the enabled providers (in routing
    priority order), per-provider availability, and provider
    diagnostics (zero-I/O reads of cached provider state).

    Availability comes from the router's bounded health probe — for the
    Camofox provider that is the cheap Camofox ``/health`` probe (no
    YouTube request is ever made), and for library-backed providers it
    is the in-process check that the library is importable.  A down
    provider degrades the reported ``status`` but never fails the
    overall check — external transcript backends must not gate the
    service's restart policy.
    """
    transcript_cache = request.app.state.transcript_cache
    router = transcript_cache.router
    providers: list[dict[str, Any]] = []
    for provider in router.ordered_candidates():
        health = await router.probe_health(provider)
        entry: dict[str, Any] = {
            "name": provider.name,
            "available": bool(health.available) if health is not None else False,
            "probe": "ok" if health is not None else "failed",
        }
        if health is not None and health.reason:
            entry["reason"] = health.reason
        diagnostics = getattr(provider, "diagnostics", None)
        if callable(diagnostics):
            entry.update(diagnostics())
        providers.append(entry)

    if not providers:
        status = "no providers configured"
    elif any(entry["available"] for entry in providers):
        status = "ok"
    else:
        status = "degraded (no provider available)"

    return {
        "status": status,
        "configured": True,
        "cache_enabled": transcript_cache.config.enabled,
        "providers": providers,
    }


@health_router.get("/health", response_model=HealthResponse, tags=["Health"])
async def health(settings: Settings = Depends(get_settings)):
    """Liveness check.  Always returns 200 when the service is running.

    Deliberately I/O-free: it never touches the cache or any external
    dependency (including search providers), so liveness stays cheap.  It
    does report the *configured* cache backend name (config only, no I/O);
    the backend's live status is reported by ``/health/deep`` and
    ``/ready`` instead (ticket #168).
    """
    return HealthResponse(cache_backend=cache_backend_label(settings))


async def _plugins_health_report(request: Request) -> dict[str, Any]:
    """Report plugin subsystem health from load result."""
    load_result = getattr(request.app.state, "plugin_load_result", None)
    if load_result is None:
        return {"status": "not_loaded", "message": "Plugin loading skipped or not yet completed"}

    plugins_info: list[dict[str, Any]] = []
    loaded = getattr(load_result, "loaded", []) or []
    failed = getattr(load_result, "failed", []) or []
    skipped = getattr(load_result, "skipped", []) or []

    for entry in loaded:
        metadata = getattr(entry, "metadata", None)
        if metadata is None:
            plugins_info.append({"name": getattr(entry, "name", "unknown"), "status": "loaded"})
        else:
            plugins_info.append(
                {
                    "name": metadata.get("name", "unknown"),
                    "version": metadata.get("version", "unknown"),
                    "status": metadata.get("status", "loaded"),
                }
            )

    for entry in failed:
        metadata = getattr(entry, "metadata", None)
        if metadata is None:
            plugins_info.append(
                {
                    "name": getattr(entry, "name", "unknown"),
                    "status": "failed",
                    "reason": sanitize_plugin_reason(getattr(entry, "reason", "unknown failure")),
                }
            )
        else:
            plugins_info.append(
                {
                    "name": metadata.get("name", "unknown"),
                    "version": metadata.get("version", "unknown"),
                    "status": "failed",
                    "reason": sanitize_plugin_reason(
                        metadata.get("reason", getattr(entry, "reason", "unknown failure"))
                    ),
                }
            )

    for entry in skipped:
        plugins_info.append(
            {
                "name": entry.get("name", "unknown"),
                "status": "disabled",  # Map skipped to disabled
                "reason": sanitize_plugin_reason(entry.get("reason", "unknown")),
            }
        )

    return {
        "status": "ok" if not failed else "degraded",
        "loaded": len(loaded),
        "failed": len(failed),
        "disabled": len(skipped),
        "plugins": plugins_info,
    }


@health_router.get("/health/deep", response_model=ReadinessResponse, tags=["Health"])
async def deep_health(request: Request):
    """Deep health check for container restart policy.

    Verifies internal dependencies and recent scrape error patterns. This is
    intentionally separate from /health so cheap liveness checks still work.

    The ``search`` check reports the search subsystem: result-cache policy,
    enabled providers (with per-provider availability and diagnostics, e.g.
    the SearXNG ``/config`` discovery state), and the Camofox reachability
    probe (``checks.camofox``).  The ``transcript`` check reports the
    transcript subsystem the same way.  The ``browser_backends`` check
    reports browser-only degradation (consecutive failures with no usable
    browser result) derived from real traffic — it never probes external
    sites itself.  External backends are *reported but
    non-fatal*: a down SearXNG or Camofox is surfaced in the report but does
    not fail the check.  Consecutive scrape errors are likewise *degraded,
    not fatal* — they are traffic-driven, so restarting cannot fix them.
    Only local infrastructure problems (missing cache or
    missing search subsystem) fail it, so the restart policy never depends
    on an external service.
    """
    checks: dict[str, Any] = {}
    ok = True
    degraded = False

    settings: Settings | None = getattr(request.app.state, "settings", None)
    if settings is None:
        try:
            settings = get_settings()
            checks["config"] = "ok"
        except Exception as exc:
            checks["config"] = f"error: {exc}"
            ok = False
    else:
        checks["config"] = "ok"

    cache: CacheBackend | None = getattr(request.app.state, "cache", None)
    if cache is None:
        checks["cache"] = "unavailable"
        ok = False
    else:
        # Report the active backend and its live status.  A backend outage
        # is *degraded, not unready* (ticket #168): the cache is best
        # effort — reads degrade to misses — so the restart probe must not
        # fail (and restart the container) because Redis is down.
        cache_health = cache.health()
        checks["cache_backend"] = cache_health.get("backend", "unknown")
        status = cache_health.get("status", "unknown")
        if status == "ok":
            checks["cache"] = "ok"
        else:
            checks["cache"] = f"degraded ({status})"
            degraded = True

    metrics = get_metrics()
    snapshot = metrics.health_snapshot()
    consecutive_errors = int(snapshot["consecutive_scrape_errors"])
    threshold = settings.health_max_consecutive_scrape_errors if settings is not None else 5
    checks["consecutive_scrape_errors"] = consecutive_errors
    checks["max_consecutive_scrape_errors"] = threshold
    checks["last_scrape_error_at"] = snapshot["last_scrape_error_at"]
    checks["last_scrape_success_at"] = snapshot["last_scrape_success_at"]

    if consecutive_errors >= threshold:
        # Traffic-driven error bursts are *degraded, not unready*: the
        # restart policy must not depend on upstream behaviour (the
        # 2026-12-20 incident — an upstream IPv6 blackhole pushed this
        # counter past the threshold and Podman's healthcheck killed the
        # container, discarding warm state without fixing anything).
        checks["scrape_errors"] = "degraded: too_many_consecutive_errors"
        degraded = True
    else:
        checks["scrape_errors"] = "ok"

    # Browser backends — a browser-only failure signal. HTTP-only scrapes
    # that keep succeeding reset the global counter above, which hid the
    # 2026-12-20 camofox outage for hours (every browser fetch failed while
    # plain-HTTP sources kept ``consecutive_scrape_errors`` at zero).
    # Reported as degraded, never fatal: the restart policy must not depend
    # on external browser backends.
    browser_consecutive = int(snapshot.get("consecutive_browser_errors", 0))
    browser_threshold = (
        settings.health_max_consecutive_browser_errors if settings is not None else 5
    )
    checks["consecutive_browser_errors"] = browser_consecutive
    checks["max_consecutive_browser_errors"] = browser_threshold
    checks["last_browser_error_at"] = snapshot.get("last_browser_error_at")
    checks["last_browser_success_at"] = snapshot.get("last_browser_success_at")
    if browser_consecutive >= browser_threshold:
        checks["browser_backends"] = "degraded: consecutive browser backend failures"
        degraded = True
        logger.warning(
            "Browser backends degraded: %d consecutive browser failures "
            "(threshold %d); last error at %s",
            browser_consecutive,
            browser_threshold,
            snapshot.get("last_browser_error_at"),
        )
    else:
        checks["browser_backends"] = "ok"

    # Search subsystem — reported, non-fatal for external provider backends.
    # (A missing subsystem is a local configuration problem: fatal.)
    search_cache = getattr(request.app.state, "search_cache", None)
    if search_cache is None:
        checks["search"] = "unavailable"
        ok = False
    else:
        checks["search"] = await _search_health_report(search_cache)

    # Camofox (external browser service) — reported, non-fatal.
    checks["camofox"] = await _camofox_health_report(request, settings)

    # Scrapling (external MCP browser service, ticket #184) — reported,
    # non-fatal, but an outage degrades the overall status (degraded, not
    # unready): it is an optional fallback backend, so the restart policy
    # must never depend on it.
    scrapling_report = await _scrapling_health_report(request, settings)
    checks["scrapling"] = scrapling_report
    if scrapling_report.get("status") == "unreachable":
        degraded = True

    # Transcript subsystem — reported, non-fatal for external provider
    # backends.  A *missing* transcript cache is never fatal: the
    # application lifespan always builds one at startup, so a missing one
    # means the caller (usually a search-only test fixture) replaced or
    # removed ``app.state`` without a transcript stack.  Only missing
    # *core* subsystems (cache, search) fail the check — external
    # backends and optional subsystems are surfaced, not fatal.
    transcript_cache = getattr(request.app.state, "transcript_cache", None)
    if transcript_cache is None:
        checks["transcript"] = "unavailable"
    else:
        checks["transcript"] = await _transcript_health_report(request)

    # Plugin subsystem — reported, non-fatal.
    checks["plugins"] = await _plugins_health_report(request)

    response = ReadinessResponse(status="ok" if ok and not degraded else "degraded", checks=checks)
    if ok:
        return response
    return JSONResponse(status_code=503, content=response.model_dump())


# ================================================================= /ready


@router.get("/ready", response_model=ReadinessResponse, tags=["Health"])
async def readiness(
    request: Request,
    settings: Settings = Depends(get_settings),
    cache: CacheBackend = Depends(get_cache),
):
    """Readiness probe — verifies config, cache, and scraper are all initialised."""
    checks: dict[str, str] = {}
    ok = True
    degraded = False

    # Config loaded?
    if settings is None:
        checks["config"] = "unavailable"
        ok = False
    else:
        checks["config"] = "ok"

    # Cache reachable?  Report the active backend and its live status via
    # the contract's ``health()`` (never raises).  A backend outage is
    # *degraded, not unready* (ticket #168): cache reads degrade to misses,
    # so the service keeps serving.
    try:
        cache_health = cache.health()
        checks["cache_backend"] = cache_health.get("backend", "unknown")
        if cache_health.get("status") == "ok":
            checks["cache"] = "ok"
        else:
            checks["cache"] = f"degraded ({cache_health.get('status', 'unknown')})"
            degraded = True
    except Exception as exc:
        checks["cache"] = f"error: {exc}"
        degraded = True

    # Scrapling (external MCP browser service, ticket #184) — an outage is
    # *degraded, not unready*: it is an optional fallback backend, so the
    # readiness probe must not fail (and restart traffic) because it is down.
    scrapling_report = await _scrapling_health_report(request, settings)
    scrapling_status = scrapling_report.get("status", "disabled")
    if scrapling_status == "ok":
        checks["scrapling"] = "ok"
    elif scrapling_status == "unreachable":
        checks["scrapling"] = "degraded (unreachable)"
        degraded = True
    else:
        checks["scrapling"] = str(scrapling_status)

    checks["version"] = __version__

    if not ok or degraded:
        return ReadinessResponse(status="degraded", checks=checks)
    return ReadinessResponse(status="ok", checks=checks)


# =============================================================== /metrics


@router.get("/metrics", tags=["Monitoring"])
async def metrics():
    """Prometheus-style text metrics."""
    collector = get_metrics()
    return collector.render()


# ============================================================== /v1/scrape


@router.post("/v1/scrape", response_model=ScrapeResponse, tags=["Scrape"])
async def scrape_url(
    request: ScrapeRequest,
    scraper: ScraperService = Depends(get_scraper),
    metrics_collector: MetricsCollector = Depends(get_metrics),
    settings: Settings = Depends(get_settings),
    auth_context: AuthContext | None = Depends(get_auth_context),
    expose_profile: bool = Depends(get_expose_profile),
):
    """Scrape a single URL and return its rendered HTML."""
    metrics_collector.inc("scrape_requests_total")
    start = time.monotonic()

    try:
        # Determine effective mode: request explicit > profile overrides > global.
        result = await scraper.scrape(
            url=request.url,
            mode=request.mode,
            cache_ttl_seconds=request.cache_ttl_seconds,
            force_refresh=request.force_refresh,
            wait_until=request.wait_until,
            wait_selector=request.wait_selector,
            timeout_seconds=request.timeout_seconds,
            scroll_config=request.scroll.model_dump(),
            debug_config=request.debug.model_dump(),
            proxy_config=request.proxy.model_dump(),
            cookie_config=request.cookies.model_dump(),
            header_config=request.headers.model_dump(),
            impersonate=request.impersonate,
            block_config=request.block.model_dump(),
            capture_config=request.capture.model_dump(),
            browser_backend=request.browser_backend,
        )

        elapsed = int((time.monotonic() - start) * 1000)
        metrics_collector.inc("scrape_success_total")
        metrics_collector.mark_scrape_success()
        metrics_collector.observe_latency(elapsed)

        if result.get("from_cache"):
            # Cache result counters carry the ``backend`` label (the configured
            # cache backend name — bounded set, never user input) so metrics
            # reflect the active backend (ticket #168).
            metrics_collector.inc("cache_hits_total", backend=cache_backend_label(settings))
            if result.get("stale"):
                metrics_collector.inc(
                    "cache_hits_total", backend=cache_backend_label(settings)
                )  # also counts as hit
        else:
            metrics_collector.inc("cache_misses_total", backend=cache_backend_label(settings))

        if request.extract.enabled and request.extract.fields:
            metrics_collector.inc("extraction_requests_total")

        # Apply response-time transforms after cache/fetch. Normalisation never
        # modifies the cached raw HTML.
        app_state = getattr(request, "app", None)
        extractor_registry = (
            getattr(app_state.state, "extractor_registry", None) if app_state else None
        )
        result = process_scrape_response(
            result,
            normalize_config=request.normalize.model_dump(),
            extract_config=request.extract,
            extractor_registry=extractor_registry,
            url=request.url,
            output_format=request.output_format,
        )
        if request.extract.enabled and request.extract.fields:
            if result.get("extraction_error"):
                metrics_collector.inc("extraction_error_total")
            else:
                metrics_collector.inc("extraction_success_total")

        # Fill in elapsed time in metadata.
        if "metadata" in result:
            result["metadata"]["elapsed_ms"] = elapsed

        # Optionally attach auth profile name to metadata.
        result = _maybe_add_auth_profile(result, auth_context, expose_profile)

        return result

    except ScraperError as exc:
        elapsed = int((time.monotonic() - start) * 1000)
        metrics_collector.inc("scrape_error_total")
        metrics_collector.mark_scrape_error()
        metrics_collector.observe_latency(elapsed)
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.to_dict(),
        )


# ============================================================== /v2/scrape


@router.post("/v2/scrape", response_model=V2ScrapeResponse, tags=["Scrape"])
async def scrape_url_v2(
    request: V2ScrapeRequest,
    scraper: ScraperService = Depends(get_scraper),
    metrics_collector: MetricsCollector = Depends(get_metrics),
    settings: Settings = Depends(get_settings),
    auth_context: AuthContext | None = Depends(get_auth_context),
    expose_profile: bool = Depends(get_expose_profile),
):
    """Scrape a single URL and return content in the requested format."""
    metrics_collector.inc("scrape_requests_total")
    start = time.monotonic()

    try:
        result = await scraper.scrape(
            url=request.url,
            mode=request.mode,
            cache_ttl_seconds=request.cache_ttl_seconds,
            force_refresh=request.force_refresh,
            wait_until=request.wait_until,
            wait_selector=request.wait_selector,
            timeout_seconds=request.timeout_seconds,
            scroll_config=request.scroll.model_dump(),
            debug_config=request.debug.model_dump(),
            proxy_config=request.proxy.model_dump(),
            cookie_config=request.cookies.model_dump(),
            header_config=request.headers.model_dump(),
            impersonate=request.impersonate,
            block_config=request.block.model_dump(),
            capture_config=request.capture.model_dump(),
            browser_backend=request.browser_backend,
        )

        elapsed = int((time.monotonic() - start) * 1000)
        metrics_collector.inc("scrape_success_total")
        metrics_collector.mark_scrape_success()
        metrics_collector.observe_latency(elapsed)

        if result.get("from_cache"):
            metrics_collector.inc("cache_hits_total", backend=cache_backend_label(settings))
            if result.get("stale"):
                metrics_collector.inc("cache_hits_total", backend=cache_backend_label(settings))
        else:
            metrics_collector.inc("cache_misses_total", backend=cache_backend_label(settings))

        if request.extract.enabled and request.extract.fields:
            metrics_collector.inc("extraction_requests_total")

        # Extract extractor_registry safely for the v2 response
        app_state = getattr(request, "app", None)
        extractor_registry = (
            getattr(app_state.state, "extractor_registry", None) if app_state else None
        )

        result = process_scrape_response(
            result,
            normalize_config=request.normalize.model_dump(),
            extract_config=request.extract,
            extractor_registry=extractor_registry,
            url=request.url,
            output_format=request.response_format,
        )
        if request.extract.enabled and request.extract.fields:
            if result.get("extraction_error"):
                metrics_collector.inc("extraction_error_total")
            else:
                metrics_collector.inc("extraction_success_total")

        # For v2, format_scrape_content handles markdown conversion when response_format=markdown
        result = format_scrape_content(result, request.response_format)

        if "metadata" in result:
            result["metadata"]["elapsed_ms"] = elapsed

        result = _maybe_add_auth_profile(result, auth_context, expose_profile)

        return result

    except ScraperError as exc:
        elapsed = int((time.monotonic() - start) * 1000)
        metrics_collector.inc("scrape_error_total")
        metrics_collector.mark_scrape_error()
        metrics_collector.observe_latency(elapsed)
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.to_dict(),
        )


# =============================================================== /v1/search


@router.post("/v1/search", response_model=SearchApiResponse, tags=["Search"])
async def search(
    request: SearchRequest,
    search_cache: SearchCache = Depends(get_search_cache),
    metrics_collector: MetricsCollector = Depends(get_metrics),
    auth_context: AuthContext | None = Depends(get_auth_context),
    expose_profile: bool = Depends(get_expose_profile),
):
    """Run a provider-agnostic search.

    The request is validated before any provider is contacted, then served
    through the shared :class:`app.search.SearchCache` (result cache above
    the router, all providers share it).  ``provider: auto`` is the default;
    an explicit provider name targets one provider without fallback.

    The response is a service-owned envelope (results + pagination +
    metadata) — never a raw provider payload.
    """
    metrics_collector.inc("search_requests_total")
    start = time.monotonic()

    try:
        response = await search_cache.search(request.to_domain())
    except ScraperError as exc:
        elapsed = int((time.monotonic() - start) * 1000)
        metrics_collector.inc("search_error_total")
        metrics_collector.observe_search_latency(elapsed)
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.to_dict(),
        )

    elapsed = int((time.monotonic() - start) * 1000)
    metrics_collector.inc("search_success_total")
    metrics_collector.observe_search_latency(elapsed)

    result = SearchApiResponse.from_domain(response)
    if expose_profile and auth_context is not None:
        result.metadata.auth_profile = auth_context.profile_name
    return result


# =========================================================== /v1/transcript


@router.get(
    "/v1/transcript",
    response_model=TranscriptApiResponse,
    response_model_exclude_none=True,
    tags=["Transcript"],
    summary="Fetch the transcript (captions) of a YouTube video",
)
async def fetch_transcript(
    request: Request,
    transcript_cache: TranscriptCache = Depends(get_transcript_cache),
    metrics_collector: MetricsCollector = Depends(get_metrics),
    auth_context: AuthContext | None = Depends(get_auth_context),
    expose_profile: bool = Depends(get_expose_profile),
):
    """Fetch the transcript of a YouTube video, backed by the result cache.

    The request is the canonical video URL/ID plus preferred caption
    languages (``lang=es,en``); the service normalizes it onto the
    provider-agnostic domain model and the transcript router picks an
    available provider (``auto`` fallback chain, or an explicitly
    requested one).  Results are cached in the ``transcript_cache`` table
    (stale-if-error on retryable provider failures).

    The response is the normalized transcript (segments + full text +
    metadata); a raw provider payload never appears.
    """
    metrics_collector.inc("transcript_requests_total")
    start = time.monotonic()

    # Query parameters -> public schema -> domain request.  Invalid
    # parameters (schema violations or mapping errors, e.g. a non-YouTube
    # URL) produce a 400; no stale data may mask an invalid request.
    try:
        params = TranscriptQueryParams(
            url=request.query_params.get("url"),
            video_id=request.query_params.get("video_id"),
            lang=request.query_params.get("lang", ""),
            provider=request.query_params.get("provider", "auto"),
            cache_ttl_seconds=_optional_int(request.query_params.get("cache_ttl_seconds")),
            force_refresh=_parse_bool(request.query_params.get("force_refresh"), False),
        )
        domain_request = params.to_domain()
    except (ValidationError, ValueError) as exc:
        metrics_collector.inc("transcript_error_total")
        metrics_collector.observe_transcript_latency(int((time.monotonic() - start) * 1000))
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "type": "validation_error",
                    "message": str(exc),
                    "details": {},
                }
            },
        )

    try:
        domain_request = params.to_domain()
        response = await transcript_cache.fetch(domain_request)
    except ScraperError as exc:
        elapsed = int((time.monotonic() - start) * 1000)
        metrics_collector.inc("transcript_error_total")
        metrics_collector.observe_transcript_latency(elapsed)
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.to_dict(),
        )

    elapsed = int((time.monotonic() - start) * 1000)
    metrics_collector.inc("transcript_success_total")
    metrics_collector.observe_transcript_latency(elapsed)

    result = TranscriptApiResponse.from_domain(response)
    if expose_profile and auth_context is not None:
        result.metadata.auth_profile = auth_context.profile_name
    return result


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes")


def _optional_int(value: str | None) -> int | None:
    if value is None or not value.strip():
        return None
    try:
        return int(value)
    except ValueError:
        return None


# ================================================ /v1/search/capabilities


@router.get("/v1/search/capabilities", response_model=SearchCapabilitiesResponse, tags=["Search"])
async def search_capabilities(
    search_cache: SearchCache = Depends(get_search_cache),
):
    """Return service-level search capabilities.

    Exposes what clients, UIs and agents can rely on: enabled providers
    (in routing priority order), their normalized verticals, filters and
    discoverable sources, the default routing behaviour, and the result
    cache policy.  Provider capabilities are probed through the provider
    contract (bounded by the router probe timeout); a provider's own
    discovery endpoint (e.g. SearXNG ``/config``) is never proxied.
    """
    router = search_cache.router
    probes: list[tuple[str, SearchCapabilities | None]] = [
        (provider.name, await router.probe_capabilities(provider))
        for provider in router.ordered_candidates()
    ]
    return SearchCapabilitiesResponse.from_router(
        router,
        probes,
        cache_enabled=search_cache.config.enabled,
        cache_default_ttl_seconds=search_cache.config.default_ttl_seconds,
        cache_stale_if_error=search_cache.config.stale_if_error,
    )


# ========================================================== /v1/scrape/batch


@router.post("/v1/scrape/batch", response_model=BatchScrapeResponse, tags=["Scrape"])
async def scrape_batch(
    request: BatchScrapeRequest,
    scraper: ScraperService = Depends(get_scraper),
    effective_settings: Settings = Depends(get_effective_settings),
    metrics_collector: MetricsCollector = Depends(get_metrics),
    auth_context: AuthContext | None = Depends(get_auth_context),
    expose_profile: bool = Depends(get_expose_profile),
):
    """Scrape multiple URLs with controlled concurrency."""
    start = time.monotonic()

    # Extract extractor_registry safely for use in nested functions
    app_state = getattr(request, "app", None)
    extractor_registry = getattr(app_state.state, "extractor_registry", None) if app_state else None

    effective_concurrency = min(request.max_concurrency, effective_settings.scraper_max_concurrency)
    semaphore = asyncio.Semaphore(effective_concurrency)
    succeeded = 0
    failed = 0
    results: list = []

    async def _scrape_one(item: BatchItem) -> dict:
        nonlocal succeeded, failed
        async with semaphore:
            try:
                result = await scraper.scrape(
                    url=item.url,
                    mode=item.mode,
                    cache_ttl_seconds=item.cache_ttl_seconds,
                    force_refresh=item.force_refresh,
                    wait_until=item.wait_until,
                    wait_selector=item.wait_selector,
                    timeout_seconds=item.timeout_seconds,
                    scroll_config=item.scroll.model_dump(),
                    debug_config=item.debug.model_dump(),
                    proxy_config=item.proxy.model_dump(),
                    cookie_config=item.cookies.model_dump(),
                    header_config=item.headers.model_dump(),
                    impersonate=item.impersonate,
                    browser_backend=item.browser_backend,
                )
                if item.extract.enabled and item.extract.fields:
                    metrics_collector.inc("extraction_requests_total")

                result = process_scrape_response(
                    result,
                    normalize_config=item.normalize.model_dump(),
                    extract_config=item.extract,
                    extractor_registry=extractor_registry,
                    url=item.url,
                    output_format=item.output_format,
                )
                if item.extract.enabled and item.extract.fields:
                    if result.get("extraction_error"):
                        metrics_collector.inc("extraction_error_total")
                    else:
                        metrics_collector.inc("extraction_success_total")

                # Optionally attach auth profile name.
                result = _maybe_add_auth_profile(result, auth_context, expose_profile)

                metrics_collector.inc("scrape_success_total")
                metrics_collector.mark_scrape_success()
                succeeded += 1
                return {"url": item.url, "success": True, "result": result, "error": None}
            except ScraperError as exc:
                metrics_collector.inc("scrape_error_total")
                metrics_collector.mark_scrape_error()
                failed += 1
                return {
                    "url": item.url,
                    "success": False,
                    "result": None,
                    "error": exc.to_dict(),
                }

    tasks = [_scrape_one(item) for item in request.items]
    results = await asyncio.gather(*tasks)

    elapsed = int((time.monotonic() - start) * 1000)
    return BatchScrapeResponse(
        results=results,
        total=len(request.items),
        succeeded=succeeded,
        failed=failed,
        elapsed_ms=elapsed,
    )


# ============================================================= /v1/cache/stats


@router.get("/v1/cache/stats", response_model=CacheStats, tags=["Cache"])
async def cache_stats(
    cache: CacheBackend = Depends(get_cache),
):
    """Return cache statistics (entries, size, expired count, both tables)."""
    stats = cache.stats()
    return CacheStats(
        total_entries=stats["total_entries"],
        total_size_bytes=stats["total_size_bytes"],
        expired_entries=stats["expired_entries"],
        cache_path=stats["cache_path"],
        search_total_entries=stats.get("search_total_entries", 0),
        search_total_size_bytes=stats.get("search_total_size_bytes", 0),
        search_expired_entries=stats.get("search_expired_entries", 0),
    )


# ============================================================== DELETE /v1/cache


@router.delete("/v1/cache", tags=["Cache"])
async def cache_delete(
    url: str = Query(..., description="URL to remove from cache"),
    cache: CacheBackend = Depends(get_cache),
):
    """Remove one URL from the cache."""
    deleted = cache.delete_by_url(url)
    if not deleted:
        raise HTTPException(
            status_code=404,
            detail={
                "error": {
                    "type": "cache_error",
                    "message": "URL not found in cache",
                    "details": {},
                }
            },
        )
    return {"message": f"Deleted {deleted} entry(s) for {url}"}


# ============================================================ /v1/cache/purge


@router.post("/v1/cache/purge", response_model=PurgeResponse, tags=["Cache"])
async def cache_purge(
    domain: str | None = Query(default=None, description="Optional domain scope"),
    cache: CacheBackend = Depends(get_cache),
):
    """Purge all (or domain-scoped) cache entries."""
    try:
        purged = cache.purge(domain=domain)
        msg = f"Purged {purged} entries" + (f" for domain '{domain}'" if domain else "")
        return PurgeResponse(purged_entries=purged, message=msg)
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail={"error": {"type": "cache_error", "message": str(exc), "details": {}}},
        )


# ===================================================== POST /v1/cache/cleanup


@router.post("/v1/cache/cleanup", response_model=CacheCleanupResult, tags=["Cache"])
async def cache_cleanup(
    request: CacheCleanupRequest | None = None,
    cache: CacheBackend = Depends(get_cache),
    settings: Settings = Depends(get_settings),
    metrics_collector: MetricsCollector = Depends(get_metrics),
):
    """Run cache cleanup immediately with optional overrides.

    Returns structured stats about what was deleted.
    """
    try:
        params = request or CacheCleanupRequest()
        delete_expired_after = (
            params.delete_expired_after_seconds
            if params.delete_expired_after_seconds is not None
            else settings.cache_delete_expired_after_seconds
        )
        max_entries = (
            params.max_entries if params.max_entries is not None else settings.cache_max_entries
        )
        max_size_mb = (
            params.max_size_mb if params.max_size_mb is not None else settings.cache_max_size_mb
        )
        do_vacuum = params.vacuum if params.vacuum is not None else False

        result = cache.cleanup(
            delete_expired_after_seconds=delete_expired_after,
            max_entries=max_entries,
            max_size_bytes=max_size_mb * 1024 * 1024,
            vacuum=do_vacuum,
        )

        metrics_collector.inc("cache_cleanup_runs_total")
        metrics_collector.inc("cache_cleanup_deleted_entries_total", result.total_deleted)
        metrics_collector.set_gauge("cache_size_bytes", result.size_after_bytes)
        metrics_collector.set_gauge("cache_entries_total", result.entries_after)

        return result

    except Exception as exc:
        metrics_collector.inc("cache_cleanup_errors_total")
        raise HTTPException(
            status_code=500,
            detail={
                "error": {
                    "type": "cache_error",
                    "message": f"Cache cleanup failed: {exc}",
                    "details": {},
                }
            },
        )


# ====================================================== POST /v1/cache/vacuum


@router.post("/v1/cache/vacuum", response_model=CacheVacuumResult, tags=["Cache"])
async def cache_vacuum(
    cache: CacheBackend = Depends(get_cache),
    metrics_collector: MetricsCollector = Depends(get_metrics),
):
    """Run SQLite VACUUM to reclaim disk space.

    This can block writes and is I/O intensive — prefer running during
    maintenance windows on Raspberry Pi.
    """
    try:
        metrics_collector.inc("cache_vacuum_runs_total")
        result = cache.vacuum()
        metrics_collector.set_gauge("cache_size_bytes", result.size_after_bytes)
        return result
    except Exception as exc:
        metrics_collector.inc("cache_vacuum_errors_total")
        raise HTTPException(
            status_code=500,
            detail={
                "error": {
                    "type": "cache_error",
                    "message": f"VACUUM failed: {exc}",
                    "details": {},
                }
            },
        )


# ============================================================== /v1/jobs


def _job_to_response(
    job: Job,
    expose_profile: bool = False,
) -> dict:
    """Convert a Job model to a response dict (excludes config)."""
    resp = {
        "job_id": job.job_id,
        "status": job.status.value,
        "url": job.url,
        "created_at": job.created_at.isoformat(),
        "updated_at": job.updated_at.isoformat(),
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
        "result": job.result,
        "error": job.error,
    }
    if expose_profile and job.profile_name:
        resp["profile_name"] = job.profile_name
    return resp


@router.post("/v1/jobs", response_model=JobResponse, tags=["Jobs"])
async def create_job(
    request: ScrapeRequest,
    jobs: JobService = Depends(get_job_service),
    auth_context: AuthContext | None = Depends(get_auth_context),
    expose_profile: bool = Depends(get_expose_profile),
    effective_settings: Settings = Depends(get_effective_settings),
):
    """Create a new async scrape job.

    The request body is identical to ``/v1/scrape``.  The job is queued
    immediately and processed by a background worker.  Poll
    ``/v1/jobs/{job_id}`` to check progress.
    """
    if not jobs._settings.jobs_enabled:
        raise HTTPException(
            status_code=503,
            detail={
                "error": {
                    "type": "internal_error",
                    "message": "Async jobs are disabled",
                    "details": {},
                }
            },
        )

    scrape_config = {
        "url": request.url,
        "mode": request.mode,
        "cache_ttl_seconds": request.cache_ttl_seconds,
        "force_refresh": request.force_refresh,
        "wait_until": request.wait_until,
        "wait_selector": request.wait_selector,
        "timeout_seconds": request.timeout_seconds,
        "scroll_config": request.scroll.model_dump(),
        "debug_config": request.debug.model_dump(),
        "proxy_config": request.proxy.model_dump(),
        "cookie_config": request.cookies.model_dump(),
        "header_config": request.headers.model_dump(),
        "impersonate": request.impersonate,
    }

    job = await jobs.create_job(
        url=request.url,
        scrape_config=scrape_config,
        normalize_config=request.normalize.model_dump(),
        extract_config=request.extract.model_dump() if request.extract.fields else None,
        output_format=request.output_format,
        profile_name=auth_context.profile_name if auth_context else None,
        effective_settings=effective_settings,
    )
    return _job_to_response(job, expose_profile=expose_profile)


@router.post("/v2/jobs", response_model=JobResponse, tags=["Jobs"])
async def create_job_v2(
    request: V2ScrapeRequest,
    jobs: JobService = Depends(get_job_service),
    auth_context: AuthContext | None = Depends(get_auth_context),
    expose_profile: bool = Depends(get_expose_profile),
    effective_settings: Settings = Depends(get_effective_settings),
):
    """Create a new async scrape job using the v2 response contract."""
    if not jobs._settings.jobs_enabled:
        raise HTTPException(
            status_code=503,
            detail={
                "error": {
                    "type": "internal_error",
                    "message": "Async jobs are disabled",
                    "details": {},
                }
            },
        )

    scrape_config = {
        "url": request.url,
        "mode": request.mode,
        "cache_ttl_seconds": request.cache_ttl_seconds,
        "force_refresh": request.force_refresh,
        "wait_until": request.wait_until,
        "wait_selector": request.wait_selector,
        "timeout_seconds": request.timeout_seconds,
        "scroll_config": request.scroll.model_dump(),
        "debug_config": request.debug.model_dump(),
        "proxy_config": request.proxy.model_dump(),
        "cookie_config": request.cookies.model_dump(),
        "header_config": request.headers.model_dump(),
        "impersonate": request.impersonate,
    }

    job = await jobs.create_job(
        url=request.url,
        scrape_config=scrape_config,
        normalize_config=request.normalize.model_dump(),
        extract_config=request.extract.model_dump() if request.extract.fields else None,
        output_format=request.response_format,
        profile_name=auth_context.profile_name if auth_context else None,
        effective_settings=effective_settings,
    )
    return _job_to_response(job, expose_profile=expose_profile)


@router.get("/v2/jobs/{job_id}", response_model=JobResponse, tags=["Jobs"])
@router.get("/v1/jobs/{job_id}", response_model=JobResponse, tags=["Jobs"])
async def get_job(
    job_id: str,
    jobs: JobService = Depends(get_job_service),
    expose_profile: bool = Depends(get_expose_profile),
):
    """Return the current state and result of an async job."""
    job = jobs.get_job(job_id)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": {
                    "type": "not_found",
                    "message": f"Job {job_id} not found",
                    "details": {},
                }
            },
        )
    return _job_to_response(job, expose_profile=expose_profile)


@router.get("/v2/jobs", response_model=JobListResponse, tags=["Jobs"])
@router.get("/v1/jobs", response_model=JobListResponse, tags=["Jobs"])
async def list_jobs(
    jobs: JobService = Depends(get_job_service),
    expose_profile: bool = Depends(get_expose_profile),
):
    """List all async jobs (newest first)."""
    job_list = jobs.list_jobs()
    responses = [_job_to_response(j, expose_profile=expose_profile) for j in job_list]
    return {"jobs": responses, "total": len(responses)}


@router.delete("/v2/jobs/{job_id}", tags=["Jobs"])
@router.delete("/v1/jobs/{job_id}", tags=["Jobs"])
async def delete_job(
    job_id: str,
    jobs: JobService = Depends(get_job_service),
):
    """Delete an async job from the store."""
    deleted = await jobs.delete_job(job_id)
    if not deleted:
        raise HTTPException(
            status_code=404,
            detail={
                "error": {
                    "type": "not_found",
                    "message": f"Job {job_id} not found",
                    "details": {},
                }
            },
        )
    return {"message": f"Job {job_id} deleted"}


# ============================================================ /v1/plugins/status


@plugins_router.get("/v1/plugins/status", tags=["Plugins"])
async def plugins_status(request: Request):
    """Return plugin loading status and metadata.

    Reports which plugins were successfully loaded, skipped, or failed,
    along with allowlist/denylist configuration and failure isolation mode.
    This endpoint helps operators diagnose plugin loading issues and verify
    that expected plugins are active.

    Response includes:
    - loaded: list of successfully loaded plugin names
    - skipped: list of dicts with 'name', 'reason' for plugins that were skipped
    - failed: list of dicts with 'name', 'reason' for plugins that failed to load
    - enabled: list of plugin names that were enabled via allowlist/denylist
    - on_error: failure isolation mode ("fail" or "warn")
    - allowlist_enabled: whether allowlist filtering is active
    - allowlist: the configured allowlist (or null if disabled)
    - denylist: the configured denylist (or null if disabled)
    """
    # Retrieve plugin load result from app.state
    plugin_load_result = getattr(request.app.state, "plugin_load_result", None)

    if plugin_load_result is None:
        # Plugins may not have been loaded yet (e.g., during startup)
        return {
            "loaded": [],
            "skipped": [],
            "failed": [],
            "enabled": [],
            "on_error": "fail",
            "allowlist_enabled": False,
            "allowlist": None,
            "denylist": None,
            "status": "not_loaded",
            "message": "Plugins have not been loaded yet",
        }

    plugins_config = getattr(request.app.state.settings, "raw_yaml_plugin", None) or {}
    allowlist_enabled = plugins_config.get("enabled", True)
    allowlist = plugins_config.get("allowlist", []) if allowlist_enabled else None
    denylist = plugins_config.get("denylist", [])

    return {
        "loaded": plugin_load_result.loaded,
        "skipped": plugin_load_result.skipped,
        "failed": plugin_load_result.failed,
        "enabled": plugin_load_result.enabled,
        "on_error": plugin_load_result.on_error,
        "allowlist_enabled": allowlist_enabled,
        "allowlist": allowlist,
        "denylist": denylist,
        "status": (
            "loaded"
            if plugin_load_result.loaded
            else "disabled_all"
            if plugin_load_result.skipped
            else "no_plugins"
        ),
        "message": (
            f"{len(plugin_load_result.loaded)} plugins loaded, "
            f"{len(plugin_load_result.skipped)} disabled, "
            f"{len(plugin_load_result.failed)} failed"
        ),
    }


# ============================================================ /v1/plugins


@plugins_router.get("/v1/plugins", tags=["Plugins"], dependencies=[Depends(verify_api_key)])
async def plugins_list(request: Request):
    """Return detailed plugin metadata and registration info.

    This endpoint provides richer information than /v1/plugins/status,
    including API versions, registered providers, and per-plugin status.

    Response includes:
    - plugins: list of plugin metadata objects with name, version, api_version,
      service_api_version, status, reason, and extensions (registered providers)
    - summary: total counts for loaded, failed, and skipped plugins
    - loaded_count: number of successfully loaded plugins
    - failed_count: number of plugins that failed to load
    - skipped_count: number of plugins that were skipped
    """
    plugin_load_result = getattr(request.app.state, "plugin_load_result", None)

    if plugin_load_result is None:
        return {
            "plugins": [],
            "summary": {"loaded": 0, "failed": 0, "skipped": 0},
            "loaded_count": 0,
            "failed_count": 0,
            "skipped_count": 0,
            "status": "not_loaded",
            "message": "Plugins have not been loaded yet",
        }

    # Build rich plugin metadata
    plugins: list[dict[str, Any]] = []

    # Build metadata lookup by plugin name
    metadata_by_name: dict[str, dict[str, Any]] = {}
    for entry in getattr(plugin_load_result, "metadata", []) or []:
        name = entry.get("name")
        if name:
            metadata_by_name[name] = entry

    # Loaded plugins
    for entry in getattr(plugin_load_result, "loaded", []) or []:
        if isinstance(entry, str):
            name = entry
        elif hasattr(entry, "metadata"):
            name = entry.metadata.get("name", "unknown")
        else:
            name = getattr(entry, "name", "unknown")
        metadata = metadata_by_name.get(name, {})
        plugins.append(
            {
                "name": name,
                "version": metadata.get("version", "unknown"),
                "api_version": metadata.get("api_version"),
                "service_api_version": metadata.get("service_api_version"),
                "status": metadata.get("status", "loaded"),
                "reason": metadata.get("reason"),
                "extensions": metadata.get("extensions"),
            }
        )

    # Failed plugins
    for entry in getattr(plugin_load_result, "failed", []) or []:
        name = (
            entry.get("name", "unknown")
            if isinstance(entry, dict)
            else getattr(entry, "name", "unknown")
        )
        metadata = metadata_by_name.get(name, {})
        plugins.append(
            {
                "name": name,
                "version": metadata.get("version", "unknown"),
                "api_version": metadata.get("api_version"),
                "service_api_version": metadata.get("service_api_version"),
                "status": metadata.get("status", "failed"),
                "reason": metadata.get(
                    "reason",
                    entry.get("reason", getattr(entry, "reason", "unknown failure"))
                    if isinstance(entry, dict)
                    else getattr(entry, "reason", "unknown failure"),
                ),
                "extensions": metadata.get("extensions"),
            }
        )

    # Skipped plugins
    for entry in getattr(plugin_load_result, "skipped", []) or []:
        name = (
            entry.get("name", "unknown")
            if isinstance(entry, dict)
            else getattr(entry, "name", "unknown")
        )
        metadata = metadata_by_name.get(name, {})
        plugins.append(
            {
                "name": name,
                "version": metadata.get("version", "unknown"),
                "api_version": metadata.get("api_version"),
                "service_api_version": metadata.get("service_api_version"),
                "status": "disabled",  # Map skipped to disabled
                "reason": sanitize_plugin_reason(entry.get("reason", "unknown")),
                "extensions": metadata.get("extensions"),
            }
        )

    return {
        "plugins": plugins,
        "summary": {
            "loaded": len(getattr(plugin_load_result, "loaded", []) or []),
            "failed": len(getattr(plugin_load_result, "failed", []) or []),
            "disabled": len(
                getattr(plugin_load_result, "skipped", []) or []
            ),  # renamed for consistency
        },
        "loaded_count": len(getattr(plugin_load_result, "loaded", []) or []),
        "failed_count": len(getattr(plugin_load_result, "failed", []) or []),
        "disabled_count": len(
            getattr(plugin_load_result, "skipped", []) or []
        ),  # renamed for consistency
        "status": (
            "loaded"
            if plugin_load_result.loaded
            else "skipped_all"
            if plugin_load_result.skipped
            else "no_plugins"
        ),
        "message": (
            f"{len(plugin_load_result.loaded)} plugins loaded, "
            f"{len(plugin_load_result.skipped)} skipped, "
            f"{len(plugin_load_result.failed)} failed"
        ),
    }


@router.post("/v2/jobs/{job_id}/cancel", response_model=JobResponse, tags=["Jobs"])
@router.post("/v1/jobs/{job_id}/cancel", response_model=JobResponse, tags=["Jobs"])
async def cancel_job(
    job_id: str,
    jobs: JobService = Depends(get_job_service),
    expose_profile: bool = Depends(get_expose_profile),
):
    """Cancel a queued job.  No-op if the job is already running or finished."""
    job = await jobs.cancel_job(job_id)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": {
                    "type": "not_found",
                    "message": f"Job {job_id} not found",
                    "details": {},
                }
            },
        )
    return _job_to_response(job, expose_profile=expose_profile)


# ======================================================================== Crawl Routes


@router.post("/v1/crawl", response_model=CrawlJobResponse, tags=["Crawl"])
async def create_crawl(
    request: CrawlRequest,
    jobs: JobService = Depends(get_job_service),
    cache: CacheBackend = Depends(get_cache),
    crawl_store: CrawlStore = Depends(get_crawl_store),
    auth_context: AuthContext | None = Depends(get_auth_context),
    expose_profile: bool = Depends(get_expose_profile),
    effective_settings: Settings = Depends(get_effective_settings),
):
    """Create a new async crawl job."""
    if not jobs._settings.jobs_enabled:
        raise HTTPException(
            status_code=503,
            detail={
                "error": {
                    "type": "internal_error",
                    "message": "Async jobs are disabled",
                    "details": {},
                }
            },
        )

    max_pages = effective_settings.crawler_max_pages
    max_depth = effective_settings.crawler_max_depth
    if request.max_pages > max_pages:
        raise HTTPException(
            status_code=400,
            detail={
                "error": {
                    "type": "validation_error",
                    "message": f"max_pages exceeds limit: {request.max_pages} > {max_pages}",
                    "details": {},
                }
            },
        )
    if request.max_depth > max_depth:
        raise HTTPException(
            status_code=400,
            detail={
                "error": {
                    "type": "validation_error",
                    "message": f"max_depth exceeds limit: {request.max_depth} > {max_depth}",
                    "details": {},
                }
            },
        )

    scrape_config = {
        "mode": request.mode,
        "timeout_seconds": request.timeout_seconds,
        "normalize_config": request.normalize.model_dump() if request.normalize else None,
        "extract_config": request.extract.model_dump() if request.extract else None,
        "output_format": request.output_format,
        "impersonate": request.impersonate,
        "proxy_config": request.proxy.model_dump() if request.proxy else None,
        "cookie_config": request.cookies.model_dump() if request.cookies else None,
        "header_config": request.headers.model_dump() if request.headers else None,
        "robots_txt": request.obey_robots_txt,
    }

    job = await jobs.create_job(
        url=request.start_urls[0] if request.start_urls else (request.sitemap_url or ""),
        scrape_config=scrape_config,
        normalize_config=request.normalize.model_dump() if request.normalize else None,
        extract_config=request.extract.model_dump() if request.extract else None,
        output_format=request.output_format,
        profile_name=auth_context.profile_name if auth_context else None,
        effective_settings=effective_settings,
    )

    summary = CrawlSummary()
    state = CrawlState(
        frontier=list(request.start_urls or []),
        seen=set(request.start_urls or []),
        summary=summary,
        start_time=time.monotonic(),
    )

    crawl_store.save(
        job_id=job.job_id,
        state_json=state.to_dict(),
        summary_json=summary.model_dump(),
    )

    return CrawlJobResponse(
        job_id=job.job_id,
        status=job.status.value,
        created_at=job.created_at.isoformat(),
        updated_at=job.updated_at.isoformat(),
    )


@router.get("/v1/crawl/{job_id}", response_model=CrawlJobResponse, tags=["Crawl"])
@router.get("/v2/crawl/{job_id}", response_model=CrawlJobResponse, tags=["Crawl"])
async def get_crawl(
    job_id: str,
    jobs: JobService = Depends(get_job_service),
    crawl_store: CrawlStore = Depends(get_crawl_store),
    expose_profile: bool = Depends(get_expose_profile),
):
    """Return the current state and summary of an async crawl job."""
    job = jobs.get_job(job_id)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": {
                    "type": "not_found",
                    "message": f"Job {job_id} not found",
                    "details": {},
                }
            },
        )

    crawl_data = crawl_store.load(job_id)
    if crawl_data is None:
        return CrawlJobResponse(
            job_id=job.job_id,
            status=job.status.value,
            created_at=job.created_at.isoformat(),
            updated_at=job.updated_at.isoformat(),
        )

    summary = CrawlSummary(**crawl_data["summary"])
    return CrawlJobResponse(
        job_id=job.job_id,
        status=job.status.value,
        created_at=job.created_at.isoformat(),
        updated_at=job.updated_at.isoformat(),
        summary=summary,
        result=crawl_data.get("state"),
    )


@router.get("/v1/crawl/{job_id}/pages", response_model=CrawlPageListResponse, tags=["Crawl"])
@router.get("/v2/crawl/{job_id}/pages", response_model=CrawlPageListResponse, tags=["Crawl"])
async def list_crawl_pages(
    job_id: str,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=500),
    format_type: str = Query(default="json", regex="^(json|ndjson)$"),
    jobs: JobService = Depends(get_job_service),
    crawl_store: CrawlStore = Depends(get_crawl_store),
):
    """Return paginated page results from a crawl job."""
    job = jobs.get_job(job_id)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": {
                    "type": "not_found",
                    "message": f"Job {job_id} not found",
                    "details": {},
                }
            },
        )

    crawl_data = crawl_store.load(job_id)
    if crawl_data is None:
        return CrawlPageListResponse(pages=[], total=0, offset=offset, limit=limit)

    state_dict = crawl_data["state"]
    state = CrawlState.from_dict(state_dict)

    pages = state.results
    total = len(pages)
    start = offset
    end = min(offset + limit, total)

    if format_type == "ndjson":

        async def generate_ndjson():
            for page in pages[start:end]:
                yield CrawlPage(**page).model_dump_json() + "\n"

        return StreamingResponse(
            generate_ndjson(),
            media_type="application/x-ndjson",
            headers={
                "X-Total-Count": str(total),
                "X-Offset": str(offset),
                "X-Limit": str(limit),
            },
        )

    return CrawlPageListResponse(
        pages=[CrawlPage(**p) for p in pages[start:end]],
        total=total,
        offset=offset,
        limit=limit,
    )


@router.post("/v1/crawl/{job_id}/cancel", response_model=CrawlCancelResponse, tags=["Crawl"])
@router.post("/v2/crawl/{job_id}/cancel", response_model=CrawlCancelResponse, tags=["Crawl"])
async def cancel_crawl(
    job_id: str,
    jobs: JobService = Depends(get_job_service),
    crawl_store: CrawlStore = Depends(get_crawl_store),
    expose_profile: bool = Depends(get_expose_profile),
):
    """Cancel a crawl job (queued or running)."""
    job = jobs.get_job(job_id)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": {
                    "type": "not_found",
                    "message": f"Job {job_id} not found",
                    "details": {},
                }
            },
        )

    await jobs.cancel_job(job_id)

    crawl_data = crawl_store.load(job_id)
    if crawl_data:
        state_dict = crawl_data["state"]
        state_dict["cancelled"] = True
        crawl_store.save(
            job_id=job_id,
            state_json=state_dict,
            summary_json=crawl_data["summary"],
        )

    return CrawlCancelResponse(job_id=job_id, status="cancelled")


@router.post("/v1/crawl/{job_id}/resume", response_model=CrawlResumeResponse, tags=["Crawl"])
@router.post("/v2/crawl/{job_id}/resume", response_model=CrawlResumeResponse, tags=["Crawl"])
async def resume_crawl(
    job_id: str,
    request: CrawlResumeRequest = None,
    jobs: JobService = Depends(get_job_service),
    crawl_store: CrawlStore = Depends(get_crawl_store),
):
    """Resume a cancelled or failed crawl job."""
    job = jobs.get_job(job_id)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": {
                    "type": "not_found",
                    "message": f"Job {job_id} not found",
                    "details": {},
                }
            },
        )

    crawl_data = crawl_store.load(job_id)
    if crawl_data is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": {
                    "type": "not_found",
                    "message": f"Crawl state not found for job {job_id}",
                    "details": {},
                }
            },
        )

    state_dict = crawl_data["state"]
    cancelled = state_dict.get("cancelled", False)

    if cancelled:
        state_dict["cancelled"] = False
        crawl_store.save(
            job_id=job_id,
            state_json=state_dict,
            summary_json=crawl_data["summary"],
        )
        job.status = "queued"
        job.updated_at = datetime.datetime.now(datetime.UTC)
        job.result = None
        job.error = None
        await jobs._queue.put(job.job_id)

    return CrawlResumeResponse(
        job_id=job_id,
        status="resumed",
        resumed_from_state=cancelled,
    )
