# replaycrawl

Record Firecrawl API responses once, replay them in tests — no credits, no
network, no flaky pages.

[![tests](https://github.com/Trisert/replaycrawl/actions/workflows/ci.yml/badge.svg)](https://github.com/Trisert/replaycrawl/actions/workflows/ci.yml)

```
app / SDK ──▶ http://127.0.0.1:8787 ──record──▶ api.firecrawl.dev (or a local Firecrawl)
                    │
                    └─ cassettes/<key>.json ◀── replay (never touches the network)
```

## Why

On the cloud API a scrape or crawl page costs a credit and a search costs 2 per
10 results, so a test suite that calls Firecrawl pays on every run, needs a key
in CI, and breaks the day a page changes. The official SDKs take a base URL, so
the fix is a local proxy:

```python
from firecrawl import Firecrawl

client = Firecrawl(api_key="fc-test", api_url="http://127.0.0.1:8787")
doc = client.scrape("https://example.com", formats=["markdown"])
```

Record that call once; replay it any number of times offline. Only Python's
standard library is used — no dependencies, no build step.

## Quickstart

From a checkout (no install needed; `pip install -e .` adds the `replaycrawl`
command instead of `python -m replaycrawl`):

```bash
git clone https://github.com/Trisert/replaycrawl && cd replaycrawl

# 1. record: start the proxy against the API (cloud, or a local Firecrawl)
python -m replaycrawl record --cassette cassettes/demo

# 2. run your app / script / test pointed at the proxy (api_url above)
python my_app.py

# 3. later, with no network at all
python -m replaycrawl replay --cassette cassettes/demo
```

```console
$ python -m replaycrawl record --cassette cassettes/demo
[replaycrawl] listening on http://127.0.0.1:8787  mode=record  cassette=cassettes/demo  upstream=https://api.firecrawl.dev
[replaycrawl] POST /v2/scrape 200 recorded  key=219040dcfc42783b
[replaycrawl] POST /v2/search 200 recorded  key=cc0c584b593ca11c

$ python -m replaycrawl list --cassette cassettes/demo
219040dcfc42783b  POST /v2/scrape  1 exchange(s)  [200]
cc0c584b593ca11c  POST /v2/search  1 exchange(s)  [200]
2 cassette(s) in cassettes/demo
```

## Modes

| command | upstream called? | behaviour |
|---|---|---|
| `replaycrawl record` | every request | forward to `--upstream`, write the cassette; the first hit for a key starts that cassette over, so re-recording a session replaces it |
| `replaycrawl replay` | never | serve recorded exchanges only; an unrecorded request is an error |
| `replaycrawl passthrough` | cache misses only | replay keys that have a cassette; forward and record new keys, and keep forwarding them for the rest of the session so a crawl poll loop records its whole sequence |

`--upstream` defaults to `$FIRECRAWL_API_URL`, then `https://api.firecrawl.dev`.
Other flags: `--port` (default 8787, `0` picks a free port), `--host`,
`--ignore-field FIELD` (repeatable, added to the defaults), `--quiet`.

## How requests are matched

The cassette key is the first 16 hex chars of a SHA-256 over the request:
`METHOD path?query` plus the body canonicalised as JSON with sorted keys, so
key order and whitespace do not matter. Query parameters are sorted too.

- **Headers are not part of the key.** `Authorization` is forwarded upstream in
  record mode and is never written to the cassette. Request-body fields that
  can carry site credentials (`headers`, `webhook`) stay in the key but are
  written as `"[redacted by replaycrawl]"`.
- **`origin` is ignored by default.** The official SDKs stamp a telemetry field
  like `"origin": "python-sdk@4.62.0"` into every body; without ignoring it
  every SDK upgrade would invalidate every cassette. Add more fields to skip
  with `--ignore-field` — and pass the same fields when recording and
  replaying, because they change the key.
- **Repeated identical requests are a sequence.** A crawl polls the same status
  URL several times; the exchanges are stored in order and replayed in order,
  and after the last one the last response repeats (so a poll loop finishes).
- **A miss fails loudly.** In replay mode an unrecorded request returns HTTP 422
  with `code: "REPLAYCRAWL_NO_CASSETTE"`, the key and a hint — the SDK raises
  instead of falling back to the network.

## In tests

```python
import pytest
from firecrawl import Firecrawl
from replaycrawl import Proxy

@pytest.fixture
def firecrawl_url():
    with Proxy("tests/cassettes", mode="replay", port=0, quiet=True) as proxy:
        yield proxy.url

def test_scrape(firecrawl_url):
    client = Firecrawl(api_key="fc-test", api_url=firecrawl_url)
    doc = client.scrape("https://example.com", formats=["markdown"])
    assert doc.metadata.title == "Example Domain"
    assert doc.markdown
```

The proxy can also be run from the CLI in one test session while a whole app
runs against it.

## Cassette format

One JSON file per key, named `<key>.json`, safe to commit and diff:

```json
{
  "replaycrawl": 1,
  "key": "219040dcfc42783b",
  "method": "POST",
  "path": "/v2/scrape",
  "request": {
    "query": "",
    "body": { "url": "https://example.com", "formats": ["markdown"], "origin": "python-sdk@4.62.0" }
  },
  "exchanges": [
    {
      "response": { "status": 200, "content_type": "application/json", "body": { "json": { "success": true } } },
      "recorded_at": "2026-12-14T19:16:00Z",
      "upstream": "http://127.0.0.1:3002"
    }
  ]
}
```

Bodies are stored as parsed JSON (base64 when not JSON), so a cassette stays
readable; the response is re-serialised on replay — same JSON content, not
necessarily the same byte spacing as the wire. The body here is truncated for
readability. Exchange lists hold every recorded response for the same request,
in order.

## Real recordings in this repo

`examples/cassettes/` holds two sessions recorded with the official Python SDK
(`firecrawl` 4.62.0) on 2026-12-14, and `examples/demo.py` is the script that
produced them:

| cassette dir | upstream | calls | replay digest |
|---|---|---|---|
| `examples/cassettes/local` | a self-hosted Firecrawl at `http://127.0.0.1:3002` | scrape, map, crawl (1 page, 4 polls) — 7 exchanges | identical to the recorded run |
| `examples/cassettes/cloud` | `https://api.firecrawl.dev` keyless free tier | scrape, search — 2 exchanges | identical to the recorded run |

```bash
python -m replaycrawl replay --cassette examples/cassettes/local &
python examples/demo.py --api-url http://127.0.0.1:8787 --preset local
```

The digest printed by the script (char counts, sha-256 prefixes, link lists)
was diffed between the recorded run and the offline replay: empty diff. Raw
logs, the negative controls, and what was not verified are in `NOTES.md`.

## Limits, stated plainly

- **It is not a mock.** Replay returns exactly what was recorded. If the live
  page would differ today, replay still returns the earlier response — that is
  the point, but it also means a cassette can go stale silently.
- **Strict matching.** Any change in a keyed field (URL, options) is a miss, not
  a fuzzy match. Optional SDK defaults that change between versions can cause
  misses; `--ignore-field` covers top-level fields only and must be the same on
  both sides.
- **No response redaction.** The request `Authorization` header and the body
  fields `headers`/`webhook` are not stored, but response bodies are stored as
  received. Record only pages you are happy to commit.
- **Re-recording replaces, it does not prune.** A record session rewrites the
  cassettes for the keys it hits; keys from an older session that no longer
  occur stay behind, so delete the directory when recording from scratch. One
  recorder per cassette directory at a time — there is no multi-process lock.
- **HTTP JSON only, Linux only so far.** Streaming endpoints (Interact
  sessions, browser CDP) were not tested. Tested on Linux with Python 3.14 and
  `firecrawl` 4.62.0; the Node SDK and the Firecrawl CLI were not exercised
  (any client that accepts a base URL should work). `pyproject.toml` asks for
  Python 3.10+.

## Development

```bash
pip install -e ".[test]"
pytest            # 34 tests; the 2 SDK tests skip when firecrawl is not installed
```

CI runs the suite on Python 3.10, 3.12 and 3.14 (`.github/workflows/ci.yml`).

MIT licence.
