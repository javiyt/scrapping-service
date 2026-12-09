# Cache Backends

The service caches scrape, search and transcript results behind a
backend-agnostic contract (`app/cache/contract.py`). The active backend is
selected with `SCRAPER_CACHE_BACKEND` (or `cache.backend` in `config.yaml`)
and resolved by the factory (`app/cache/factory.py`). Everything above the
cache layer depends only on the contract, so switching backends is a config
change, not a code change. The design rationale lives in
[ADR 0002](adr/0002-cache-backends.md).

## Choosing a backend

| Backend | Shared across replicas | Survives restart | Dependencies | Best for |
|---------|------------------------|------------------|--------------|----------|
| `sqlite` (default) | No (single host) | Yes | None (stdlib) | Single-instance deployments; zero infrastructure |
| `memory` | No (per process) | No | None | Dev, tests, ephemeral/serverless deployments |
| `redis` / Valkey | Yes | Yes (with persistence off by default) | Redis server + `redis` extra | Multi-replica production; shared warm cache |
| `tiered` | Yes (via L2) | Yes (via L2) | Redis server + `redis` extra | Hot-key latency cut: in-process L1 in front of a shared Redis L2 |

PostgreSQL was evaluated and **deferred** (ADR 0002): it is only worth it
when a deployment already runs PostgreSQL, and it has no native TTL.
Memcached, disk-cache and object-storage backends were evaluated and
rejected.

## Tiered cache (memory L1 + shared L2)

`SCRAPER_CACHE_BACKEND=tiered` composes two backends behind the same
contract (`app/cache/tiered_cache.py`): a small in-process **L1**
(`cache_tiered_l1=memory`) and a shared **L2** (`cache_tiered_l2=redis`; `postgres`
is deferred — issue #166 — and fails fast at startup).

- **Read-through**: an L1 miss falls through to L2; an L2 hit populates L1
  with a retention deadline of `min(now + cache_l1_ttl_seconds, entry TTL)`
  — the short L1 window is capped by the entry's own expiry, so expired
  entries always revalidate against L2.
- **Write-through**: writes go to both layers; deletes and purges invalidate
  both.
- **Degradation**: any L2 error degrades the tier to L1-only (logged, never
  raised); `health()` then reports `degraded`.

### Consistency trade-off (staleness bound)

L1 is **per-replica** and is not invalidated across replicas. After a purge
(or delete) executed on one replica, the other replicas may keep serving the
stale entry from their L1 for **up to `cache_l1_ttl_seconds`** (default 30 s).
Treat `cache_l1_ttl_seconds` as a latency/consistency dial, not a TTL: raise
it to save L2 round trips, lower it to shrink the cross-replica staleness
window. Single-replica deployments see no staleness beyond this process's own
invalidations.

## Configuration reference

All variables are `SCRAPER_CACHE_*` environment overrides of the `cache:`
block in `config.yaml`.

| Setting | Env var | Default | Applies to | Notes |
|---------|---------|---------|------------|-------|
| `backend` | `SCRAPER_CACHE_BACKEND` | `sqlite` | all | `sqlite` \| `memory` \| `redis` \| `tiered`; unknown values fail fast at startup |
| `sqlite_path` | `SCRAPER_CACHE_SQLITE_PATH` | `data/scraper-cache.db` | sqlite | |
| `default_ttl_seconds` | `SCRAPER_CACHE_DEFAULT_TTL_SECONDS` | `21600` | all | Default entry TTL (6 h) |
| `max_html_size_mb` | `SCRAPER_CACHE_MAX_HTML_SIZE_MB` | `10` | all | Largest single HTML payload stored |
| `stale_if_error` | `SCRAPER_CACHE_STALE_IF_ERROR` | `true` | all | Serve expired entries when the live fetch fails |
| `redis_url` | `SCRAPER_CACHE_REDIS_URL` | `redis://localhost:6379/0` | redis | `redis://`, `rediss://` (TLS) or unix socket; password in URL, sourced from a secret |
| `redis_key_prefix` | `SCRAPER_CACHE_REDIS_KEY_PREFIX` | `scraper:` | redis | Namespace isolation between deployments sharing a server |
| `redis_socket_timeout_seconds` | `SCRAPER_CACHE_REDIS_SOCKET_TIMEOUT_SECONDS` | `5` | redis | Bounds the latency a dead server can add |
| `redis_max_connections` | `SCRAPER_CACHE_REDIS_MAX_CONNECTIONS` | `50` | redis | Client pool size |
| `redis_ssl_cert_reqs` | `SCRAPER_CACHE_REDIS_SSL_CERT_REQS` | `required` | redis | `none` only for self-hosted `rediss://` certs |
| `tiered_l1` | `SCRAPER_CACHE_TIERED_L1` | `memory` | tiered | L1 layer; only `memory` is implemented |
| `tiered_l2` | `SCRAPER_CACHE_TIERED_L2` | `redis` | tiered | L2 layer; `redis` (or Valkey); `postgres` is deferred (issue #166) and fails fast |
| `l1_ttl_seconds` | `SCRAPER_CACHE_L1_TTL_SECONDS` | `30` | tiered | L1 retention window; caps cross-replica staleness after a remote purge (capped by the entry TTL) |
| `cleanup_enabled` | `SCRAPER_CACHE_CLEANUP_ENABLED` | `true` | all | Background maintenance loop |
| `cleanup_interval_seconds` | `SCRAPER_CACHE_CLEANUP_INTERVAL_SECONDS` | `3600` | all | |
| `delete_expired_after_seconds` | `SCRAPER_CACHE_DELETE_EXPIRED_AFTER_SECONDS` | `86400` | all | Grace window: expired entries stay readable this long |
| `max_entries` | `SCRAPER_CACHE_MAX_ENTRIES` | `10000` | sqlite, memory | Redis delegates caps to `maxmemory-policy` |
| `max_size_mb` | `SCRAPER_CACHE_MAX_SIZE_MB` | `512` | sqlite, memory | Idem |
| `vacuum_after_cleanup` | `SCRAPER_CACHE_VACUUM_AFTER_CLEANUP` | `false` | sqlite | |

## Migrating from SQLite

The cache is disposable — nothing depends on its contents:

1. Set `SCRAPER_CACHE_BACKEND=redis` (and `SCRAPER_CACHE_REDIS_URL`), or
   `memory` for a zero-dependency restart (`tiered` keeps the same Redis L2
   and just adds the in-process L1).
2. Restart the service. The SQLite file is simply abandoned (delete
   `SCRAPER_CACHE_SQLITE_PATH` when convenient).
3. The new backend starts cold: the first requests are misses and warm the
   cache. If you want to avoid a cold-start wave, run the old instance in
   parallel briefly or accept the transient load — there is no migration
   step.

## Failure semantics

Cache failures never fail a request:

- **Reads** on a broken backend degrade to a miss (or to a stale entry when
  `stale_if_error` is on and the entry is within the grace window).
- **Writes** are best effort: a failed store is logged and counted, never
  raised to the client.
- **Redis outages** additionally trip a circuit breaker: after 5 consecutive
  failures Redis is skipped entirely for 15 s so a dead server adds no
  latency. The service stays ready; `/ready` reports `degraded` (not
  `unavailable`) while the cache is down.

## Observability

Cache metrics carry a `backend` label (the configured backend name — a
bounded, operator-controlled set):

- `cache_hits_total{backend=...}`, `cache_misses_total{backend=...}`,
  `cache_stale_hits_total{backend=...}` — request-level cache outcomes
  (scrape, search and transcript namespaces all label the same way).
- `cache_backend_errors_total{backend=...}` — backend operation errors
  (currently emitted by the Redis backend's failure guard).
- `cache_backend_duration_ms_sum{backend=...}` — cumulative backend
  operation time (divide by operations for an average).
- `cache_backend_up{backend=...}` — connection-state gauge, `1` up / `0`
  down (Redis backend; updated on operations and health probes).

Distinguish the two layers when alerting: namespace counters (`*_cache_*`)
track *cache policy outcomes*; `cache_backend_*` track *backend health*.

Health endpoints:

- `GET /health` — reports the configured backend **name** only
  (`cache_backend`); stays I/O-free.
- `GET /health/deep` and `GET /ready` — probe the backend via the
  contract's `health()` and report `checks.cache` / `checks.cache_backend`.
  A backend outage yields `status: degraded` — never a failed probe —
  because cache reads degrade to misses.

## Admin endpoint differences per backend

The admin endpoints (`/v1/cache/stats`, `/v1/cache`, `/v1/cache/purge`,
`/v1/cache/cleanup`, `/v1/cache/vacuum`) work with every backend, but not
every backend does every phase:

| Endpoint | sqlite | memory | redis | tiered |
|----------|--------|--------|-------|--------|
| stats | full | full | full | full (L2 stats; L1 fallback when L2 is down) |
| delete / purge / purge by domain | full | full | full (per-domain index sets; no `KEYS` scans) | full (invalidates L1 and L2) |
| cleanup (expired) | deletes rows | drops expired records | deletes soft-expired keys via the expiry index | both layers |
| cleanup (max entries / size) | enforced | enforced | **no-op** — Redis' own `maxmemory-policy` owns eviction (set `allkeys-lru`) | L1 enforced; L2 per redis |
| vacuum | reclaims file space | no-op | **no-op** (no equivalent; Redis reclaims on eviction) | per L2 |

`cache_path` in stats is the SQLite file path; other backends report a
descriptor instead (e.g. the Redis URL with credentials redacted).

## Deployment example

A ready-to-run docker-compose example (service + Redis with the recommended
eviction policy) lives in
[`docs/examples/redis-cache/docker-compose.yml`](https://github.com/javiyt/scrapping-service/blob/main/docs/examples/redis-cache/docker-compose.yml);
see the [deployment guide](deployment.md#redisvalkey-cache-backend) for
Quadlet and production notes.