"""Cassette keying and storage."""

from __future__ import annotations

import json

import pytest

from replaycrawl.cassette import (
    DEFAULT_IGNORE_FIELDS,
    CassetteStore,
    canonical_body,
    decode_body,
    encode_body,
    request_key,
    summarize,
)


def key_for(method: str, path: str, body: bytes, query: str = "") -> str:
    return request_key(method, path, query, canonical_body(body))


def test_key_ignores_json_key_order_and_whitespace():
    a = b'{"url": "https://example.com", "formats": ["markdown"], "limit": 3}'
    b = b'{ "limit":3, "formats":["markdown"],\n  "url":"https://example.com" }'
    assert canonical_body(a) == canonical_body(b)
    assert key_for("POST", "/v2/scrape", a) == key_for("POST", "/v2/scrape", b)


def test_origin_is_ignored_by_default():
    assert "origin" in DEFAULT_IGNORE_FIELDS
    a = json.dumps({"url": "https://example.com", "origin": "python-sdk@4.62.0"}).encode()
    b = json.dumps({"url": "https://example.com", "origin": "python-sdk@5.0.0"}).encode()
    assert key_for("POST", "/v2/scrape", a) == key_for("POST", "/v2/scrape", b)


def test_ignore_fields_is_configurable():
    a = b'{"url": "https://a.example", "requestId": "1"}'
    b = b'{"url": "https://a.example", "requestId": "2"}'
    assert canonical_body(a) != canonical_body(b)
    assert canonical_body(a, ("requestId",)) == canonical_body(b, ("requestId",))
    assert key_for("POST", "/v2/scrape", a) != key_for("POST", "/v2/scrape", b)


def test_query_order_does_not_change_the_key():
    body = b"{}"
    assert key_for("GET", "/v2/crawl/x", body, "b=2&a=1") == key_for(
        "GET", "/v2/crawl/x", body, "a=1&b=2"
    )
    assert key_for("GET", "/v2/crawl/x", body, "a=1") != key_for(
        "GET", "/v2/crawl/x", body, "a=2"
    )


def test_different_url_or_method_or_path_is_a_different_key():
    a = b'{"url": "https://a.example"}'
    b = b'{"url": "https://b.example"}'
    assert key_for("POST", "/v2/scrape", a) != key_for("POST", "/v2/scrape", b)
    assert key_for("POST", "/v2/scrape", a) != key_for("POST", "/v2/map", a)
    assert key_for("POST", "/v2/scrape", a) != key_for("GET", "/v2/scrape", a)


def test_non_json_body_is_hashed_raw():
    assert canonical_body(b"plain text").startswith("raw:")
    assert canonical_body(b"plain text") == canonical_body(b"plain text")
    assert canonical_body(b"plain text") != canonical_body(b"other text")
    assert canonical_body(b"") == ""


def test_next_response_walks_the_sequence_then_repeats_the_last(tmp_path):
    store = CassetteStore(tmp_path)
    body = b'{"url": "https://example.com"}'
    key = request_key("GET", "/v2/crawl/job-1", "", "")
    for i in range(3):
        store.append(
            key,
            "GET",
            "/v2/crawl/job-1",
            {"query": "", "body": None},
            {"status": 200, "content_type": "application/json", "body": {"json": {"n": i}}},
            "http://stub",
        )

    got = [store.next_response(key)[0]["response"]["body"]["json"]["n"] for _ in range(5)]
    assert got == [0, 1, 2, 2, 2]
    assert store.next_response("0123456789abcdef")[0] is None
    assert body  # quiet linter


def test_append_preserves_existing_exchanges(tmp_path):
    store = CassetteStore(tmp_path)
    key = "abcdabcdabcdabcd"
    store.append(
        key,
        "POST",
        "/v2/scrape",
        {"query": "", "body": {"url": "https://example.com"}},
        {"status": 200, "content_type": "application/json", "body": {"json": {"success": True}}},
        "http://stub",
    )
    store.append(
        key,
        "POST",
        "/v2/scrape",
        {"query": "", "body": {"url": "https://example.com"}},
        {"status": 429, "content_type": "application/json", "body": {"json": {"success": False}}},
        "http://stub",
    )
    doc = json.loads((tmp_path / f"{key}.json").read_text())
    assert [e["response"]["status"] for e in doc["exchanges"]] == [200, 429]
    rows = summarize(tmp_path)
    assert rows == [
        {
            "key": key,
            "method": "POST",
            "path": "/v2/scrape",
            "exchanges": 2,
            "statuses": [200, 429],
        }
    ]


def test_body_encoding_roundtrip():
    for raw in (b"", b'{"a": 1}', "caffè".encode("utf-8"), b"\x00\x01binary"):
        assert decode_body(encode_body(raw)) == raw
    # JSON null must not be confused with an empty body
    assert decode_body(encode_body(b"null")) == b"null"
    assert decode_body(encode_body(b"")) == b""


def test_path_for_rejects_a_bad_key(tmp_path):
    store = CassetteStore(tmp_path)
    with pytest.raises(ValueError):
        store.path_for("../../etc/passwd")
