"""Proxy behaviour: record, replay, passthrough, misses."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest

from replaycrawl import Proxy

SCRAPE_BODY = json.dumps(
    {
        "url": "https://example.com",
        "formats": ["markdown"],
        "origin": "python-sdk@4.62.0",
    }
).encode()


def call(
    url: str,
    path: str = "/v2/scrape",
    body: bytes | None = SCRAPE_BODY,
    headers: dict | None = None,
    method: str | None = None,
) -> tuple[int, dict, dict]:
    """POST (or GET) to the proxy; returns status, headers, parsed JSON."""
    req = urllib.request.Request(
        url + path,
        data=body,
        method=method or ("POST" if body is not None else "GET"),
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, dict(resp.headers), json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), json.loads(exc.read() or b"{}")


def test_record_then_replay_roundtrip(tmp_path, stub):
    with Proxy(tmp_path, mode="record", upstream=stub.url, port=0, quiet=True) as rec:
        status, headers, body = call(
            rec.url, headers={"Authorization": "Bearer fc-super-secret"}
        )
    assert status == 200
    assert body["data"]["markdown"] == "# stub page for https://example.com"
    assert headers["X-Replaycrawl"] == "record"
    key = headers["X-Replaycrawl-Key"]

    cassette = json.loads((tmp_path / f"{key}.json").read_text())
    assert cassette["request"]["body"]["url"] == "https://example.com"
    assert cassette["exchanges"][0]["response"]["status"] == 200
    # the API key never reaches the cassette
    assert "fc-super-secret" not in (tmp_path / f"{key}.json").read_text()
    # the upstream saw exactly one request and was asked for an identity body
    assert len(stub.requests) == 1
    assert stub.requests[0]["authorization"] == "Bearer fc-super-secret"
    assert stub.requests[0]["accept_encoding"] == "identity"

    # Replay: upstream points at a dead port and must never be contacted.
    with Proxy(
        tmp_path, mode="replay", upstream="http://127.0.0.1:1", port=0, quiet=True
    ) as rep:
        status2, headers2, body2 = call(rep.url, headers={"Authorization": "Bearer other"})
    assert status2 == 200
    assert body2 == body
    assert headers2["X-Replaycrawl"] == "replay"
    assert len(stub.requests) == 1


def test_replay_miss_is_a_422_with_the_reason(tmp_path, stub):
    with Proxy(tmp_path, mode="replay", port=0, quiet=True) as rep:
        status, headers, body = call(
            rep.url, body=json.dumps({"url": "https://never-recorded.example"}).encode()
        )
    assert status == 422
    assert body["code"] == "REPLAYCRAWL_NO_CASSETTE"
    assert "no recorded exchange for POST /v2/scrape" in body["error"]
    assert "replaycrawl record --cassette" in body["error"]
    assert body["key"] == headers["X-Replaycrawl-Key"]


def test_recorded_changes_do_not_leak_between_identical_runs(tmp_path, stub):
    """A second identical request in record mode adds a second exchange."""
    with Proxy(tmp_path, mode="record", upstream=stub.url, port=0, quiet=True) as rec:
        call(rec.url)
        call(rec.url)
    files = list(tmp_path.glob("*.json"))
    assert len(files) == 1
    doc = json.loads(files[0].read_text())
    assert len(doc["exchanges"]) == 2


def test_polling_sequence_is_replayed_in_order(tmp_path, stub):
    with Proxy(tmp_path, mode="record", upstream=stub.url, port=0, quiet=True) as rec:
        status, _, start = call(rec.url, path="/v2/crawl", body=b'{"url": "https://docs.example"}')
        assert status == 200 and start["id"] == "job-1"
        polls = [call(rec.url, path="/v2/crawl/job-1", body=None)[2]["status"] for _ in range(3)]
        # record mode always forwards: 3 polls -> scraping, scraping, completed
        assert polls == ["scraping", "scraping", "completed"]

    with Proxy(tmp_path, mode="replay", port=0, quiet=True) as rep:
        assert call(rep.url, path="/v2/crawl", body=b'{"url": "https://docs.example"}')[2]["id"] == "job-1"
        replayed = [call(rep.url, path="/v2/crawl/job-1", body=None)[2]["status"] for _ in range(4)]
    assert replayed == ["scraping", "scraping", "completed", "completed"]


def test_passthrough_replays_known_and_records_new(tmp_path, stub):
    # A key that already has a cassette is replayed even in passthrough mode.
    with Proxy(tmp_path, mode="record", upstream=stub.url, port=0, quiet=True) as rec:
        call(rec.url)
    with Proxy(
        tmp_path, mode="passthrough", upstream=stub.url, port=0, quiet=True
    ) as pt:
        s1, h1, _ = call(pt.url)
        s2, h2, b2 = call(pt.url, body=b'{"url": "https://second.example"}')
        s3, h3, _ = call(pt.url, body=b'{"url": "https://second.example"}')
    assert (s1, h1["X-Replaycrawl"]) == (200, "replay")
    assert (s2, h2["X-Replaycrawl"]) == (200, "record")
    assert b2["data"]["markdown"] == "# stub page for https://second.example"
    # once a key was recorded in this session it stays in record mode, so a
    # poll loop finishes instead of replaying its own first poll forever
    assert (s3, h3["X-Replaycrawl"]) == (200, "record")
    assert len(stub.requests) == 3  # 1 in the record session + 2 recorded here


def test_passthrough_records_a_poll_sequence_then_replays_it(tmp_path, stub):
    with Proxy(
        tmp_path, mode="passthrough", upstream=stub.url, port=0, quiet=True
    ) as pt:
        call(pt.url, path="/v2/crawl", body=b'{"url": "https://docs.example"}')
        live = [call(pt.url, path="/v2/crawl/job-1", body=None)[2]["status"] for _ in range(3)]
    assert live == ["scraping", "scraping", "completed"]
    with Proxy(tmp_path, mode="replay", port=0, quiet=True) as rep:
        assert call(rep.url, path="/v2/crawl", body=b'{"url": "https://docs.example"}')[2]["id"] == "job-1"
        replayed = [call(rep.url, path="/v2/crawl/job-1", body=None)[2]["status"] for _ in range(4)]
    assert replayed == ["scraping", "scraping", "completed", "completed"]


def test_recording_again_replaces_the_old_session(tmp_path, stub):
    with Proxy(tmp_path, mode="record", upstream=stub.url, port=0, quiet=True) as rec:
        call(rec.url)
        call(rec.url)  # same session: two exchanges of one key
    files = list(tmp_path.glob("*.json"))
    assert len(files) == 1
    assert len(json.loads(files[0].read_text())["exchanges"]) == 2

    with Proxy(tmp_path, mode="record", upstream=stub.url, port=0, quiet=True) as rec2:
        call(rec2.url)  # a new session starts the cassette over
    doc = json.loads(files[0].read_text())
    assert len(doc["exchanges"]) == 1


def test_request_credentials_are_not_written_to_the_cassette(tmp_path, stub):
    body = json.dumps(
        {
            "url": "https://example.com",
            "headers": {"Cookie": "session=top-secret-cookie"},
            "webhook": {"url": "https://hook.example/secret-token"},
        }
    ).encode()
    with Proxy(tmp_path, mode="record", upstream=stub.url, port=0, quiet=True) as rec:
        status, _, _ = call(rec.url, body=body)
    assert status == 200
    raw = next(tmp_path.glob("*.json")).read_text()
    assert "top-secret-cookie" not in raw
    assert "secret-token" not in raw
    stored = json.loads(raw)
    assert stored["request"]["body"]["headers"] == "[redacted by replaycrawl]"
    assert stored["request"]["body"]["webhook"] == "[redacted by replaycrawl]"
    # the key still covers the real body, so replay with the same request hits
    with Proxy(tmp_path, mode="replay", port=0, quiet=True) as rep:
        status2, headers2, _ = call(rep.url, body=body)
    assert status2 == 200 and headers2["X-Replaycrawl"] == "replay"


def test_ignore_field_extends_the_defaults_in_the_proxy(tmp_path, stub):
    body_a = b'{"url": "https://example.com", "requestId": "1"}'
    body_b = b'{"url": "https://example.com", "requestId": "2"}'
    with Proxy(
        tmp_path,
        mode="record",
        upstream=stub.url,
        port=0,
        quiet=True,
        ignore_fields=("origin", "requestId"),
    ) as rec:
        call(rec.url, body=body_a)
    with Proxy(
        tmp_path,
        mode="replay",
        port=0,
        quiet=True,
        ignore_fields=("origin", "requestId"),
    ) as rep:
        status, headers, _ = call(rep.url, body=body_b)
    assert status == 200 and headers["X-Replaycrawl"] == "replay"
    # with the default fields the same request is a different key: a miss
    with Proxy(tmp_path, mode="replay", port=0, quiet=True) as rep2:
        status2, _, _ = call(rep2.url, body=body_b)
    assert status2 == 422


def test_ignore_fields_makes_sdk_version_bumps_replayable(tmp_path, stub):
    with Proxy(tmp_path, mode="record", upstream=stub.url, port=0, quiet=True) as rec:
        call(rec.url)
    # same semantic request, different "origin" field -> same key
    newer = json.dumps({"url": "https://example.com", "formats": ["markdown"], "origin": "python-sdk@9.9.9"}).encode()
    with Proxy(tmp_path, mode="replay", port=0, quiet=True) as rep:
        status, headers, _ = call(rep.url, body=newer)
    assert status == 200
    assert headers["X-Replaycrawl-Key"] == json.loads(next(tmp_path.glob("*.json")).read_text())["key"]


def test_upstream_failure_is_reported_not_recorded(tmp_path):
    with Proxy(
        tmp_path, mode="record", upstream="http://127.0.0.1:1", port=0, quiet=True, timeout=2
    ) as rec:
        status, _, body = call(rec.url)
    assert status == 502
    assert body["code"] == "REPLAYCRAWL_UPSTREAM_ERROR"
    assert list(tmp_path.glob("*.json")) == []


def test_invalid_mode_is_rejected(tmp_path):
    with pytest.raises(ValueError):
        Proxy(tmp_path, mode="nope")


def test_upstream_must_be_an_http_url(tmp_path):
    with pytest.raises(ValueError):
        Proxy(tmp_path, mode="record", upstream="api.firecrawl.dev")


def test_upstream_pointing_at_the_proxy_itself_is_refused(tmp_path):
    import socket as socketlib

    probe = socketlib.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    proxy = Proxy(
        tmp_path,
        mode="record",
        upstream=f"http://127.0.0.1:{port}",
        port=port,
        quiet=True,
    )
    with pytest.raises(ValueError):
        proxy.start()


def _raw_request(port: int, payload: bytes) -> bytes:
    import socket as socketlib

    with socketlib.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(payload)
        sock.shutdown(socketlib.SHUT_WR)
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    return b"".join(chunks)


def test_malformed_content_length_is_a_400(tmp_path, stub):
    with Proxy(tmp_path, mode="record", upstream=stub.url, port=0, quiet=True) as rec:
        raw = _raw_request(
            rec.port,
            b"POST /v2/scrape HTTP/1.1\r\nHost: x\r\nContent-Length: abc\r\n"
            b"Connection: close\r\n\r\n{}",
        )
    assert raw.startswith(b"HTTP/1.1 400")
    assert b"REPLAYCRAWL_BAD_LENGTH" in raw


def test_oversized_body_is_a_413(tmp_path, stub):
    import replaycrawl.proxy as proxy_mod

    with Proxy(tmp_path, mode="record", upstream=stub.url, port=0, quiet=True) as rec:
        raw = _raw_request(
            rec.port,
            (
                "POST /v2/scrape HTTP/1.1\r\nHost: x\r\n"
                f"Content-Length: {proxy_mod.MAX_BODY_BYTES + 1}\r\n"
                "Connection: close\r\n\r\n"
            ).encode(),
        )
    assert raw.startswith(b"HTTP/1.1 413")
    assert b"REPLAYCRAWL_BODY_TOO_LARGE" in raw


def test_negative_chunk_size_is_a_400(tmp_path, stub):
    with Proxy(tmp_path, mode="record", upstream=stub.url, port=0, quiet=True) as rec:
        raw = _raw_request(
            rec.port,
            b"POST /v2/scrape HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n-1\r\n{}\r\n0\r\n\r\n",
        )
    assert raw.startswith(b"HTTP/1.1 400")
    assert b"REPLAYCRAWL_BAD_CHUNK" in raw


def test_nested_scrape_options_headers_are_redacted(tmp_path, stub):
    body = json.dumps(
        {
            "url": "https://example.com",
            "scrapeOptions": {
                "formats": ["markdown"],
                "headers": {"Authorization": "Bearer nested-site-token"},
            },
        }
    ).encode()
    with Proxy(tmp_path, mode="record", upstream=stub.url, port=0, quiet=True) as rec:
        status, _, _ = call(rec.url, path="/v2/crawl", body=body)
    assert status == 200
    raw = next(tmp_path.glob("*.json")).read_text()
    assert "nested-site-token" not in raw
    stored = json.loads(raw)
    assert stored["request"]["body"]["scrapeOptions"]["headers"] == "[redacted by replaycrawl]"
    assert stored["request"]["body"]["scrapeOptions"]["formats"] == ["markdown"]


def test_invalid_upstream_port_is_rejected_before_binding(tmp_path):
    with pytest.raises(ValueError):
        Proxy(tmp_path, mode="record", upstream="http://127.0.0.1:99999")
    with pytest.raises(ValueError):
        Proxy(tmp_path, mode="record", upstream="http://127.0.0.1:notaport")
