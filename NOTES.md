# NOTES — what was actually run

Every line here is a command that executed on 2026-12-14 (Linux aarch64,
Python 3.14.9, `firecrawl` SDK 4.62.0, `pytest` 9.2.0). Where something was not
run it says so.

## Test suite

```
$ python -m pytest -q
..................................                                   [100%]
34 passed in 3.40s
```

10 cassette/key tests, 19 proxy tests, 3 CLI tests, 2 tests that drive the
official `firecrawl` SDK through the proxy (skipped if the SDK is not installed).
The proxy tests use a stub upstream HTTP server; the record→replay round trip
asserts that replay succeeds while the upstream points at a dead port and that
the upstream hit count does not change. Negative controls covered by tests: a
replay miss (422), an upstream that is down (502, nothing written), a malformed
`Content-Length` (400), an oversized body (413), an upstream URL that is
missing its scheme or points at the proxy itself (ValueError).

## Real recording 1 — self-hosted Firecrawl (`http://127.0.0.1:3002`)

`examples/demo.py --preset local` (scrape example.com, map docs.firecrawl.dev
limit 5, crawl limit 1) through `replaycrawl record`, then the same script
through `replaycrawl replay`, digests diffed:

```
DIGEST MATCH (local)
```

Record log — 7 exchanges; the crawl polls its job 4 times under one key:

```
POST /v2/scrape 200 recorded  key=219040dcfc42783b
POST /v2/map 200 recorded  key=9ba88546f27956c6
POST /v2/crawl 200 recorded  key=7ef56b4342660adc
GET /v2/crawl/1d80d5ab-1af3-4a0b-9223-efe107132782 200 recorded  key=ca19d2650426025c   (x4)
```

The four poll responses were `scraping` x3, then `completed`. Replay served
them in the same order (`[1/4]` … `[4/4]`); the replay process has no upstream
argument at all. Digest after both runs (byte-identical):

```json
{
  "crawl": {"pages": 1, "sha256": "8734c070a873c912", "status": "completed"},
  "map": {"count": 5, "links": ["https://docs.firecrawl.dev/advanced-scraping-guide", "..."]},
  "scrape": {"chars": 958, "sha256": "9405b1d765b65f4f", "source_url": "https://example.com/"}
}
```

## Real recording 2 — cloud API, keyless free tier (`https://api.firecrawl.dev`)

Same procedure with `--preset cloud` (scrape + search, no API key):

```
DIGEST MATCH (cloud)
POST /v2/scrape 200 recorded  key=219040dcfc42783b
POST /v2/search 200 recorded  key=cc0c584b593ca11c
```

Digest: scrape 959 chars (`cd43b41e401fc456`), 2 search hits
(`docs.firecrawl.dev/api-reference/v2-introduction`, `docs.firecrawl.dev/introduction`).
`map` on the cloud keyless tier answers 401 ("not supported by the keyless free
tier") — that is why the cloud preset does not call it.

## Negative control: replay miss

`Firecrawl(api_url=<replay proxy>).scrape("https://example.org/never-recorded")`:

```
FirecrawlError: Unexpected error during scrape: Status code 422. no recorded exchange for
POST /v2/scrape (key 8238b257c50fa8f2) in examples/cassettes/local. Re-record with
`replaycrawl record --cassette examples/cassettes/local`, or run the proxy in passthrough
mode to record the miss. - No additional error details provided.
```

The proxy answered 422 itself; nothing was forwarded. (The SDK retries only 502
and transport errors, so a 422 fails the test immediately.)

## Found while building

- The official Python SDK stamps `"origin": "python-sdk@4.62.0"` into every POST
  body. Keying on the raw body would break every cassette on an SDK bump, so
  `origin` is excluded from the key by default (`DEFAULT_IGNORE_FIELDS`); it is
  still stored in the cassette.
- The SDK retries 502 and transport errors; the replay-miss answer is a 422 so
  a test fails immediately instead of retrying a request that can never match.
- Forwarded requests set `Accept-Encoding: identity`: a gzip body would be
  stored compressed and replay incorrectly to a client that did not negotiate it.

## Independent review and what changed

An independent read was run before publishing with the Antigravity CLI
(`gemini-4-neon-high`, effort high) on the repository. Verdict: clears the bar
as an open-source repo, "barely". Its findings, and how each was closed:

| finding | resolution |
|---|---|
| `pip install replaycrawl` is not on PyPI | quickstart is now clone + `python -m replaycrawl`, `pip install -e .` offered for the console command |
| `--ignore-field` silently dropped the `origin` default | CLI appends to `DEFAULT_IGNORE_FIELDS`; test in `tests/test_cli.py` |
| Quickstart showed `FIRECRAWL_API_URL=... python app.py`, which the Python SDK does not read | docs show `api_url="http://127.0.0.1:8787"` (SDK constructor argument) |
| passthrough recorded poll 1 and then replayed it forever | a key that missed in passthrough stays in record mode for the session; poll sequence test added |
| re-recording appended to an old cassette while replay starts at index 0 | first hit per key in a record session resets that cassette; test added |
| `encode_body(b"null")` collapsed to an empty body | empty and JSON-null bodies are stored distinctly; roundtrip test added |
| `headers`/`webhook` request fields stored unredacted | stored as `"[redacted by replaycrawl]"` (still in the key); test added |
| malformed `Content-Length`, oversized bodies, bad upstream URL, upstream = proxy | 400 / 413 / ValueError; tests added |
| README over-claims ("forever", "every call costs credits", "runs anywhere 3.9+") | reworded; limits section rewritten |
| SDK retry claim in an earlier draft of this file | corrected: the SDK retries 502 and transport errors |
| suggested: delete NOTES.md, drop passthrough, drop CHANGELOG | not applied — NOTES is the audit trail, passthrough is fixed and tested, CHANGELOG is three lines; CI was added instead |

A second pass over the fixed clone closed four more findings: nested
`scrapeOptions.headers` is now redacted too (recursive redaction), a negative
chunk size is a 400 instead of an unbounded read, an invalid upstream port is
rejected before the socket is bound, and the per-session `_recording`/`_started`
state is read and written under a lock. Its verdict on this state: "it now
cleanly clears Firecrawl's stated bar as a focused, zero-dependency, CI-backed
open-source repo that runs end-to-end with an honest README."

After the fixes the suite is 34 tests, and both real recordings were re-run
with the final code (the logs above are from that run).

## Not run / not verified

- The Node SDK and the `firecrawl` CLI (no Node harness here). The proxy speaks
  plain HTTP, so they should work, but no test proves it.
- Streaming endpoints (Interact sessions, browser CDP): not recorded, not
  replayed.
- A cloud recording with an API key (only the keyless tier was used; the
  Authorization header path is covered by the stub upstream test).
- Python versions other than 3.14 and platforms other than Linux: CI covers
  3.10/3.12/3.14 on ubuntu-latest once the workflow has run there.
- Windows.
