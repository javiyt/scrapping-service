"""Single source of truth for the scraper-api service version.

The version is read from the installed package metadata (``pyproject.toml``
``project.version``).  When running from source without an installed
distribution (e.g. some test environments), fall back to the constant below —
keep it in sync with ``pyproject.toml``.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version

_FALLBACK_VERSION = "3.2.1"

try:
    __version__ = _pkg_version("scraper-api")
except PackageNotFoundError:  # pragma: no cover - source checkout without install
    __version__ = _FALLBACK_VERSION
