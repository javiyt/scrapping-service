# Browser Blocking & Network Capture

Browser-mode fetches can **block ad/tracker domains and heavy resources** and
**capture the background API calls** (XHR/fetch) a page makes while loading.
Both features are opt-in per request and degrade gracefully: a backend that
cannot honour an option reports it in the response `warnings` instead of
failing.

## Ad / domain / resource blocking

```json
{
  "url": "https://example.com",
  "mode": "browser",
  "block": {
    "block_ads": true,
    "block_domains": ["trackers.example.org"],
    "block_resources": ["image", "media"]
  }
}
```

| Option | Effect |
| --- | --- |
| `block_ads` | Blocks the bundled ad/tracker domain list (see below). |
| `block_domains` | Extra domains to block — **subdomains are included** (`example.org` also blocks `cdn.ads.example.org`, but never look-alikes like `example.org.evil.com`). |
| `block_resources` | Resource types to block: `image`, `media`, `font`, `stylesheet`. Backend support varies; unsupported types appear in `warnings`. |

### The bundled blocklist

`app/scraper/data/ad_blocklist.txt` is a curated list of ~100 ad/tracker
domains derived from the [StevenBlack hosts](https://github.com/StevenBlack/hosts)
project (public domain / MIT-licensed aggregations). It is intentionally small
— this service blocks ads to make scraping faster and more reliable, not to
be an ad blocker.

To keep the list up to date without a release, point the blocklist at a file
you control:

```bash
SCRAPER_BROWSER_AD_BLOCKLIST_PATH=/etc/scraper/ad_blocklist.txt
```

One domain per line; `#` comments and blank lines are ignored. Subdomain
matching is applied automatically.

### Backend support

| Backend | Domain blocking | Resource blocking |
| --- | --- | --- |
| Botasaurus (CDP) | `Network.setBlockedURLs` | `image` only; `media`/`font`/`stylesheet` → `warnings` |
| Camofox | not supported → `warnings` | not supported → `warnings` |

## Background network capture

```json
{
  "url": "https://example.com",
  "mode": "browser",
  "capture": {
    "capture_requests": true,
    "url_contains": ["api"],
    "resource_types": ["xhr", "fetch"],
    "max_entries": 50,
    "max_body_bytes": 65536
  }
}
```

When enabled, the response carries a bounded `network_requests` list:

```json
{
  "network_requests": [
    {
      "url": "https://example.com/api/items?page=1",
      "method": "GET",
      "status": 200,
      "content_type": "application/json",
      "resource_type": "xhr",
      "body": "{\"items\": []}",
      "body_truncated": false
    }
  ]
}
```

Privacy and resource guarantees:

- **Request headers are never captured** — no credentials, cookies or tokens
  ever leave the browser in capture data.
- Only **textual** bodies (`application/*`, `text/*`, JSON, …) are kept;
  binary responses record the call without a body.
- Bodies are truncated at `max_body_bytes` (`body_truncated: true`).
- At most `max_entries` entries are returned (oldest dropped, `truncated` on
  the collector); the scrape endpoint caps `max_entries` at 200.
- Captured URLs are passed through the **SSRF policy** — private/localhost
  URLs never appear in the capture.

Cache note: capture is a per-fetch observation. Blocking/capture options are
folded into the cache key, and a capture request served from cache returns a
warning (cached entries carry no capture data). Use `force_refresh` to
re-capture.

## Interactive browser API

The interactive browser API (`/v1/browser/...`) records background requests
on every tab (spy installed on navigation/tab creation, when the profile
allows JavaScript evaluation) and exposes them at:

```
GET /v1/browser/sessions/{session_id}/tabs/{tab_id}/network-requests
      ?url_contains=api&max_entries=50&max_body_bytes=65536
```

The endpoint requires the profile's `agent_browser_allow_evaluate` capability
(403 otherwise) — the spy is read through the same channel. Same privacy
guarantees as scrape capture apply.