# Deployment

## Cutting a Release

Releases are fully automated by the **Release** workflow (`.github/workflows/release.yml`):

1. Open **Actions → Release → Run workflow** and enter the version (e.g.
   `3.2.0`, no `v` prefix).
2. The workflow bumps every version-bearing file on `main` (`pyproject.toml`,
   `openapi.yaml`, `app/version.py` fallback), commits the bump, creates and
   pushes the annotated `vX.Y.Z` tag, and publishes the GitHub release with
   generated notes.
3. The tag push triggers the Docker workflow, which builds and pushes the
   multi-arch image (`ghcr.io/javiyt/scrapping-service:X.Y.Z` and `:latest`).
4. Deploy the tag with `./scripts/deploy.sh <host> --tag vX.Y.Z`.

A guard test (`tests/test_version.py::test_fallback_version_matches_pyproject`)
fail if the version files ever drift apart.

## Docker Image

The Docker workflow publishes multi-architecture images to GitHub Container
Registry on pushes to `main`, version tags, and manual dispatches.

Published image:

```text
ghcr.io/javiyt/scrapping-service
```

For derived images, pin the base image tag (e.g., `:v3.0.0` or `@sha256:...`) to avoid unexpected updates, and use the `org.scrapping-service.plugin-api-version` label to verify compatibility.

## Plugin Support

The service supports automatic plugin installation at container start via
the `SCRAPER_PLUGINS` environment variable. See [Plugins](plugins.md) for
detailed documentation on:

- Supported environment variables (`SCRAPER_PLUGINS`, `SCRAPER_PLUGINS_INDEX_URL`, etc.)
- Offline wheelhouse installation
- Fail/warn error policies
- Docker run and docker-compose examples
- Network requirements and cold-start cost
- Security considerations

## Raspberry Pi Deploy

The deploy script can pull a pre-built image from GHCR and update the remote
Quadlet service.

```bash
./scripts/deploy.sh javiyt@raspberry5 --tag latest --with-env
```

For a release tag:

```bash
./scripts/deploy.sh javiyt@raspberry5 --tag v1.1.0 --with-env
```

## Redis/Valkey Cache Backend

Set `SCRAPER_CACHE_BACKEND=redis` to share one cache across replicas and keep
entries across container restarts without a local volume. The backend is
Redis-protocol compatible with **Valkey**; the service uses the redis-py
client for both.

Build the image with the client included:

```bash
podman build --build-arg INSTALL_REDIS=1 .
```

Server-side requirements and recommendations:

- **Eviction policy**: the app never trims by row/size caps in Redis —
  configure `maxmemory-policy allkeys-lru` (or `volatile-ttl`) on the server.
- **TTLs**: entries get a hard TTL of `cache_default_ttl` +
  `cache_delete_expired_after_seconds` (grace window), so stale-if-error keeps
  working while Redis itself reclaims memory.
- **Outages are best effort**: cache errors become misses (counted in
  `cache_backend_errors_total{backend="redis"}`); a circuit breaker skips a
  dead server for 15 s. The service stays ready; no scrape/search request
  fails because of the cache.
- `purge(domain)` uses per-domain index sets — no blocking `KEYS` scans.

Credentials: put the password in the URL (`redis://:secret@host:6379/0`) and
source it from the environment (`SCRAPER_CACHE_REDIS_URL=${...}`); the URL is
masked (credentials redacted) in logs and `health()` output.

A ready-to-run compose example (service + Valkey/Redis with the recommended
`maxmemory` + `allkeys-lru` settings, health checks, no persistence) lives in
[`docs/examples/redis-cache/docker-compose.yml`](https://github.com/javiyt/scrapping-service/blob/main/docs/examples/redis-cache/docker-compose.yml):

```bash
cd docs/examples/redis-cache
echo "SCRAPER_API_KEY=***" > .env   # or source your secret manager
docker compose up -d
curl -s localhost:8000/health          # {"status":"ok",...,"cache_backend":"redis"}
```

The full backend guide — configuration reference, failure semantics,
observability and admin-endpoint differences — is in
[Cache Backends](cache.md).

## MCP Adapter Image

The Dockerfile has a companion `mcp` target that runs **only** the MCP
adapter — no browser, no other runtime dependency. It proxies to a
separately-running service.

```bash
docker build --target mcp -t scrapping-service-mcp .

# stdio (local MCP clients)
docker run -i --rm \
    -e MCP_SCRAPPER_BASE_URL=https://scraper.example.com \
    -e MCP_SCRAPPER_API_KEY=*** \
    scrapping-service-mcp

# streamable HTTP on 8090 (remote clients)
docker run -d -p 8090:8090 \
    -e MCP_SCRAPPER_BASE_URL=https://scraper.example.com \
    -e MCP_SCRAPPER_API_KEY=*** \
    -e MCP_AUTH_TOKEN=*** \
    scrapping-service-mcp scrapping-service-mcp-http
```

Operational notes: keep the adapter next to the MCP hosts (it adds one hop
of latency per tool call); set `MCP_AUTH_TOKEN` whenever port 8090 is
reachable beyond your machine; the adapter exposes its own `/health` and
`/metrics` on the HTTP port for ops. Full reference in [MCP Adapter](mcp.md).

## GitHub Pages

Documentation is deployed by `.github/workflows/pages.yml` after a successful
build from the `main` branch.

The published site is:

```text
https://javiyt.github.io/scrapping-service/
```

## Health & Observability

| Endpoint | Auth | Purpose |
| --- | --- | --- |
| `GET /health` | none | Liveness — always `200` while the process runs. Deliberately I/O-free. |
| `GET /health/deep` | none | Container probe — cache + scrape-error trend, and the search subsystem (providers, availability, SearXNG discovery state). `503` on local problems or the error threshold. |
| `GET /ready` | API key | Readiness for load balancers. |
| `GET /metrics` | none | Prometheus text metrics. |

The Quadlet unit's `HealthCmd` targets `/health/deep`; the deep check
**never fails because an external search backend is down** — that state is
reported under `checks.search` so you can alert on it without coupling
restarts to search availability.

A Prometheus scrape config for the container:

```yaml
scrape_configs:
  - job_name: scraper-api
    static_configs:
      - targets: ["scraper:8080"]
    metrics_path: /metrics
```

Useful search metrics: `search_requests_total`, `search_error_total`,
`search_fallbacks_total`, `search_cache_hits_total` / `search_cache_misses_total`,
`search_duration_ms_sum`, and the per-provider `search_provider_attempts_total` /
`search_provider_success_total` / `search_provider_error_total` (labelled only
by the bounded, configured `provider` name).

Useful transcript metrics (same shape): `transcript_requests_total`,
`transcript_error_total`, `transcript_fallbacks_total`,
`transcript_cache_hits_total` / `transcript_cache_misses_total` /
`transcript_cache_stale_hits_total`, `transcript_duration_ms_sum`, and the
per-provider `transcript_provider_attempts_total` /
`transcript_provider_success_total` / `transcript_provider_error_total`.

## External Search Backends: SearXNG, Camofox, 4get and DDGS

Search and browser automation are backed by **external** services that are
deployed independently, plus one optional in-process provider.  Neither
external service is ever embedded in the scraper image:

```text
             scraper-api
             /    |    \
            /     |     \
       SearXNG    4get   Camofox
         :8080    :80    :9377

DDGS runs in-process (optional extra, no service)
```

- **SearXNG** — metasearch instance for the provider-agnostic search API
  ([`search.providers.searxng`](https://github.com/javiyt/scrapping-service/blob/main/configs/config.example.yaml)).
- **4get** — optional privacy-oriented metasearch provider
  ([`search.providers."4get"`](https://github.com/javiyt/scrapping-service/blob/main/configs/config.example.yaml));
  deploy a **self-hosted** instance as a separate container and never point
  production traffic at 4get.ca (its API terms forbid intensive automated
  use — see [Search Providers](search-providers.md)).
- **Camofox** — browser REST service powering the Camofox search provider,
  the optional browser fallback (`browser.fallback_backends`), and the
  interactive `/v1/browser` API.
- **DDGS** — optional in-process provider (no service to deploy): install
  the `search-ddgs` extra (see "Building the image" below).  Rate-limit
  prone; use it with the result cache and router fallback enabled.
- **Botasaurus** remains inside the scraper runtime as the primary browser
  engine; nothing here changes that.

All of these backends are optional: with `enabled: false` for each (and the
DDGS extra not installed), the service runs exactly as the standalone
deployment above (plain HTTP + Botasaurus, no search).

### Container networking

Deploy the three containers on a **private bridge network**
(`scraper-network`).  The scraper resolves the backends by container name
(`http://searxng:8080`, `http://camofox:9377`).  Only the scraper API port
is published on the host; SearXNG and Camofox publish **no** host ports —
the scraper API is the externally consumed facade.

Copy-ready Quadlet units for the production components (plus the shared
network, the SearXNG `settings.yml` and a self-hosted 4get instance) live in
[`remote/`](https://github.com/javiyt/scrapping-service/tree/main/remote);
see [`remote/README.md`](https://github.com/javiyt/scrapping-service/blob/main/remote/README.md)
for the step-by-step host setup.

### Building the image

The production image is built from `requirements.txt` only.  The optional
DDGS provider library is installed with a build arg:

```bash
# base image (no DDGS provider)
podman build -t localhost/scraper-api:latest .

# image with the optional DDGS search provider (pip extra `search-ddgs`)
podman build --build-arg INSTALL_DDGS=1 -t localhost/scraper-api:latest .
```

```bash
# host: install units + files (see remote/README.md for the full list)
podman build -t localhost/scraper-api:latest .
systemctl --user daemon-reload
systemctl --user start scraper-api-network searxng camofox scraper-api
```

### Configuration reference

The complete required settings with environment-variable overrides:

**SearXNG** — `search.providers.searxng` in the config file, or
`SCRAPER_SEARCH_SEARXNG_*` environment variables:

| Setting | Env var | Purpose |
| --- | --- | --- |
| `enabled` | `SCRAPER_SEARCH_SEARXNG_ENABLED` | Master switch (default `false`) |
| `base_url` | `SCRAPER_SEARCH_SEARXNG_BASE_URL` | e.g. `http://searxng:8080` |
| `timeout_seconds` | `SCRAPER_SEARCH_SEARXNG_TIMEOUT_SECONDS` | HTTP timeout (1-300 s) |
| `default_language` | `SCRAPER_SEARCH_SEARXNG_DEFAULT_LANGUAGE` | BCP-47 tag used when a request has none |
| `config_cache_ttl_seconds` | `SCRAPER_SEARCH_SEARXNG_CONFIG_CACHE_TTL_SECONDS` | `/config` discovery cache TTL |

**4get** — `search.providers."4get"` in the config file, or
`SCRAPER_SEARCH_4GET_*` environment variables:

| Setting | Env var | Purpose |
| --- | --- | --- |
| `enabled` | `SCRAPER_SEARCH_4GET_ENABLED` | Master switch (default `false`) |
| `base_url` | `SCRAPER_SEARCH_4GET_BASE_URL` | e.g. `http://fourget` (self-hosted instance) |
| `timeout_seconds` | `SCRAPER_SEARCH_4GET_TIMEOUT_SECONDS` | HTTP timeout |
| `pass_token` | `SCRAPER_SEARCH_4GET_PASS_TOKEN` | Pass cookie (**secret — env only**) |
| `scraper` | `SCRAPER_SEARCH_4GET_SCRAPER` | Default engine (instance-defined) |
| `default_language` | `SCRAPER_SEARCH_4GET_DEFAULT_LANGUAGE` | Sent as `lang` when a request has none |
| `default_region` | `SCRAPER_SEARCH_4GET_DEFAULT_REGION` | Sent as `country` |
| `default_nsfw` | `SCRAPER_SEARCH_4GET_DEFAULT_NSFW` | Safe-search default |
| `health_cache_ttl_seconds` | `SCRAPER_SEARCH_4GET_HEALTH_CACHE_TTL_SECONDS` | `/ami4get` probe cache TTL |

**DDGS** — `search.providers.ddgs` in the config file, or
`SCRAPER_SEARCH_DDGS_*` environment variables.  No service to deploy, but
the provider needs the optional library (`INSTALL_DDGS=1` build arg, or
`pip install '.[search-ddgs]'`); without it the provider registers as
unavailable.  Key settings: `timeout_seconds`, `proxy` (**secret — env
only**, may embed credentials), `default_region`, `default_backend`,
`max_results`, `max_concurrent_searches`.

**Camofox** — top-level `camofox` section (shared by the search provider,
the browser fallback, and the interactive API), or
`SCRAPER_CAMOFOX_*` environment variables:

| Setting | Env var | Purpose |
| --- | --- | --- |
| `enabled` | `SCRAPER_CAMOFOX_ENABLED` | Master switch (default `false`) |
| `base_url` | `SCRAPER_CAMOFOX_BASE_URL` | e.g. `http://camofox:9377` |
| `timeout_seconds` | `SCRAPER_CAMOFOX_TIMEOUT_SECONDS` | Per-request timeout |
| `access_key` | `CAMOFOX_ACCESS_KEY` | General-purpose key (**secret — env only**) |
| `api_key` | `CAMOFOX_API_KEY` | Elevated key for sensitive routes (**secret — env only**) |

Session/tabs limits are configured by the consumers, not the client:
`SCRAPER_AGENT_BROWSER_MAX_SESSIONS` / `MAX_TABS_PER_SESSION` bound the
interactive API, and the scraper's own concurrency settings
(`SCRAPER_SCRAPER_MAX_CONCURRENCY`, `SCRAPER_BROWSER_MAX_POOL_SIZE`) bound
fallback usage.

The SearXNG instance itself must allow JSON output (`search.formats:
[html, json]` in its `settings.yml` — a ready template ships in
[`remote/config/`](https://github.com/javiyt/scrapping-service/tree/main/remote/config)).

**Scrapling** — optional Cloudflare-capable browser fallback
(`SCRAPER_SCRAPLING_*` environment variables; no YAML section).  Run the
official MCP server as a sibling container on the private bridge network
(`http://scrapling:8000`, no host port):

```yaml
services:
  scrapling:
    image: ghcr.io/d4vinci/scrapling:latest
    command: ["mcp", "--http", "--host", "0.0.0.0", "--port", "8000"]
    environment:
      # Server-side auth token for the MCP HTTP transport (the server
      # refuses to serve HTTP without it) — same value as the client side.
      SCRAPLING_MCP_AUTH_TOKEN: ${SCRAPLING_MCP_AUTH_TOKEN}
    restart: unless-stopped
```

| Setting | Env var | Purpose |
| --- | --- | --- |
| `scrapling_enabled` | `SCRAPER_SCRAPLING_ENABLED` | Master switch (default `false`) |
| `scrapling_base_url` | `SCRAPER_SCRAPLING_BASE_URL` | e.g. `http://scrapling:8000` |
| `scrapling_auth_token` | `SCRAPER_SCRAPLING_AUTH_TOKEN` | Bearer token (**secret — env only**) |
| `scrapling_timeout_seconds` | `SCRAPER_SCRAPLING_TIMEOUT_SECONDS` | Client request timeout |
| `scrapling_page_timeout_ms` | `SCRAPER_SCRAPLING_PAGE_TIMEOUT_MS` | Default page timeout (ms) |
| `scrapling_solve_cloudflare` | `SCRAPER_SCRAPLING_SOLVE_CLOUDFLARE` | Cloudflare solving by default |
| `scrapling_max_concurrency` | `SCRAPER_SCRAPLING_MAX_CONCURRENCY` | Client connection pool size |

Enable it in the chain with
`SCRAPER_BROWSER_FALLBACK_BACKENDS='["camofox","scrapling"]'`.  Full
details: [Scrapling backend](scrapling.md).

### Health

`/health/deep` reports each external dependency **without failing the
check**:

- `checks.search` — search provider availability (SearXNG reachability and
  `/config` discovery state, 4get `/ami4get` probe, DDGS library-import
  check — none of which issue a real search, Camofox search provider probe).
- `checks.camofox` — the Camofox service's own health probe
  (reachability, pool size, browser connection state) when the `camofox`
  client is enabled; `disabled` otherwise.
- `checks.scrapling` — the Scrapling MCP service's reachability (a single
  MCP `initialize` handshake — no URL fetched) when the `scrapling`
  settings are enabled; `disabled` otherwise.  An outage is **degraded,
  not unready**: the restart policy never depends on it.
- Botasaurus runs in-process; browser problems surface through the
  scrape-error trend check instead of a dependency probe.

`/health` remains a cheap, I/O-free liveness check that never touches any
external service.

### Degraded behavior

External backends are **reported, not fatal**: the container restart policy
(`HealthOnFailure` on `/health/deep`) never depends on SearXNG or Camofox
availability.

**SearXNG unavailable**

- `provider: auto` search falls back to the next healthy provider —
  typically Camofox (the router probes capabilities before selecting).
- An explicit `provider: searxng` request fails clearly with
  `search_provider_unavailable` (503).
- If enabled, a stale (expired) search cache entry may be returned when the
  live search fails (`search.cache.stale_if_error` — on by default).
- Normal scraping is unaffected.

**Camofox unavailable**

- SearXNG searches continue (the router skips the down provider).
- HTTP scraping always continues; browser-mode scraping falls back from
  Botasaurus as usual — with Camofox down, `browser.fallback_backends:
  ["camofox"]` simply has no fallback and the primary Botasaurus result
  stands.
- Camofox-specific search verticals (Google / Reddit / YouTube via the
  search macros) become unavailable.
- Interactive `/v1/browser` operations return "provider unavailable"
  (503) with the failure reason — sessions close cleanly.
- The Camofox *search provider* is unaffected by the browser fallback
  configuration; both ride the same external service.

**Scrapling unavailable**

- HTTP scraping and every other backend are unaffected; the fallback chain
  simply has one less option (`browser.fallback_backends:
  ["camofox","scrapling"]` behaves like `["camofox"]`).
- A request explicitly naming `browser_backend: "scrapling"` fails with the
  mapped Scrapling error (503/504) — no silent downgrade.
- `/health/deep` reports `checks.scrapling: unreachable` and the overall
  status is `degraded`; `/ready` still passes.

**4get unavailable**

- `provider: auto` search skips the down instance (the router probes
  `/ami4get`, cached for `health_cache_ttl_seconds`).
- A 4get instance demanding a pass cookie (HTTP 429) fails **without
  fallback** with a clear `no_provider_available` error — fix
  `SCRAPER_SEARCH_4GET_PASS_TOKEN`; retrying or falling back cannot fix a
  missing pass.
- Normal scraping and other search providers are unaffected.

**DDGS blocked / not installed**

- Rate-limit blocks are transient: auto requests fall back to the next
  healthy provider; explicit `provider: ddgs` requests fail clearly with
  `search_provider_unavailable` (503).
- Without the optional library the provider reports `available: false`
  (`library_importable: false` in `/health/deep` plus the install hint);
  auto requests skip it without any error.

**Both unavailable**

The service operates as a standalone scraper: plain HTTP + Botasaurus
scraping works normally; every search request returns a clear
`no_provider_available` (503) error rather than hanging — unless a stale
result-cache entry can be served (`search.cache.stale_if_error`, on by
default, flagged via `metadata.stale`).

### Secrets

- **Camofox keys** — `CAMOFOX_ACCESS_KEY` / `CAMOFOX_API_KEY` in the host
  environment file (`~/scraper-api/.env`, mode `0600`); the config file
  references them as `${CAMOFOX_ACCESS_KEY}` and is unexpanded → treated
  as unset (with a startup warning) rather than sent on the wire.
- **Scraper API key** — `SCRAPER_API_KEY` in the same file, referenced via
  `${SCRAPER_API_KEY}` in the config.
- Never commit literal key values; the example files in the repository only
  contain `change-me` placeholders and `${...}` references.

### Standalone deployment (no external backends)

Unchanged: run `scraper-api.container` alone (host networking) with
`search.providers.*.enabled: false` and `camofox.enabled: false` in the
config.  Search and the interactive browser API are then simply not
registered; everything else behaves exactly as before.
