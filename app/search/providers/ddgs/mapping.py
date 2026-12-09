"""Mapping between the normalized search domain and DDGS concepts.

DDGS-specific names — the library import path, the ``DDGS`` client, the
method names (``text``/``news``/``images``/``videos``), the ``safesearch``
values (``on``/``moderate``/``off``), the ``timelimit`` codes (``d``/``w``/
``m``/``y``), the ``region`` format (``us-en``), the ``backend`` engine
names and the library exception classes — live **only** in this module and
the provider. The provider-agnostic domain (:mod:`app.search.models`) never
references them, and DDGS details never leak into public domain types.

Vertical mapping
================

The domain has no ``books`` vertical, so the DDGS ``books()`` method is
deliberately not advertised (see ticket #158: "books only if a matching
vertical exists; otherwise not advertised")::

    web    -> DDGS.text()
    news   -> DDGS.news()
    images -> DDGS.images()
    videos -> DDGS.videos()

Filter mapping
==============

============================================  ==========================
Normalized                                    DDGS parameter
============================================  ==========================
``query``                                     ``query`` (positional)
``safe_search`` off/moderate/strict           ``safesearch`` off/moderate/on
``time_range`` day/week/month/year            ``timelimit`` d/w/m/y
``language`` (e.g. ``en-US``)                 ``region`` (e.g. ``us-en``)
configured ``default_region``                 ``region``
``sources`` (validated backends)              ``backend`` (comma list)
``page``                                      ``page``
``limit`` / configured ``max_results``        ``max_results``
============================================  ==========================

Backend validation
==================

``SearchQuery.sources`` maps to DDGS ``backend`` values. DDGS silently
warns-and-skips unknown backend names, so this module validates the
requested sources against the backend list known **per vertical** before
anything is forwarded — an unknown backend is rejected, never blindly
passed through. The authoritative list is read from the installed ddgs
package (``ddgs.ddgs.ENGINES``); :data:`KNOWN_BACKENDS_SNAPSHOT` is a
fallback for validation messages when the registry cannot be read.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from app.search.models import SafeSearch, TimeRange, Vertical

#: The stable public provider name.
NAME = "ddgs"

#: Domain vertical → DDGS client method name. ``books`` is intentionally
#: absent: the domain has no matching vertical.
VERTICAL_TO_METHOD: dict[Vertical, str] = {
    Vertical.WEB: "text",
    Vertical.NEWS: "news",
    Vertical.IMAGES: "images",
    Vertical.VIDEOS: "videos",
}

#: Verticals this provider supports, in capabilities-report order.
SUPPORTED_VERTICALS: tuple[Vertical, ...] = tuple(VERTICAL_TO_METHOD)

#: Normalized safe-search level → DDGS ``safesearch`` value.
SAFE_SEARCH_TO_DDGS: dict[SafeSearch, str] = {
    SafeSearch.OFF: "off",
    SafeSearch.MODERATE: "moderate",
    SafeSearch.STRICT: "on",
}

#: Normalized time range → DDGS ``timelimit`` code.
TIME_RANGE_TO_DDGS: dict[TimeRange, str] = {
    TimeRange.DAY: "d",
    TimeRange.WEEK: "w",
    TimeRange.MONTH: "m",
    TimeRange.YEAR: "y",
}

#: The DDGS backend value meaning "let the library choose".
AUTO_BACKEND = "auto"

#: Backend names per DDGS category, snapshotted from ddgs 9.x (the tested
#: version). Used as a fallback when the installed package's engine
#: registry cannot be read; :func:`known_backends` prefers the live
#: registry so newly added engines are never wrongly rejected.
KNOWN_BACKENDS_SNAPSHOT: dict[str, tuple[str, ...]] = {
    "text": ("brave", "duckduckgo", "grokipedia", "mojeek", "startpage", "wikipedia", "yahoo"),
    "images": ("bing", "duckduckgo"),
    "news": ("bing", "duckduckgo", "yahoo"),
    "videos": ("duckduckgo",),
}


def vertical_to_method(vertical: Vertical) -> str | None:
    """Return the DDGS client method name for a vertical, or ``None``."""
    return VERTICAL_TO_METHOD.get(vertical)


def known_backends(category: str) -> tuple[str, ...]:
    """Return the backend names DDGS knows for a category (e.g. ``text``).

    Reads the live engine registry from the installed ddgs package when
    possible; falls back to :data:`KNOWN_BACKENDS_SNAPSHOT`.
    """
    try:
        from ddgs.ddgs import ENGINES  # noqa: PLC0415 - optional dependency

        engines = ENGINES.get(category)
        if engines:
            return tuple(sorted(engines))
    except Exception:  # noqa: BLE001 - any import/read failure uses the snapshot
        pass
    return KNOWN_BACKENDS_SNAPSHOT.get(category, ())


def language_to_region(language: str | None) -> str | None:
    """Convert a BCP-47 style language tag to a DDGS ``region`` value.

    DDGS regions are ``<country>-<language>`` pairs (e.g. ``us-en``). A
    ``lang-COUNTRY`` tag maps directly (``en-US`` → ``us-en``); a bare
    language tag has no country component and maps to ``None`` (the caller
    then keeps the configured default region and reports the degradation).
    """
    if not language:
        return None
    parts = language.strip().split("-")
    if len(parts) != 2:
        return None
    language_part, country_part = parts
    if not (language_part.isalpha() and country_part.isalpha()):
        return None
    return f"{country_part.lower()}-{language_part.lower()}"


def _ddgs_exception_classes() -> tuple[type[BaseException], ...]:
    """Resolve the ddgs exception classes when the library is installed.

    Returns an empty tuple when ddgs is not importable, so error mapping
    degrades gracefully instead of raising at import time.
    """
    try:
        from ddgs import exceptions  # noqa: PLC0415 - optional dependency

        return (
            exceptions.RatelimitException,
            exceptions.TimeoutException,
            exceptions.DDGSException,
        )
    except Exception:  # noqa: BLE001 - ddgs not installed
        return ()


def is_ratelimit_exception(exc: BaseException) -> bool:
    """True when ``exc`` is a ddgs rate-limit exception."""
    classes = _ddgs_exception_classes()
    return bool(classes) and isinstance(exc, classes[0])


def is_timeout_exception(exc: BaseException) -> bool:
    """True when ``exc`` is a ddgs timeout exception."""
    classes = _ddgs_exception_classes()
    return bool(classes) and isinstance(exc, classes[1])


def is_ddgs_exception(exc: BaseException) -> bool:
    """True when ``exc`` is any ddgs library exception."""
    classes = _ddgs_exception_classes()
    return bool(classes) and isinstance(exc, classes[2])


def is_no_results_exception(exc: BaseException) -> bool:
    """True when a ddgs exception means "the search ran, nothing matched".

    DDGS signals an empty result set by raising ``DDGSException("No results
    found.")``; the provider maps that to an empty response, not an error.
    """
    if not is_ddgs_exception(exc):
        return False
    message = str(exc).lower()
    return "no results" in message


def parse_iso_datetime(value: Any) -> datetime | None:
    """Parse a DDGS date string (ISO 8601) into a timezone-aware datetime.

    DDGS normalizes engine dates to ISO strings (epoch ints are converted
    by the library itself); anything unparseable maps to ``None`` (unknown
    date), never to a raise. Naive datetimes are assumed UTC.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed
