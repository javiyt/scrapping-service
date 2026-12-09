"""Request and response schemas for scraping endpoints."""

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.scraper.headers import (
    MAX_HEADERS,
    validate_header_name,
    validate_header_value,
)

# Regex / XPath length caps to guard against ReDoS and resource exhaustion
MAX_REGEX_LENGTH = 1000
MAX_XPATH_LENGTH = 10000


# ========================================================= ExtractField
class ExtractField(BaseModel):
    """Configuration for a single extracted field.

    Supports four field types:

    * ``text`` — inner text content (stripped).
    * ``html`` — inner HTML markup (preserves tag structure).
    * ``attr`` — value of an HTML attribute on the matched element.
    * ``object`` — nested structured extraction via sub-``fields``.

    Exactly one locator must be provided: ``selector``, ``xpath``,
    ``text_contains``, or ``text_regex``.
    """

    selector: str | None = Field(
        default=None,
        min_length=1,
        description="CSS selector to locate the element(s).",
    )
    xpath: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_XPATH_LENGTH,
        description="XPath expression to locate the element(s).",
    )
    text_contains: str | None = Field(
        default=None,
        min_length=1,
        description="Text search: find elements whose text content contains this string.",
    )
    text_regex: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_REGEX_LENGTH,
        description="Text search: find elements whose text content matches this regex pattern.",
    )
    regex: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_REGEX_LENGTH,
        description=(
            "Post-extraction regex applied to the extracted value. "
            "Use ``regex_group`` to capture a specific group from the match."
        ),
    )
    regex_group: int | None = Field(
        default=None,
        ge=0,
        description="Capture group index to use when ``regex`` is set (default 0 = full match).",
    )
    type: str = Field(
        default="text",
        pattern=r"^(text|html|attr|object)$",
        description="Type of value to extract.",
    )
    attribute: str | None = Field(
        default=None,
        description="Attribute name to read (only used when ``type`` is ``attr``).",
    )
    multiple: bool = Field(
        default=False,
        description="When ``True``, return a list of all matching results.",
    )
    default: Any = Field(
        default=None,
        description="Fallback value when no element matches.",
    )
    required: bool = Field(
        default=False,
        description="When ``True``, a failed match produces a structured extraction error.",
    )
    absolute_url: bool = Field(
        default=False,
        description="Convert the extracted URL from relative to absolute using the"
        " page URL as base.",
    )
    fields: dict[str, "ExtractField"] | None = Field(
        default=None,
        description="Nested field definitions (only used when ``type`` is ``object``).",
    )

    @model_validator(mode="after")
    def _check_exactly_one_locator(self) -> "ExtractField":
        locators = [
            self.selector,
            self.xpath,
            self.text_contains,
            self.text_regex,
        ]
        present = [
            name
            for name, val in zip(
                ["selector", "xpath", "text_contains", "text_regex"], locators, strict=True
            )
            if val is not None
        ]
        if len(present) == 0:
            raise ValueError(
                "Exactly one locator must be provided"
                ": selector, xpath, text_contains, or text_regex"
            )
        if len(present) > 1:
            comma_list = ", ".join(present)
            raise ValueError(f"Exactly one locator must be provided, but found: {comma_list}")
        if self.regex_group is not None and self.regex is None:
            raise ValueError("regex_group may only be set when regex is also set")
        return self


ExtractField.model_rebuild()


# ========================================================= ExtractConfig
class ExtractConfig(BaseModel):
    """Optional structured extraction applied at response time.

    Extraction runs *after* HTML normalization (if enabled), so it operates
    on the cleaned HTML.  When extraction is disabled (the default) the
    response does **not** include an ``extracted`` field.
    """

    enabled: bool = Field(
        default=False,
        description="Master toggle — must be ``True`` for any extraction to run.",
    )
    base_url: str | None = Field(
        default=None,
        description="Override base URL for relative-to-absolute URL conversion."
        " Falls back to ``final_url``, then the request ``url``.",
    )
    fields: dict[str, ExtractField] = Field(
        default_factory=dict,
        description="Map of field names to extraction field configurations.",
    )


# ========================================================== NormalizeConfig
class NormalizeConfig(BaseModel):
    """Optional HTML normalisation applied at response time.

    All fields default to ``False`` — normalization must be explicitly
    enabled per request.  The raw HTML stored in cache is never modified;
    normalization is applied on-the-fly when building the response.
    """

    enabled: bool = Field(
        default=False,
        description=(
            "Master toggle. A non-empty preset also enables normalisation for that request."
        ),
    )
    preset: Literal["light", "content", "aggressive"] | None = Field(
        default=None,
        description=(
            "Optional preset. ``light`` removes comments/noscript and compacts "
            "whitespace; ``content`` also removes scripts, styles, meta, hidden "
            "nodes and data attributes; ``aggressive`` also removes media."
        ),
    )
    absolute_urls: bool = Field(
        default=False,
        description="Convert relative ``href``, ``src``, ``action``, ``poster`` "
        "and ``srcset`` values to absolute URLs.",
    )
    remove_scripts: bool = Field(
        default=False,
        description="Remove all ``<script>`` elements.",
    )
    remove_styles: bool = Field(
        default=False,
        description="Remove ``<style>`` elements and inline ``style`` attributes.",
    )
    remove_comments: bool = Field(
        default=False,
        description="Remove HTML comments.",
    )
    remove_meta: bool = Field(
        default=False,
        description="Remove all ``<meta>`` elements.",
    )
    remove_noscript: bool = Field(
        default=False,
        description="Remove all ``<noscript>`` elements.",
    )
    remove_data_attrs: bool = Field(
        default=False,
        description="Remove all ``data-*`` attributes.",
    )
    remove_hidden: bool = Field(
        default=False,
        description=(
            "Remove explicitly hidden nodes, including ``hidden``, "
            '``aria-hidden="true"``, hidden inline styles, ``<template>`` and '
            "hidden inputs."
        ),
    )
    remove_media: bool = Field(
        default=False,
        description=(
            "Remove media and embedded-content tags such as ``img``, ``picture``, "
            "``svg``, ``iframe``, ``video`` and ``audio``."
        ),
    )
    collapse_whitespace: bool = Field(
        default=False,
        description="Reduce runs of whitespace to single spaces in text nodes.",
    )
    minify: bool = Field(
        default=False,
        description="Compact HTML output without breaking semantics.",
    )


# ====================================================================== Proxy
class ProxyConfig(BaseModel):
    """Optional proxy configuration for a scrape request.

    When left at defaults, the global proxy settings from the config file
    are used.  Using a per-request proxy ``url`` requires the admin to have
    set ``proxy.allow_request_override: true`` in the server configuration.
    """

    enabled: bool = Field(
        default=False,
        description="Master toggle for this proxy configuration.",
    )
    url: str | None = Field(
        default=None,
        description=(
            "Proxy URL, e.g. http://user:pass@proxy.example:8080. "
            "Accepted schemes: http, https, socks5."
        ),
    )
    country: str | None = Field(
        default=None,
        description="Optional country hint for the proxy provider (e.g. ``ES``).",
    )


# ================================================================== Cookies
class CookieConfig(BaseModel):
    """Optional cookies to send only for the current scrape request.

    ``header`` accepts a standard Cookie header value such as ``a=1; b=2``.
    ``netscape`` accepts the full contents of a Netscape ``cookies.txt`` file.
    """

    enabled: bool = Field(
        default=False,
        description="Master toggle for this cookie configuration.",
    )
    header: str | None = Field(
        default=None,
        max_length=20000,
        description="Raw Cookie header value, e.g. ``session=abc; theme=dark``.",
    )
    netscape: str | None = Field(
        default=None,
        max_length=200000,
        description="Full Netscape cookies.txt content.",
    )

    @model_validator(mode="after")
    def _check_cookie_source(self) -> "CookieConfig":
        if not self.enabled:
            return self
        if bool(self.header) == bool(self.netscape):
            raise ValueError("Enable cookies with exactly one of: header or netscape")
        return self


# ================================================================== Headers
class HeaderConfig(BaseModel):
    """Optional custom HTTP headers sent only for the current scrape request.

    Only an allowlisted set of standard headers plus any ``X-``-prefixed
    custom header may be set — this prevents the service from being used to
    smuggle or forge headers (``Host``, ``Content-Length``, ``Cookie``, etc.)
    against the target site.
    """

    enabled: bool = Field(
        default=False,
        description="Master toggle for this header configuration.",
    )
    values: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Header name/value pairs. Allowed names: authorization, referer, "
            "accept-language, origin, or any name prefixed with 'X-'."
        ),
    )

    @model_validator(mode="after")
    def _check_headers(self) -> "HeaderConfig":
        if not self.enabled:
            return self
        if not self.values:
            raise ValueError("Enable headers with at least one entry in 'values'")
        if len(self.values) > MAX_HEADERS:
            raise ValueError(f"At most {MAX_HEADERS} custom headers are allowed")
        for name, value in self.values.items():
            error = validate_header_name(name) or validate_header_value(name, value)
            if error:
                raise ValueError(error)
        return self


# =================================================================== Scroll
class BlockConfig(BaseModel):
    """Browser hardening options for a scrape (ticket #183).

    Blocking applies to browser-mode fetches only (HTTP mode fetches the
    document itself and cannot block subresources).  Backends that cannot
    honour an option report it in the response ``warnings`` instead of
    failing.
    """

    block_ads: bool = Field(
        default=False,
        description=(
            "Block the bundled ad/tracker domain list (updatable via "
            "SCRAPER_BROWSER_AD_BLOCKLIST_PATH)."
        ),
    )
    block_domains: list[str] = Field(
        default_factory=list,
        max_length=100,
        description=("Extra domains to block, subdomains included (e.g. 'ads.example.com')."),
    )
    block_resources: list[str] = Field(
        default_factory=list,
        description=(
            "Resource types to block: image, media, font, stylesheet. "
            "Backend support varies; unsupported types are reported in "
            "``warnings``."
        ),
    )

    @field_validator("block_resources")
    @classmethod
    def _check_resources(cls, value: list[str]) -> list[str]:
        allowed = {"image", "media", "font", "stylesheet"}
        for item in value:
            if item not in allowed:
                raise ValueError(f"Unsupported block_resources entry: {item!r}")
        return value


class CaptureConfig(BaseModel):
    """Background network capture options for a scrape (ticket #183).

    Captures XHR/fetch calls the page makes (the API data behind it) and
    returns them as a bounded list.  Request headers are never included;
    only text bodies (up to ``max_body_bytes``) are kept.
    """

    capture_requests: bool = Field(
        default=False,
        description="Capture background XHR/fetch requests made while loading the page.",
    )
    url_contains: list[str] = Field(
        default_factory=list,
        max_length=20,
        description="Keep only captured URLs containing all of these substrings.",
    )
    resource_types: list[str] = Field(
        default_factory=lambda: ["xhr", "fetch"],
        description="Captured resource types (default: xhr and fetch).",
    )
    max_entries: int = Field(
        default=50,
        ge=1,
        le=200,
        description="Maximum number of captured entries returned.",
    )
    max_body_bytes: int = Field(
        default=65536,
        ge=0,
        le=262144,
        description="Maximum captured body size per entry (bytes; text bodies only).",
    )

    @field_validator("resource_types")
    @classmethod
    def _check_resource_types(cls, value: list[str]) -> list[str]:
        allowed = {"xhr", "fetch"}
        for item in value:
            if item not in allowed:
                raise ValueError(f"Unsupported capture resource_types entry: {item!r}")
        return value


class CapturedNetworkRequest(BaseModel):
    """One captured background request/response (ticket #183)."""

    url: str
    method: str
    status: int | None = None
    content_type: str = ""
    resource_type: str = "xhr"
    body: str | None = Field(
        default=None,
        description="Text body when textual and within the size cap, else ``None``.",
    )
    body_truncated: bool = False


class ScrollConfig(BaseModel):
    """Scrolling behaviour for JavaScript-rendered pages."""

    enabled: bool = False
    max_scrolls: int = Field(default=5, ge=1, le=100)
    delay_ms: int = Field(default=1000, ge=100, le=30000)
    stop_when_no_growth: bool = True


# =================================================================== Debug
class DebugConfig(BaseModel):
    """Debug output controls."""

    screenshot: bool = False
    html_dump: bool = False


# ============================================================= ScrapeRequest
class ScrapeRequest(BaseModel):
    """Request body for the ``/v1/scrape`` endpoint."""

    url: str = Field(..., min_length=1, max_length=8192, description="Target URL to scrape")

    mode: str = Field(
        default="auto",
        pattern=r"^(http|browser|auto)$",
        description="Scraping mode: http, browser, or auto",
    )

    cache_ttl_seconds: int | None = Field(
        default=None,
        ge=60,
        le=2592000,
        description="Per-request cache TTL (60 s – 30 d). Overrides domain and global defaults.",
    )

    force_refresh: bool = Field(
        default=False,
        description="If true, bypass cache and fetch fresh content.",
    )

    wait_until: str = Field(
        default="networkidle",
        pattern=r"^(load|domcontentloaded|networkidle|networkidle0)$",
        description="Browser wait strategy (only relevant in browser mode).",
    )

    wait_selector: str | None = Field(
        default=None,
        max_length=500,
        description="CSS selector to wait for before returning (browser mode only).",
    )

    timeout_seconds: int = Field(
        default=90,
        ge=5,
        le=180,
        description="Maximum time to wait for the page to load. Heavy pages may need 120–180 s.",
    )

    proxy: ProxyConfig = Field(
        default_factory=ProxyConfig,
        description="Optional proxy configuration for this request.",
    )

    cookies: CookieConfig = Field(
        default_factory=CookieConfig,
        description=(
            "Optional cookies sent only for this request. The cache key is scoped to the "
            "cookies used, so different credentials never share a cached response."
        ),
    )

    headers: HeaderConfig = Field(
        default_factory=HeaderConfig,
        description=(
            "Optional custom headers sent only for this request. Allowlisted names only "
            "(authorization, referer, accept-language, origin, or any X- prefixed header). "
            "The cache key is scoped to the headers used, so different credentials never "
            "share a cached response."
        ),
    )

    impersonate: str | None = Field(
        default=None,
        max_length=64,
        description=(
            "Impersonation profile for HTTP mode fetches (e.g. 'chrome', 'firefox', 'safari'). "
            "When unset, plain httpx is used. If curl_cffi is unavailable, the fetch falls back "
            "to plain httpx regardless of this setting."
        ),
    )

    browser_backend: str | None = Field(
        default=None,
        pattern=r"^(botasaurus|camofox|scrapling)$",
        description=(
            "Explicit browser backend for browser-mode fetches (ticket #184). "
            "When unset, the configured primary/fallback chain is used. "
            "Requests naming a backend that is not configured on this server fail "
            "with a validation error. Folded into the cache key."
        ),
    )

    scroll: ScrollConfig = Field(default_factory=ScrollConfig)

    block: BlockConfig = Field(
        default_factory=BlockConfig,
        description=(
            "Ad/domain/resource blocking for browser-mode fetches (ticket #183). "
            "Unsupported options are reported in the response ``warnings``."
        ),
    )

    capture: CaptureConfig = Field(
        default_factory=CaptureConfig,
        description=(
            "Background XHR/fetch capture for browser-mode fetches (ticket #183). "
            "Captured requests are returned in the response ``network_requests``."
        ),
    )

    debug: DebugConfig = Field(default_factory=DebugConfig)

    normalize: NormalizeConfig = Field(
        default_factory=NormalizeConfig,
        description="Optional HTML normalisation applied at response time.",
    )

    extract: ExtractConfig = Field(
        default_factory=ExtractConfig,
        description="Optional structured extraction using CSS selectors.",
    )

    output_format: Literal["html", "markdown", "text"] = Field(
        default="html",
        description="Output format for the scrape result.",
    )

    @model_validator(mode="after")
    def _check_timeout_vs_mode(self) -> "ScrapeRequest":
        if self.timeout_seconds > 60 and self.mode == "browser":
            raise ValueError(
                "Timeout > 60 s is not recommended for browser mode — risk of resource exhaustion"
            )
        return self


# ========================================================= BatchScrapeRequest
class BatchItem(BaseModel):
    """One item inside a batch scrape request."""

    url: str = Field(..., min_length=1, max_length=8192)
    mode: str = Field(default="auto", pattern=r"^(http|browser|auto)$")
    cache_ttl_seconds: int | None = Field(default=None, ge=60, le=2592000)
    force_refresh: bool = False
    wait_until: str = Field(
        default="networkidle",
        pattern=r"^(load|domcontentloaded|networkidle|networkidle0)$",
    )
    wait_selector: str | None = Field(default=None, max_length=500)
    timeout_seconds: int = Field(default=90, ge=5, le=180)
    proxy: ProxyConfig = Field(default_factory=ProxyConfig)
    cookies: CookieConfig = Field(default_factory=CookieConfig)
    headers: HeaderConfig = Field(default_factory=HeaderConfig)
    impersonate: str | None = Field(
        default=None,
        max_length=64,
        description=(
            "Impersonation profile for HTTP mode fetches (e.g. 'chrome', 'firefox', 'safari'). "
            "When unset, plain httpx is used. If curl_cffi is unavailable, the fetch falls back "
            "to plain httpx regardless of this setting."
        ),
    )
    browser_backend: str | None = Field(
        default=None,
        pattern=r"^(botasaurus|camofox|scrapling)$",
        description="Explicit browser backend for browser-mode fetches (ticket #184).",
    )
    scroll: ScrollConfig = Field(default_factory=ScrollConfig)
    debug: DebugConfig = Field(default_factory=DebugConfig)
    normalize: NormalizeConfig = Field(default_factory=NormalizeConfig)
    extract: ExtractConfig = Field(default_factory=ExtractConfig)
    output_format: Literal["html", "markdown", "text"] = Field(
        default="html",
        description="Output format for the scrape result.",
    )


class BatchScrapeRequest(BaseModel):
    """Request body for the ``/v1/scrape/batch`` endpoint."""

    items: list[BatchItem] = Field(..., min_length=1, max_length=50)
    max_concurrency: int = Field(default=3, ge=1, le=10)


# ============================================================ ScrapeResponse
class Metadata(BaseModel):
    """Metadata attached to every scrape response."""

    mode: str
    elapsed_ms: int
    content_length: int
    cache_key: str
    normalized: bool = Field(
        default=False,
        description="True when HTML normalisation was applied to this response.",
    )
    normalization: dict[str, bool] | None = Field(
        default=None,
        description="Which normalisation features were applied, e.g. "
        '``{"remove_scripts": true, "absolute_urls": true}``.',
    )
    output_format: Literal["html", "markdown", "text"] | None = Field(
        default=None,
        description="Output format applied to the result.",
    )
    title: str | None = Field(
        default=None,
        description="Page title (from <title> or <h1>) when markdown format is used.",
    )
    word_count: int | None = Field(
        default=None,
        description="Word count of the markdown content.",
    )


class ScrapeResponse(BaseModel):
    """Successful scrape response."""

    url: str
    final_url: str
    status_code: int
    from_cache: bool = False
    stale: bool = False
    fetched_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    expires_at: str | None = None
    html: str
    markdown: str | None = Field(
        default=None,
        description="Markdown version of the content when output_format is markdown.",
    )
    title: str | None = Field(
        default=None,
        description="Page title (from <title> or <h1>) when markdown format is used.",
    )
    word_count: int | None = Field(
        default=None,
        description="Word count of the markdown content.",
    )
    metadata: Metadata
    extracted: dict[str, Any] | None = Field(
        default=None,
        description="Structured data extracted via CSS selectors. "
        "``None`` when extraction is disabled or when a required field fails.",
    )
    extraction_error: dict[str, Any] | None = Field(
        default=None,
        description="Structured error when a required extraction field cannot be resolved. "
        "``None`` when extraction succeeds or is disabled.",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description=(
            "Capability warnings — browser options the backend could not honour "
            "(e.g. unsupported block_resources entries or capture limitations)."
        ),
    )
    network_requests: list[CapturedNetworkRequest] | None = Field(
        default=None,
        description=(
            "Captured background XHR/fetch requests when ``capture.capture_requests`` "
            "was requested and a fresh fetch produced them; ``None`` otherwise."
        ),
    )


# ========================================================== V2 scrape schemas
class V2ScrapeRequest(ScrapeRequest):
    """Request body for the ``/v2/scrape`` endpoint."""

    response_format: Literal["html", "markdown", "text"] = Field(
        default="html",
        description="Format returned in the ``content`` field.",
    )


class V2Metadata(Metadata):
    """Metadata attached to v2 scrape responses."""

    response_format: Literal["html", "markdown", "text"] = Field(
        default="html",
        description="Format of the returned ``content`` field.",
    )


class V2ScrapeResponse(BaseModel):
    """Successful v2 scrape response."""

    url: str
    final_url: str
    status_code: int
    from_cache: bool = False
    stale: bool = False
    fetched_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    expires_at: str | None = None
    content: str
    title: str | None = Field(
        default=None,
        description="Page title (from <title> or <h1>) when markdown format is used.",
    )
    word_count: int | None = Field(
        default=None,
        description="Word count of the markdown content.",
    )
    metadata: V2Metadata
    extracted: dict[str, Any] | None = Field(
        default=None,
        description="Structured data extracted via CSS selectors. "
        "``None`` when extraction is disabled or when a required field fails.",
    )
    extraction_error: dict[str, Any] | None = Field(
        default=None,
        description="Structured error when a required extraction field cannot be resolved. "
        "``None`` when extraction succeeds or is disabled.",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description=(
            "Capability warnings — browser options the backend could not honour "
            "(e.g. unsupported block_resources entries or capture limitations)."
        ),
    )
    network_requests: list[CapturedNetworkRequest] | None = Field(
        default=None,
        description=(
            "Captured background XHR/fetch requests when ``capture.capture_requests`` "
            "was requested and a fresh fetch produced them; ``None`` otherwise."
        ),
    )


# ========================================================== CacheStats
class CacheStats(BaseModel):
    """Cache statistics.

    The base fields describe the scrape entry table (``cache``); the
    ``search_*`` fields (additive) describe the search result table
    (``search_cache``) in the same database.
    """

    total_entries: int
    total_size_bytes: int
    expired_entries: int
    cache_path: str
    search_total_entries: int = 0
    search_total_size_bytes: int = 0
    search_expired_entries: int = 0


# ============================================================ BatchResponse
class BatchResult(BaseModel):
    """One result within a batch scrape response."""

    url: str
    success: bool
    result: ScrapeResponse | None = None
    error: dict[str, Any] | None = None


class BatchScrapeResponse(BaseModel):
    """Response for ``/v1/scrape/batch``."""

    results: list[BatchResult]
    total: int
    succeeded: int
    failed: int
    elapsed_ms: int


# ==================================================== CacheCleanupRequest
class CacheCleanupRequest(BaseModel):
    """Optional overrides for a manual cleanup request.

    Each field falls back to the global config default when ``None``.
    """

    delete_expired_after_seconds: int | None = None
    max_entries: int | None = None
    max_size_mb: int | None = None
    vacuum: bool | None = None


# ============================================================ PurgeResponse
class PurgeResponse(BaseModel):
    """Response after cache purge."""

    purged_entries: int
    message: str


# ================================================================== Health
class HealthResponse(BaseModel):
    """Liveness check response."""

    status: str = "ok"
    version: str = "1.0.0"
    service: str = "scraper-api"


class ReadinessResponse(BaseModel):
    """Readiness check response."""

    status: str = "ok"
    checks: dict[str, Any] = Field(default_factory=dict)
