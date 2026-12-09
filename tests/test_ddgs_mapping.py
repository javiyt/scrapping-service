"""Tests for the DDGS domain ↔ library mapping module.

Pure mapping logic — no network, no library calls (the live engine
registry is only read opportunistically, with a static fallback).
"""

import pytest

from app.search.models import SafeSearch, TimeRange, Vertical
from app.search.providers.ddgs import mapping


class TestVerticalMapping:
    def test_supported_verticals(self):
        assert mapping.VERTICAL_TO_METHOD == {
            Vertical.WEB: "text",
            Vertical.NEWS: "news",
            Vertical.IMAGES: "images",
            Vertical.VIDEOS: "videos",
        }
        assert mapping.SUPPORTED_VERTICALS == (
            Vertical.WEB,
            Vertical.NEWS,
            Vertical.IMAGES,
            Vertical.VIDEOS,
        )

    def test_books_is_not_advertised(self):
        # The domain has no books vertical; books() must never be mapped.
        assert "books" not in mapping.VERTICAL_TO_METHOD.values()

    def test_vertical_to_method_unknown(self):
        assert mapping.vertical_to_method(Vertical.MUSIC) is None
        assert mapping.vertical_to_method(Vertical.SOCIAL) is None


class TestFilterMapping:
    @pytest.mark.parametrize(
        ("level", "expected"),
        [
            (SafeSearch.OFF, "off"),
            (SafeSearch.MODERATE, "moderate"),
            (SafeSearch.STRICT, "on"),
        ],
    )
    def test_safe_search(self, level, expected):
        assert mapping.SAFE_SEARCH_TO_DDGS[level] == expected

    @pytest.mark.parametrize(
        ("time_range", "expected"),
        [
            (TimeRange.DAY, "d"),
            (TimeRange.WEEK, "w"),
            (TimeRange.MONTH, "m"),
            (TimeRange.YEAR, "y"),
        ],
    )
    def test_time_range(self, time_range, expected):
        assert mapping.TIME_RANGE_TO_DDGS[time_range] == expected


class TestLanguageToRegion:
    @pytest.mark.parametrize(
        ("language", "expected"),
        [
            ("en-US", "us-en"),
            ("pt-BR", "br-pt"),
            ("es-ES", "es-es"),
            ("en", None),  # bare language has no country component
            (None, None),
            ("", None),
            ("english", None),
            ("en-U", "u-en"),  # both parts alpha → mapped as-is
        ],
    )
    def test_mapping(self, language, expected):
        assert mapping.language_to_region(language) == expected


class TestKnownBackends:
    def test_snapshot_covers_every_category(self):
        for category in ("text", "images", "news", "videos"):
            backends = mapping.KNOWN_BACKENDS_SNAPSHOT[category]
            assert backends
            assert "auto" not in backends

    def test_known_backends_prefers_live_registry(self):
        # ddgs is installed in the dev environment; the live registry must
        # at least agree with the snapshot for the video category.
        backends = mapping.known_backends("videos")
        assert backends
        assert "duckduckgo" in backends

    def test_known_backends_unknown_category_falls_back_to_empty(self, monkeypatch):
        # Force the live-registry read to fail and ask for an unknown one.
        import builtins

        real_import = builtins.__import__

        def _blocking_import(name, *args, **kwargs):
            if name.startswith("ddgs"):
                raise ImportError("blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _blocking_import)
        assert mapping.known_backends("nonexistent-category") == ()
        # A known category still resolves via the snapshot fallback.
        assert "duckduckgo" in mapping.known_backends("videos")


class TestNoResultsDetection:
    def test_no_results_message_detected(self):
        ddgs_exception = _ddgs_exception("No results found.")
        assert mapping.is_ddgs_exception(ddgs_exception)
        assert mapping.is_no_results_exception(ddgs_exception)

    def test_other_message_is_not_no_results(self):
        ddgs_exception = _ddgs_exception("query is mandatory.")
        assert mapping.is_ddgs_exception(ddgs_exception)
        assert not mapping.is_no_results_exception(ddgs_exception)

    def test_foreign_exception_is_not_ddgs(self):
        assert not mapping.is_ddgs_exception(ValueError("x"))
        assert not mapping.is_no_results_exception(ValueError("No results found."))
        assert not mapping.is_ratelimit_exception(ValueError("x"))
        assert not mapping.is_timeout_exception(ValueError("x"))

    def test_ratelimit_and_timeout_classes(self):
        from ddgs import exceptions

        assert mapping.is_ratelimit_exception(exceptions.RatelimitException("limited"))
        assert not mapping.is_timeout_exception(exceptions.RatelimitException("limited"))
        assert mapping.is_timeout_exception(exceptions.TimeoutException("slow"))
        assert not mapping.is_ratelimit_exception(exceptions.TimeoutException("slow"))


def _ddgs_exception(message: str):
    from ddgs import exceptions

    return exceptions.DDGSException(message)


class TestParseIsoDatetime:
    def test_iso_with_z(self):
        parsed = mapping.parse_iso_datetime("2026-01-02T03:04:05Z")
        assert parsed is not None
        assert parsed.utcoffset().total_seconds() == 0

    def test_iso_with_offset(self):
        parsed = mapping.parse_iso_datetime("2026-01-02T03:04:05+02:00")
        assert parsed is not None
        assert parsed.utcoffset().total_seconds() == 7200

    def test_naive_assumed_utc(self):
        parsed = mapping.parse_iso_datetime("2026-01-02T03:04:05")
        assert parsed is not None
        assert parsed.utcoffset().total_seconds() == 0

    def test_date_only(self):
        parsed = mapping.parse_iso_datetime("2026-02-03")
        assert parsed is not None
        assert (parsed.year, parsed.month, parsed.day) == (2026, 2, 3)

    @pytest.mark.parametrize("value", [None, "", "   ", "not-a-date", 123, 4.5, ["x"]])
    def test_unparseable_is_none(self, value):
        assert mapping.parse_iso_datetime(value) is None
