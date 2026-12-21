"""Request-blocking policy and background network capture (ticket #183).

This module holds the *pure* logic for the browser hardening options — no
driver, no HTTP, no I/O beyond loading an optional blocklist file:

* :class:`DomainBlocklist` — the bundled, updatable ad/tracker domain list
  (``app/scraper/data/ad_blocklist.txt``, source and license documented in
  the file header) plus per-request :attr:`RequestPolicy.block_domains`,
  with subdomain-aware matching.
* :class:`RequestPolicy` — resolves ``block_ads`` / ``block_domains`` /
  ``block_resources`` into the concrete knobs a browser backend can honour
  (URL patterns for CDP ``Network.setBlockedURLs``, resource-type sets) and
  reports which resource types a backend cannot honour so it can emit a
  capability warning instead of failing.
* :class:`NetworkCaptureCollector` — the bounded, filtered collection of
  background XHR/fetch calls captured by the in-page spy
  (:data:`NETWORK_SPY_JS`).  Enforces entry and body-size caps, text-only
  bodies, and the domain/SSRF policy for every URL the capture exposes.
  Request headers are never part of a captured entry.

Backends (Botasaurus, Camofox, the interactive browser API) wire these
pieces into their fetch/interaction flows; see ``app/scraper/browser_fetcher``
and ``app/browser/service``.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger("scraper-api.network_policy")

# Resource types accepted by ``block_resources``.
SUPPORTED_BLOCK_RESOURCES = ("image", "media", "font", "stylesheet")

# Resource types captured by default (XHR/fetch — the API data behind a page).
DEFAULT_CAPTURE_RESOURCE_TYPES = ("xhr", "fetch")

# Bounds for the network capture (enforced even when the caller asks for more).
MAX_CAPTURE_ENTRIES = 200
MAX_CAPTURE_BODY_BYTES = 256 * 1024
DEFAULT_CAPTURE_MAX_ENTRIES = 50
DEFAULT_CAPTURE_MAX_BODY_BYTES = 64 * 1024

_BUNDLED_BLOCKLIST = Path(__file__).parent / "data" / "ad_blocklist.txt"

# The missing-bundled-blocklist warning is logged at most once per process:
# it fires on *every* blocklist load (i.e. every scrape with ad blocking
# enabled), and an unthrottled warning filled the journal with 2,343 lines
# in a single day (2026-12-20/21, stale image predating ticket #250).
_bundled_blocklist_missing_warned = False


# ============================================================== blocklist


class DomainBlocklist:
    """An immutable set of blocked domains with subdomain-aware matching.

    Built from the bundled list by default; ``load_file`` replaces it with a
    custom list (one domain per line, ``#`` comments and blank lines
    ignored) so deployments can keep the list up to date without a release.
    """

    def __init__(self, domains: frozenset[str]) -> None:
        self._domains = domains

    @property
    def domains(self) -> frozenset[str]:
        return self._domains

    def __len__(self) -> int:
        return len(self._domains)

    @classmethod
    def bundled(cls) -> DomainBlocklist:
        return cls.from_file(_BUNDLED_BLOCKLIST)

    @classmethod
    def from_file(cls, path: str | Path) -> DomainBlocklist:
        """Load a blocklist file.  A missing/unreadable file is a hard error
        for *custom* lists (fail fast, name the path) but falls back to the
        bundled list when the path is the bundled one and simply absent."""
        global _bundled_blocklist_missing_warned
        path = Path(path)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            if path == _BUNDLED_BLOCKLIST:
                if not _bundled_blocklist_missing_warned:
                    _bundled_blocklist_missing_warned = True
                    logger.warning(
                        "Bundled ad blocklist missing (%s) — ad blocking disabled "
                        "(warning logged once per process)",
                        path,
                    )
                return cls(frozenset())
            raise ValueError(f"Ad blocklist file not readable: {path} ({exc})") from exc
        domains: set[str] = set()
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            domains.add(_normalise_domain(line))
        domains.discard("")
        return cls(frozenset(d for d in domains if d))

    @classmethod
    def from_settings(cls, custom_path: str | None = None) -> DomainBlocklist:
        """Bundled list, replaced by *custom_path* when configured.

        The env override ``SCRAPER_BROWSER_AD_BLOCKLIST_PATH`` wins over the
        configured path (consistent with every other ``SCRAPER_*`` setting).
        """
        path = os.environ.get("SCRAPER_BROWSER_AD_BLOCKLIST_PATH") or custom_path
        if path:
            return cls.from_file(path)
        return cls.bundled()

    def matches(self, host: str) -> bool:
        """``True`` when *host* is blocked, including any subdomain.

        ``doubleclick.net`` blocks ``doubleclick.net``,
        ``stats.doubleclick.net`` — but not ``doubleclick.net.evil.com``
        (suffix must be a domain boundary, not a character prefix).
        """
        host = (host or "").lower().rstrip(".")
        if not host or not self._domains:
            return False
        if host in self._domains:
            return True
        for domain in self._domains:
            if host.endswith("." + domain):
                return True
        return False


def _normalise_domain(value: str) -> str:
    """Lower-case, strip scheme/port/path/leading dot from a domain entry."""
    value = value.strip().lower()
    if "://" in value:
        value = urlparse(value).hostname or ""
    else:
        value = value.split("/", 1)[0]
    value = value.split(":", 1)[0]
    return value.lstrip(".").strip()


# ============================================================ request policy


@dataclass(frozen=True)
class RequestPolicy:
    """Resolved per-request blocking options.

    ``block_ads`` pulls in the ad/tracker blocklist; ``block_domains`` adds
    caller-supplied domains (subdomains included); ``block_resources`` names
    resource types to block.  An policy with nothing set is inert
    (:attr:`is_active` is ``False``) and backends skip all work.
    """

    block_ads: bool = False
    block_domains: tuple[str, ...] = ()
    block_resources: tuple[str, ...] = ()
    blocklist: DomainBlocklist = field(default_factory=DomainBlocklist)

    @property
    def is_active(self) -> bool:
        return bool(self.block_ads or self.block_domains or self.block_resources)

    def matches_host(self, host: str) -> bool:
        """``True`` when *host* must be blocked (ads list or explicit list)."""
        host = (host or "").lower()
        if self.block_ads and self.blocklist.matches(host):
            return True
        for domain in self.block_domains:
            domain = _normalise_domain(domain)
            if domain and (host == domain or host.endswith("." + domain)):
                return True
        return False

    def blocked_url_patterns(self) -> list[str]:
        """CDP ``Network.setBlockedURLs`` patterns for every blocked domain.

        Both the apex (``*://domain/*``) and one subdomain wildcard level
        (``*://*.domain/*``) are emitted — CDP glob matching treats them
        separately, and this covers arbitrarily deep subdomains via the
        ``*.`` pattern.
        """
        domains: set[str] = set()
        if self.block_ads:
            domains.update(self.blocklist.domains)
        for domain in self.block_domains:
            normalised = _normalise_domain(domain)
            if normalised:
                domains.add(normalised)
        patterns: list[str] = []
        for domain in sorted(domains):
            patterns.append(f"*://*.{domain}/*")
            patterns.append(f"*://{domain}/*")
        return patterns

    def unsupported_resources(self, honoured: tuple[str, ...] = ()) -> list[str]:
        """Resource types this backend cannot honour.

        *honoured* is the subset the backend *can* block (e.g. Botasaurus
        blocks images at driver-construction time); everything else must be
        reported in the response ``warnings`` rather than silently ignored.
        """
        honoured_set = set(honoured)
        return [r for r in self.block_resources if r not in honoured_set]


# ========================================================= network capture


@dataclass(frozen=True)
class CaptureOptions:
    """Bounded options for background network capture.

    ``url_contains`` keeps only URLs containing *all* of the given
    substrings; ``resource_types`` restricts capture to the listed types
    (default ``xhr``/``fetch``); ``max_entries`` and ``max_body_bytes`` cap
    the exposed capture (hard ceiling :data:`MAX_CAPTURE_ENTRIES`).
    """

    enabled: bool = False
    url_contains: tuple[str, ...] = ()
    resource_types: tuple[str, ...] = DEFAULT_CAPTURE_RESOURCE_TYPES
    max_entries: int = DEFAULT_CAPTURE_MAX_ENTRIES
    max_body_bytes: int = DEFAULT_CAPTURE_MAX_BODY_BYTES

    @property
    def is_active(self) -> bool:
        return self.enabled


@dataclass
class CapturedRequest:
    """One captured background request/response.

    Deliberately carries **no request headers** — captured entries never
    expose credentials or cookies.  ``body`` is ``None`` for non-textual
    content types or when the body exceeded the size cap
    (``body_truncated``).
    """

    url: str
    method: str
    status: int | None
    content_type: str
    resource_type: str
    body: str | None = None
    body_truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "method": self.method,
            "status": self.status,
            "content_type": self.content_type,
            "resource_type": self.resource_type,
            "body": self.body,
            "body_truncated": self.body_truncated,
        }


# Text-ish content types kept in the capture; everything else (images,
# binaries, fonts, videos, …) is recorded without a body.
_TEXT_CONTENT_PREFIXES = ("text/", "application/json", "application/xml", "javascript/")
_TEXT_CONTENT_EXACT = ("application/javascript", "application/x-javascript")

# Response header names that must never leak into a captured entry even if a
# backend hands them over (belt-and-braces; the collector only reads the
# fields below).
_SENSITIVE_HEADER_MARKERS = ("authorization", "cookie", "set-cookie", "proxy-authenticate")


def _is_text_content_type(content_type: str) -> bool:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if not ct:
        return False
    if ct in _TEXT_CONTENT_EXACT:
        return True
    return any(ct.startswith(prefix) for prefix in _TEXT_CONTENT_PREFIXES) or ct.endswith("+json")


class NetworkCaptureCollector:
    """Bounded, filtered collection of captured network calls.

    ``record`` applies, in order: resource-type filter, ``url_contains``
    filter, the SSRF/domain policy (private and localhost URLs are never
    exposed), the entry cap, then the body handling (text-only, size cap).
    Entries past the cap are dropped and :attr:`truncated` is set.
    """

    def __init__(self, options: CaptureOptions) -> None:
        self._options = options
        self._entries: list[CapturedRequest] = []
        self._truncated = False

    @property
    def entries(self) -> list[CapturedRequest]:
        return list(self._entries)

    @property
    def truncated(self) -> bool:
        """``True`` when more requests were seen than the entry cap allows."""
        return self._truncated

    def to_list(self) -> list[dict[str, Any]]:
        return [entry.to_dict() for entry in self._entries]

    def record(
        self,
        url: str,
        method: str = "GET",
        status: int | None = None,
        content_type: str = "",
        resource_type: str = "xhr",
        body: str | None = None,
    ) -> bool:
        """Record one captured call.  Returns ``True`` when it was kept."""
        if not self._options.is_active:
            return False
        if not url:
            return False
        if not self.resource_type_allowed(resource_type):
            return False

        if not self._url_matches(url):
            return False
        if not self._url_is_safe(url):
            return False

        if len(self._entries) >= self._max_entries():
            self._truncated = True
            return False

        entry = CapturedRequest(
            url=url,
            method=(method or "GET").upper(),
            status=status,
            content_type=(content_type or "").split(";", 1)[0].strip(),
            resource_type=resource_type or "xhr",
        )
        if body is not None and _is_text_content_type(content_type):
            encoded = body.encode("utf-8", errors="replace")
            limit = self._max_body_bytes()
            if len(encoded) > limit:
                entry.body = encoded[:limit].decode("utf-8", errors="ignore")
                entry.body_truncated = True
            else:
                entry.body = body
        self._entries.append(entry)
        return True

    # ------------------------------------------------------------- internals

    def resource_type_allowed(self, resource_type: str) -> bool:
        allowed = self._options.resource_types
        if not allowed:
            return True
        return (resource_type or "").lower() in {t.lower() for t in allowed}

    def _url_matches(self, url: str) -> bool:
        needles = self._options.url_contains
        if not needles:
            return True
        lowered = url.lower()
        return all(needle.lower() in lowered for needle in needles if needle)

    def _url_is_safe(self, url: str) -> bool:
        """Captured URLs are exposed to clients — apply the SSRF policy so
        private/localhost hosts never appear in the capture."""
        from app.core.security import is_safe_url

        try:
            return is_safe_url(url, block_private_ips=True, block_localhost=True)
        except Exception:  # noqa: BLE001 - a parse failure just hides the entry
            return False

    def _max_entries(self) -> int:
        return max(1, min(self._options.max_entries, MAX_CAPTURE_ENTRIES))

    def _max_body_bytes(self) -> int:
        return max(0, min(self._options.max_body_bytes, MAX_CAPTURE_BODY_BYTES))


def is_sensitive_header(name: str) -> bool:
    """``True`` for headers that must never appear in captured data."""
    lowered = (name or "").lower()
    return any(marker in lowered for marker in _SENSITIVE_HEADER_MARKERS)


# ============================================================ capture filter


def parse_capture_options(config: dict[str, Any] | None) -> CaptureOptions:
    """Build :class:`CaptureOptions` from a request-level config dict.

    Unknown/invalid values fall back to defaults; bounds are clamped by the
    collector, so this never raises.
    """
    if not config:
        return CaptureOptions(enabled=False)
    url_contains = tuple(str(v) for v in config.get("url_contains") or [] if str(v))
    resource_types = (
        tuple(str(v).lower() for v in config.get("resource_types") or [] if str(v))
        or DEFAULT_CAPTURE_RESOURCE_TYPES
    )
    max_entries = int(config.get("max_entries") or DEFAULT_CAPTURE_MAX_ENTRIES)
    max_body = int(config.get("max_body_bytes") or DEFAULT_CAPTURE_MAX_BODY_BYTES)
    return CaptureOptions(
        enabled=bool(config.get("capture_requests", False)),
        url_contains=url_contains,
        resource_types=resource_types,
        max_entries=max_entries,
        max_body_bytes=max_body,
    )


def parse_request_policy(
    config: dict[str, Any] | None,
    blocklist: DomainBlocklist,
) -> RequestPolicy:
    """Build a :class:`RequestPolicy` from a request-level config dict."""
    if not config:
        return RequestPolicy(blocklist=blocklist)
    resources = tuple(
        str(v).lower()
        for v in config.get("block_resources") or []
        if str(v).lower() in SUPPORTED_BLOCK_RESOURCES
    )
    domains = tuple(str(v) for v in config.get("block_domains") or [] if str(v))
    return RequestPolicy(
        block_ads=bool(config.get("block_ads", False)),
        block_domains=domains,
        block_resources=resources,
        blocklist=blocklist,
    )


# ============================================================== capture spy

# The in-page spy installed by browser backends (Botasaurus via CDP
# ``Page.addScriptToEvaluateOnNewDocument``) and by the interactive browser
# API (via evaluate).  It monkey-patches ``window.fetch`` and
# ``XMLHttpRequest`` to record background API calls into
# ``window.__scraperCapture``: url, method, status, content type and a
# size-capped *text* body.  No request headers are ever recorded.  The spy
# is idempotent and survives nothing across document loads — backends
# re-install it per navigation.
NETWORK_SPY_JS = """
(() => {
  if (window.__scraperCaptureInstalled) { return; }
  window.__scraperCaptureInstalled = true;
  const cap = [];
  window.__scraperCapture = cap;
  const MAX = 200;
  const BODY_LIMIT = 65536;
  const record = (entry) => {
    try {
      if (cap.length < MAX) { cap.push(entry); }
    } catch (e) { /* never break the page */ }
  };
  const urlOf = (input) => {
    try {
      if (typeof input === 'string') { return input; }
      if (input && input.url) { return String(input.url); }
      return String(input);
    } catch (e) { return ''; }
  };
  const originalFetch = window.fetch;
  if (typeof originalFetch === 'function') {
    window.fetch = function (input, init) {
      const method = (init && init.method) || 'GET';
      const url = urlOf(input);
      const promise = originalFetch.apply(this, arguments);
      promise.then((response) => {
        try {
          const entry = {
            url: url, method: String(method).toUpperCase(),
            status: response.status,
            content_type: (response.headers && response.headers.get('content-type')) || '',
            resource_type: 'fetch', body: null,
          };
          record(entry);
          const contentType = entry.content_type.split(';')[0].trim().toLowerCase();
          const textual = contentType.startsWith('text/') || contentType.indexOf('json') !== -1
            || contentType.indexOf('xml') !== -1 || contentType.indexOf('javascript') !== -1;
          if (textual) {
            response.clone().text().then((text) => {
              entry.body = text ? text.slice(0, BODY_LIMIT) : null;
            }).catch(() => {});
          }
        } catch (e) { /* never break the page */ }
      }).catch(() => {});
      return promise;
    };
  }
  const OriginalXHR = window.XMLHttpRequest;
  if (typeof OriginalXHR === 'function') {
    const open = OriginalXHR.prototype.open;
    const send = OriginalXHR.prototype.send;
    OriginalXHR.prototype.open = function (method, url) {
      this.__scraperMethod = method;
      this.__scraperUrl = url;
      return open.apply(this, arguments);
    };
    OriginalXHR.prototype.send = function () {
      const xhr = this;
      xhr.addEventListener('load', function () {
        try {
          let body = null;
          try {
            const rt = String(xhr.responseType || '');
            if ((rt === '' || rt === 'text') && typeof xhr.response === 'string') {
              body = xhr.response.slice(0, BODY_LIMIT);
            }
          } catch (e) { body = null; }
          record({
            url: String(xhr.__scraperUrl || ''),
            method: String(xhr.__scraperMethod || 'GET').toUpperCase(),
            status: xhr.status,
            content_type: xhr.getResponseHeader('content-type') || '',
            resource_type: 'xhr', body: body,
          });
        } catch (e) { /* never break the page */ }
      });
      return send.apply(this, arguments);
    };
  }
})();
"""

__all__ = [
    "SUPPORTED_BLOCK_RESOURCES",
    "DEFAULT_CAPTURE_RESOURCE_TYPES",
    "MAX_CAPTURE_ENTRIES",
    "MAX_CAPTURE_BODY_BYTES",
    "DEFAULT_CAPTURE_MAX_ENTRIES",
    "DEFAULT_CAPTURE_MAX_BODY_BYTES",
    "DomainBlocklist",
    "RequestPolicy",
    "CaptureOptions",
    "CapturedRequest",
    "NetworkCaptureCollector",
    "NETWORK_SPY_JS",
    "is_sensitive_header",
    "parse_capture_options",
    "parse_request_policy",
]
