"""Simple Prometheus-style metrics collector.

Provides counters and histograms exposed via the ``/metrics`` endpoint.

Uses a lightweight in-process approach rather than the full
``prometheus-client`` library to keep the dependency footprint small.

Labelled counters (see :meth:`MetricsCollector.inc`) use a bounded,
operator-configured label set (currently provider names).  Query text,
result URLs and any other arbitrary user input must never appear in
labels, as they would create unbounded metric series.
"""

import threading
import time
from typing import Any


class MetricsCollector:
    """Thread-safe metrics collector.

    Exposes counters, gauges, and a simple text representation suitable
    for Prometheus scraping.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._counters: dict[str, int] = {
            "scrape_requests_total": 0,
            "scrape_success_total": 0,
            "scrape_error_total": 0,
            "extraction_requests_total": 0,
            "extraction_success_total": 0,
            "extraction_error_total": 0,
            "jobs_created_total": 0,
            "jobs_succeeded_total": 0,
            "jobs_failed_total": 0,
            "jobs_cancelled_total": 0,
            "cache_hits_total": 0,
            "cache_misses_total": 0,
            "cache_stale_hits_total": 0,
            "search_cache_hits_total": 0,
            "search_cache_misses_total": 0,
            "search_cache_stale_hits_total": 0,
            "search_cache_errors_total": 0,
            "search_requests_total": 0,
            "search_success_total": 0,
            "search_error_total": 0,
            "search_fallbacks_total": 0,
            "transcript_cache_hits_total": 0,
            "transcript_cache_misses_total": 0,
            "transcript_cache_stale_hits_total": 0,
            "transcript_cache_errors_total": 0,
            "transcript_fallbacks_total": 0,
            "transcript_requests_total": 0,
            "transcript_success_total": 0,
            "transcript_error_total": 0,
            "proxy_requests_total": 0,
            "proxy_errors_total": 0,
            "auth_requests_total": 0,
            "auth_failures_total": 0,
            "plugin_provider_calls_total": 0,
        }
        self._latencies: dict[str, float] = {
            "scrape_duration_ms_sum": 0.0,
            "search_duration_ms_sum": 0.0,
            "transcript_duration_ms_sum": 0.0,
            "plugin_provider_duration_ms_sum_search": 0.0,
            "plugin_provider_duration_ms_sum_transcript": 0.0,
        }
        # Labelled counters: metric name -> {((label, value), ...) -> count}.
        # Label keys are sorted so series render deterministically.
        self._labeled_counters: dict[str, dict[tuple[tuple[str, str], ...], int]] = {}
        # Labelled gauges (e.g. cache-backend connection state), same shape.
        self._labeled_gauges: dict[str, dict[tuple[tuple[str, str], ...], float]] = {}
        self._gauges: dict[str, int | float] = {}
        self._up: bool = True
        self._consecutive_scrape_errors = 0
        self._last_scrape_error_at: float | None = None
        self._last_scrape_success_at: float | None = None
        # Browser-backend-only consecutive failures: HTTP-only scrapes that
        # keep succeeding reset _consecutive_scrape_errors, which hid the
        # 2026-12-20 camofox outage (every browser fetch failed for hours
        # while the plain-HTTP sources kept the global counter at zero).
        # This counter is reset only by a usable browser result.
        self._consecutive_browser_errors = 0
        self._last_browser_error_at: float | None = None
        self._last_browser_success_at: float | None = None
        self._plugin_metadata: list[dict[str, Any]] = []
        self._disabled_count = 0

    # --------------------------------------------------------------- counters

    def inc(self, name: str, value: int = 1, **labels: str) -> None:
        """Increment a counter, optionally by a labelled series.

        With no labels the value is tracked as a plain counter; with labels
        it is tracked as a distinct Prometheus series.  Label values must
        come from a bounded set (e.g. configured provider names) — never
        from user input such as query text or URLs.
        """
        with self._lock:
            if labels:
                series = self._labeled_counters.setdefault(name, {})
                key = tuple(sorted(labels.items()))
                series[key] = series.get(key, 0) + value
            else:
                self._counters[name] = self._counters.get(name, 0) + value

    def get(self, name: str, **labels: str) -> int | float:
        """Return the current value of a counter (plain or labelled).

        A convenience accessor for tests and debug endpoints.  With labels,
        the labelled series is looked up (counters first, then gauges); with
        no labels the plain counter is returned.  Missing series return 0.
        """
        with self._lock:
            if labels:
                key = tuple(sorted(labels.items()))
                series = self._labeled_counters.get(name, {})
                if key in series:
                    return series[key]
                gauge = self._labeled_gauges.get(name, {})
                return gauge.get(key, 0)
            return self._counters.get(name, 0)

    def reset(self) -> None:
        """Reset all counters, gauges, and latencies to their initial values.

        Intended for tests and for the readiness probe that wants a clean
        slate.  Thread-safe.
        """
        with self._lock:
            for name in self._counters:
                self._counters[name] = 0
            for name in self._latencies:
                self._latencies[name] = 0.0
            self._labeled_counters.clear()
            self._labeled_gauges.clear()
            self._gauges.clear()
            self._consecutive_scrape_errors = 0
            self._last_scrape_error_at = None
            self._last_scrape_success_at = None
            self._consecutive_browser_errors = 0
            self._last_browser_error_at = None
            self._last_browser_success_at = None

    def mark_scrape_success(self) -> None:
        with self._lock:
            self._consecutive_scrape_errors = 0
            self._last_scrape_success_at = time.time()

    def mark_scrape_error(self) -> None:
        with self._lock:
            self._consecutive_scrape_errors += 1
            self._last_scrape_error_at = time.time()

    def mark_browser_success(self) -> None:
        """Record a usable browser-backend result (resets.browser errors)."""
        with self._lock:
            self._consecutive_browser_errors = 0
            self._last_browser_success_at = time.time()

    def mark_browser_error(self) -> None:
        """Record a browser request where no backend produced a result."""
        with self._lock:
            self._consecutive_browser_errors += 1
            self._last_browser_error_at = time.time()

    def health_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "consecutive_scrape_errors": self._consecutive_scrape_errors,
                "last_scrape_error_at": self._last_scrape_error_at,
                "last_scrape_success_at": self._last_scrape_success_at,
                "consecutive_browser_errors": self._consecutive_browser_errors,
                "last_browser_error_at": self._last_browser_error_at,
                "last_browser_success_at": self._last_browser_success_at,
                "scrape_requests_total": self._counters.get("scrape_requests_total", 0),
                "scrape_success_total": self._counters.get("scrape_success_total", 0),
                "scrape_error_total": self._counters.get("scrape_error_total", 0),
            }

    def observe_latency(self, ms: float) -> None:
        with self._lock:
            self._latencies["scrape_duration_ms_sum"] += ms

    def observe_search_latency(self, ms: float) -> None:
        with self._lock:
            self._latencies["search_duration_ms_sum"] += ms

    def observe_transcript_latency(self, ms: float) -> None:
        with self._lock:
            self._latencies["transcript_duration_ms_sum"] += ms

    def register_plugin_metadata(
        self,
        loaded_count: int,
        failed_count: int,
        entries: list[dict[str, Any]],
        disabled_count: int = 0,
    ) -> None:
        """Register plugin metadata for metrics.

        Records gauges for total loaded/failed plugins and a snapshot of
        per-plugin metadata (name, version, status) for reporting.

        The ``entries`` list contains dicts with keys:
        - ``name``: plugin name
        - ``version``: plugin version string
        - ``api_version``: plugin API version string
        - ``service_api_version``: service plugin API version
        - ``status``: 'loaded', 'disabled', or 'failed'
        - ``reason``: optional failure reason
        - ``extensions``: optional dict of registered providers.
        """
        with self._lock:
            self._gauges["plugins_loaded"] = loaded_count
            self._gauges["plugins_failed"] = failed_count
            self._gauges["plugins_disabled"] = disabled_count
            self._disabled_count = disabled_count
            self._plugin_metadata = list(entries)

    def observe_plugin_call(
        self,
        kind: str,
        provider: str,
        ms: float,
        ok: bool = True,
    ) -> None:
        """Record a plugin provider call (search or transcript).

        Increments per-provider attempt/error counters and accumulates
        duration for the given provider. Only plugin providers (identified
        by having a ``_plugin_name`` attribute) are tracked here; built-in
        providers are counted by the routers' own per-provider counters.
        """
        with self._lock:
            key = f"plugin_provider_duration_ms_sum_{kind}"
            self._latencies[key] = self._latencies.get(key, 0.0) + ms
            # Per-provider counters (labelled); errors are a subset of attempts.
            self.inc("plugin_provider_attempts_total", 1, provider=provider)
            if ok:
                self.inc("plugin_provider_success_total", 1, provider=provider)
            else:
                self.inc("plugin_provider_errors_total", 1, provider=provider)

    @staticmethod
    def _escape_label(value: str) -> str:
        """Escape a label value for the Prometheus text format."""
        return value.replace("\\", "\\\\").replace('"', '\\"')

    def _label_part(self, labels: tuple[tuple[str, str], ...]) -> str:
        return ",".join(f'{key}="{self._escape_label(value)}"' for key, value in labels)

    def _labeled_counter_lines(self, name: str, help_text: str) -> list[str]:
        """Render a labelled counter (HELP/TYPE header + one line per series)."""
        lines = [f"# HELP {name} {help_text}", f"# TYPE {name} counter"]
        for labels, val in sorted(self._labeled_counters.get(name, {}).items()):
            lines.append(f"{name}{{{self._label_part(labels)}}} {val}")
        lines.append("")
        return lines

    def _labeled_gauge_lines(self, name: str, help_text: str) -> list[str]:
        """Render a labelled gauge (HELP/TYPE header + one line per series)."""
        lines = [f"# HELP {name} {help_text}", f"# TYPE {name} gauge"]
        for labels, val in sorted(self._labeled_gauges.get(name, {}).items()):
            lines.append(f"{name}{{{self._label_part(labels)}}} {val}")
        lines.append("")
        return lines

    def _cache_result_lines(self, name: str, help_text: str) -> list[str]:
        """Render a cache result counter.

        Labelled series (``backend`` label) replace the plain counter when
        present, so a deployment never exposes the same metric both ways;
        plain counters without labels still render for standalone usage.
        """
        series = self._labeled_counters.get(name)
        if series:
            return self._labeled_counter_lines(name, help_text)
        val = self._counters.get(name, 0)
        return [
            f"# HELP {name} {help_text}",
            f"# TYPE {name} counter",
            f"{name} {val}",
            "",
        ]

    def set_up(self, up: bool) -> None:
        with self._lock:
            self._up = up

    # ---------------------------------------------------------------- gauges

    def set_gauge(self, name: str, value: int | float, **labels: str) -> None:
        """Set a gauge metric to an absolute value.

        With labels the value is tracked as a distinct labelled series
        (e.g. ``cache_backend_up{backend="redis"}``); label values must come
        from a bounded, operator-configured set — never user input.
        """
        with self._lock:
            if labels:
                series = self._labeled_gauges.setdefault(name, {})
                key = tuple(sorted(labels.items()))
                series[key] = value
            else:
                self._gauges[name] = value

    # --------------------------------------------------------------- render

    def render(self) -> str:
        """Return Prometheus text-format metrics."""
        with self._lock:
            lines: list[str] = [
                "# HELP scraper_up Service health (1 = up, 0 = down)",
                "# TYPE scraper_up gauge",
                f"scraper_up {1 if self._up else 0}",
                "",
                "# HELP scrape_requests_total Total scrape requests received",
                "# TYPE scrape_requests_total counter",
                f"scrape_requests_total {self._counters.get('scrape_requests_total', 0)}",
                "",
                "# HELP scrape_success_total Successful scrape responses",
                "# TYPE scrape_success_total counter",
                f"scrape_success_total {self._counters.get('scrape_success_total', 0)}",
                "",
                "# HELP scrape_error_total Failed scrape responses",
                "# TYPE scrape_error_total counter",
                f"scrape_error_total {self._counters.get('scrape_error_total', 0)}",
                "",
                "",
                # Cache result counters, labelled by cache backend.  The
                # ``backend`` label is the operator-configured backend name
                # (``sqlite``/``memory``/``redis``/``tiered``) — never user input.
                # When labelled series exist they replace the plain series
                # (no double counting).
                *self._cache_result_lines(
                    "cache_hits_total",
                    "Cache hits, by cache backend",
                ),
                *self._cache_result_lines(
                    "cache_misses_total",
                    "Cache misses, by cache backend",
                ),
                *self._cache_result_lines(
                    "cache_stale_hits_total",
                    "Stale cache served on error, by cache backend",
                ),
                "# HELP extraction_requests_total Total extraction requests",
                "# TYPE extraction_requests_total counter",
                f"extraction_requests_total {self._counters.get('extraction_requests_total', 0)}",
                "",
                "# HELP extraction_success_total Successful extraction responses",
                "# TYPE extraction_success_total counter",
                f"extraction_success_total {self._counters.get('extraction_success_total', 0)}",
                "",
                "# HELP extraction_error_total Failed extraction responses",
                "# TYPE extraction_error_total counter",
                f"extraction_error_total {self._counters.get('extraction_error_total', 0)}",
                "",
                "# HELP jobs_created_total Total async jobs created",
                "# TYPE jobs_created_total counter",
                f"jobs_created_total {self._counters.get('jobs_created_total', 0)}",
                "",
                "# HELP jobs_running Currently running async jobs",
                "# TYPE jobs_running gauge",
                f"jobs_running {self._gauges.get('jobs_running', 0)}",
                "",
                "# HELP jobs_succeeded_total Successful async jobs",
                "# TYPE jobs_succeeded_total counter",
                f"jobs_succeeded_total {self._counters.get('jobs_succeeded_total', 0)}",
                "",
                "# HELP jobs_failed_total Failed async jobs",
                "# TYPE jobs_failed_total counter",
                f"jobs_failed_total {self._counters.get('jobs_failed_total', 0)}",
                "",
                "# HELP jobs_cancelled_total Cancelled async jobs",
                "# TYPE jobs_cancelled_total counter",
                f"jobs_cancelled_total {self._counters.get('jobs_cancelled_total', 0)}",
                "",
                "# HELP jobs_queue_size Number of jobs waiting in queue",
                "# TYPE jobs_queue_size gauge",
                f"jobs_queue_size {self._gauges.get('jobs_queue_size', 0)}",
                "",
                "# HELP scrape_duration_ms Total scrape duration in ms (for avg)",
                "# TYPE scrape_duration_ms counter",
                f"scrape_duration_ms_sum {self._latencies.get('scrape_duration_ms_sum', 0.0)}",
                "",
            ]

            # Cache cleanup counters
            for counter_name, help_text, suffix in [
                ("cache_cleanup_runs_total", "Total cache cleanup runs", ""),
                (
                    "cache_cleanup_deleted_entries_total",
                    "Total cache entries deleted by cleanup",
                    "",
                ),
                ("cache_cleanup_errors_total", "Total cache cleanup errors", ""),
                ("cache_vacuum_runs_total", "Total cache VACUUM runs", ""),
                ("cache_vacuum_errors_total", "Total cache VACUUM errors", ""),
            ]:
                val = self._counters.get(counter_name, 0)
                lines.append(f"# HELP {counter_name} {help_text}")
                lines.append(f"# TYPE {counter_name} counter")
                lines.append(f"{counter_name}{suffix} {val}")
                lines.append("")

            # Search result cache counters (hits/misses carry the ``backend``
            # label when the cache layer was built with one; the error counter
            # stays unlabelled — it tracks search executions, not the backend).
            for counter_name, help_text in [
                ("search_cache_hits_total", "Search result cache hits, by cache backend"),
                ("search_cache_misses_total", "Search result cache misses, by cache backend"),
                (
                    "search_cache_stale_hits_total",
                    "Stale search cache entries served on provider error, by cache backend",
                ),
            ]:
                lines.extend(self._cache_result_lines(counter_name, help_text))
            for counter_name, help_text in [
                (
                    "search_cache_errors_total",
                    "Search executions that failed (before any stale fallback)",
                ),
            ]:
                val = self._counters.get(counter_name, 0)
                lines.append(f"# HELP {counter_name} {help_text}")
                lines.append(f"# TYPE {counter_name} counter")
                lines.append(f"{counter_name} {val}")
                lines.append("")

            # Browser blocking / network-capture counters (ticket #183).
            # The ``backend`` label is the browser backend name — a bounded
            # operator-configured set, never user input.
            for counter_name, help_text in [
                (
                    "browser_block_requests_total",
                    "Browser fetches that requested ad/domain/resource blocking, by backend",
                ),
                (
                    "browser_network_capture_total",
                    "Browser fetches that requested background network capture, by backend",
                ),
            ]:
                lines.extend(self._cache_result_lines(counter_name, help_text))

            # Search request counters (API-level)
            for counter_name, help_text in [
                ("search_requests_total", "Total search requests received"),
                ("search_success_total", "Successful search responses"),
                ("search_error_total", "Failed search responses"),
            ]:
                val = self._counters.get(counter_name, 0)
                lines.append(f"# HELP {counter_name} {help_text}")
                lines.append(f"# TYPE {counter_name} counter")
                lines.append(f"{counter_name} {val}")
                lines.append("")

            lines.append("# HELP search_duration_ms Total search duration in ms (for avg)")
            lines.append("# TYPE search_duration_ms counter")
            lines.append(
                f"search_duration_ms_sum {self._latencies.get('search_duration_ms_sum', 0.0)}"
            )
            lines.append("")

            # Search fallback counter (API-level)
            for counter_name, help_text in [
                ("search_fallbacks_total", "Search requests that required a provider fallback"),
            ]:
                val = self._counters.get(counter_name, 0)
                lines.append(f"# HELP {counter_name} {help_text}")
                lines.append(f"# TYPE {counter_name} counter")
                lines.append(f"{counter_name} {val}")
                lines.append("")

            # Per-provider search counters.  The ``provider`` label is a
            # bounded, operator-configured set — never user input.
            for counter_name, help_text in [
                ("search_provider_attempts_total", "Search attempts made, by provider"),
                (
                    "search_provider_success_total",
                    "Successful search responses, by provider",
                ),
                ("search_provider_error_total", "Failed search responses, by provider"),
            ]:
                lines.append(f"# HELP {counter_name} {help_text}")
                lines.append(f"# TYPE {counter_name} counter")
                for labels, val in sorted(self._labeled_counters.get(counter_name, {}).items()):
                    label_part = ",".join(
                        f'"{key}"="{self._escape_label(value)}"' for key, value in labels
                    )
                    lines.append(f"{counter_name}{{{label_part}}} {val}")
                lines.append("")

            lines.append("")

            # Transcript result cache counters (hits/misses carry the
            # ``backend`` label when the cache layer was built with one).
            for counter_name, help_text in [
                ("transcript_cache_hits_total", "Transcript result cache hits, by cache backend"),
                (
                    "transcript_cache_misses_total",
                    "Transcript result cache misses, by cache backend",
                ),
                (
                    "transcript_cache_stale_hits_total",
                    "Stale transcript cache entries served on provider error, by cache backend",
                ),
            ]:
                lines.extend(self._cache_result_lines(counter_name, help_text))
            for counter_name, help_text in [
                (
                    "transcript_cache_errors_total",
                    "Transcript cache read/write errors (degraded to live/uncached)",
                ),
            ]:
                val = self._counters.get(counter_name, 0)
                lines.append(f"# HELP {counter_name} {help_text}")
                lines.append(f"# TYPE {counter_name} counter")
                lines.append(f"{counter_name} {val}")
                lines.append("")

            # Cache-backend infrastructure metrics.  The ``backend`` label is
            # the operator-configured backend name (``sqlite``/``memory``/
            # ``redis``) — a bounded set, never user input.
            lines.extend(
                self._labeled_counter_lines(
                    "cache_backend_errors_total",
                    "Cache backend operation errors, by backend",
                )
            )
            lines.extend(
                self._labeled_counter_lines(
                    "cache_backend_duration_ms_sum",
                    "Cache backend operation duration in ms (for avg), by backend",
                )
            )
            lines.extend(
                self._labeled_gauge_lines(
                    "cache_backend_up",
                    "Cache backend connection state (1 = up, 0 = down), by backend",
                )
            )

            # Transcript request counters (API-level)
            for counter_name, help_text in [
                ("transcript_requests_total", "Total transcript requests received"),
                ("transcript_success_total", "Successful transcript responses"),
                ("transcript_error_total", "Failed transcript responses"),
            ]:
                val = self._counters.get(counter_name, 0)
                lines.append(f"# HELP {counter_name} {help_text}")
                lines.append(f"# TYPE {counter_name} counter")
                lines.append(f"{counter_name} {val}")
                lines.append("")

            # Transcript router fallback counter (API-level)
            val = self._counters.get("transcript_fallbacks_total", 0)
            lines.append(
                "# HELP transcript_fallbacks_total "
                "Transcript requests that required a provider fallback"
            )
            lines.append("# TYPE transcript_fallbacks_total counter")
            lines.append(f"transcript_fallbacks_total {val}")
            lines.append("")

            # Transcript error counter (API-level)
            val = self._counters.get("transcript_error_total", 0)
            lines.append("# HELP transcript_error_total Failed transcript responses")
            lines.append("# TYPE transcript_error_total counter")
            lines.append(f"transcript_error_total {val}")
            lines.append("")

            # Per-provider transcript counters.  The ``provider`` label is a
            # bounded, operator-configured set — never user input.
            for counter_name, help_text in [
                ("transcript_provider_attempts_total", "Transcript attempts made, by provider"),
                (
                    "transcript_provider_success_total",
                    "Successful transcript responses, by provider",
                ),
                ("transcript_provider_error_total", "Failed transcript responses, by provider"),
            ]:
                lines.append(f"# HELP {counter_name} {help_text}")
                lines.append(f"# TYPE {counter_name} counter")
                for labels, val in sorted(self._labeled_counters.get(counter_name, {}).items()):
                    label_part = ",".join(
                        f'"{key}"="{self._escape_label(value)}"' for key, value in labels
                    )
                    lines.append(f"{counter_name}{{{label_part}}} {val}")
                lines.append("")

            # Transcript latency
            lines.append("# HELP transcript_duration_ms Total transcript duration in ms (for avg)")
            lines.append("# TYPE transcript_duration_ms counter")
            lines.append(
                f"transcript_duration_ms_sum "
                f"{self._latencies.get('transcript_duration_ms_sum', 0.0)}"
            )
            lines.append("")

            # Auth counters
            for counter_name, help_text in [
                ("auth_requests_total", "Total authenticated requests"),
                ("auth_failures_total", "Total authentication failures"),
            ]:
                val = self._counters.get(counter_name, 0)
                lines.append(f"# HELP {counter_name} {help_text}")
                lines.append(f"# TYPE {counter_name} counter")
                lines.append(f"{counter_name} {val}")
                lines.append("")

            # Per-browser-backend counters.  The ``backend`` label is a
            # bounded, operator-configured set of backend names (e.g.
            # ``botasaurus``, ``camofox``) — never a URL or other user input.
            for counter_name, help_text in [
                ("browser_backend_attempt_total", "Browser fetch attempts made, by backend"),
                (
                    "browser_backend_success_total",
                    "Successful browser fetches, by backend",
                ),
                ("browser_backend_error_total", "Failed browser fetches, by backend"),
                (
                    "browser_backend_fallback_total",
                    "Browser fetches that required a fallback backend",
                ),
            ]:
                lines.append(f"# HELP {counter_name} {help_text}")
                lines.append(f"# TYPE {counter_name} counter")
                for labels, val in sorted(self._labeled_counters.get(counter_name, {}).items()):
                    label_part = ",".join(
                        f'"{key}"="{self._escape_label(value)}"' for key, value in labels
                    )
                    lines.append(f"{counter_name}{{{label_part}}} {val}")
                lines.append("")

            # Proxy counters
            for counter_name, help_text in [
                ("proxy_requests_total", "Total scrape requests routed through a proxy"),
                ("proxy_errors_total", "Total proxy-related errors"),
            ]:
                val = self._counters.get(counter_name, 0)
                lines.append(f"# HELP {counter_name} {help_text}")
                lines.append(f"# TYPE {counter_name} counter")
                lines.append(f"{counter_name} {val}")
                lines.append("")

            # Plugin gauges
            for gauge_name in [
                "plugins_loaded",
                "plugins_failed",
                "plugins_disabled",
            ]:
                val = self._gauges.get(gauge_name, 0)
                help_text = (
                    "Total number of plugins currently loaded"
                    if gauge_name == "plugins_loaded"
                    else "Total number of plugins that failed to load"
                    if gauge_name == "plugins_failed"
                    else "Total number of plugins that are disabled (not enabled)"
                )
                lines.append(f"# HELP {gauge_name} {help_text}")
                lines.append(f"# TYPE {gauge_name} gauge")
                lines.append(f"{gauge_name} {val}")
                lines.append("")

            # Plugin provider call counter
            val = self._counters.get("plugin_provider_calls_total", 0)
            lines.append("# HELP plugin_provider_calls_total Total plugin provider calls")
            lines.append("# TYPE plugin_provider_calls_total counter")
            lines.append(f"plugin_provider_calls_total {val}")
            lines.append("")

            # Plugin provider duration sums
            for counter_name, help_text in [
                (
                    "plugin_provider_duration_ms_sum_search",
                    "Total milliseconds spent in plugin search provider calls",
                ),
                (
                    "plugin_provider_duration_ms_sum_transcript",
                    "Total milliseconds spent in plugin transcript provider calls",
                ),
            ]:
                val = self._latencies.get(counter_name, 0.0)
                lines.append(f"# HELP {counter_name} {help_text}")
                lines.append(f"# TYPE {counter_name} counter")
                lines.append(f"{counter_name} {val}")
                lines.append("")

            # Plugin provider-labelled counters (same format as search_provider)
            for counter_name, help_text in [
                (
                    "plugin_provider_attempts_total",
                    "Plugin provider attempts, by provider",
                ),
                (
                    "plugin_provider_success_total",
                    "Plugin provider successes, by provider",
                ),
                (
                    "plugin_provider_errors_total",
                    "Plugin provider errors, by provider",
                ),
            ]:
                lines.append(f"# HELP {counter_name} {help_text}")
                lines.append(f"# TYPE {counter_name} counter")
                for labels, val in sorted(self._labeled_counters.get(counter_name, {}).items()):
                    label_part = ",".join(
                        f'"{key}"="{self._escape_label(value)}"' for key, value in labels
                    )
                    lines.append(f"{counter_name}{{{label_part}}} {val}")
                lines.append("")

            # Gauges
            for gauge_name in [
                "cache_size_bytes",
                "cache_entries_total",
                "cache_expired_entries_total",
                "search_cache_entries_total",
                "search_cache_size_bytes",
                "transcript_cache_entries_total",
                "transcript_cache_size_bytes",
            ]:
                val = self._gauges.get(gauge_name, 0)
                lines.append(f"# HELP {gauge_name} {gauge_name.replace('_', ' ')}")
                lines.append(f"# TYPE {gauge_name} gauge")
                lines.append(f"{gauge_name} {val}")
                lines.append("")

        return "\n".join(lines)


# Module-level singleton.
_metrics: MetricsCollector | None = None


def get_metrics() -> MetricsCollector:
    global _metrics
    if _metrics is None:
        _metrics = MetricsCollector()
    return _metrics
