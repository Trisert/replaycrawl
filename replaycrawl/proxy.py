"""Local HTTP proxy in front of the Firecrawl API.

    app ──▶ http://127.0.0.1:8787 ──(record)──▶ https://api.firecrawl.dev
                  │
                  └─ cassettes/<key>.json (replay)

Three modes:

* ``record``      forward every request upstream and write the cassette;
                  the first hit for a key starts that cassette over, so
                  re-recording a session replaces it instead of appending.
* ``replay``      never touch the network; serve recorded exchanges only.
* ``passthrough`` serve a known key from its cassette; for a key with no
                  cassette, forward and record — and keep forwarding that
                  key for the rest of the session, so a crawl poll loop
                  records its whole sequence.

Only the standard library is used, so the proxy runs anywhere Python runs.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import threading
from enum import Enum
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

from . import __version__
from .cassette import (
    DEFAULT_IGNORE_FIELDS,
    CassetteStore,
    canonical_body,
    decode_body,
    encode_body,
    request_key,
)

CLOUD_URL = "https://api.firecrawl.dev"
MAX_BODY_BYTES = 25 * 1024 * 1024  # refuse request bodies above 25 MB

# RFC 7230 hop-by-hop headers: never forwarded, never stored.
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)

# Request-body fields that can carry credentials for the target site (custom
# headers, webhook tokens). They stay in the matching key but are never
# written to the cassette.
_SENSITIVE_BODY_FIELDS = ("headers", "webhook")


def default_upstream() -> str:
    """``$FIRECRAWL_API_URL`` if set, else the cloud API."""
    return os.environ.get("FIRECRAWL_API_URL") or CLOUD_URL


class Mode(str, Enum):
    RECORD = "record"
    REPLAY = "replay"
    PASSTHROUGH = "passthrough"


class ReplayMiss(LookupError):
    """The replay cassette has no exchange for the request that was made."""

    def __init__(self, key: str, method: str, path: str, cassette_dir: str):
        self.key = key
        self.method = method
        self.path = path
        self.cassette_dir = cassette_dir
        super().__init__(
            f"no recorded exchange for {method} {path} (key {key}) in {cassette_dir}. "
            f"Re-record with `replaycrawl record --cassette {cassette_dir}`, "
            "or run the proxy in passthrough mode to record the miss."
        )


class _BadRequest(Exception):
    """A request the proxy cannot read (malformed length, body too large...)."""

    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = code
        super().__init__(message)


def _validate_upstream(url: str) -> str:
    try:
        parts = urlsplit(url)
        port = parts.port  # raises ValueError on a non-numeric or out-of-range port
    except ValueError:
        raise ValueError(f"upstream is not a valid URL: {url!r}") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(
            f"upstream must be an http(s) URL with a host, got {url!r} "
            "(for example https://api.firecrawl.dev)"
        )
    if port is not None and not 0 < port < 65536:
        raise ValueError(f"upstream port out of range: {url!r}")
    return url.rstrip("/")


class Proxy:
    """A replaycrawl proxy bound to ``host:port``.

    ``Proxy(...).start()`` binds the socket and serves in a background thread;
    use it as a context manager or call ``stop()`` when done. ``port=0`` picks
    a free port and ``proxy.url`` reports the address actually bound.
    """

    def __init__(
        self,
        cassette_dir: str | os.PathLike[str],
        mode: str | Mode = Mode.REPLAY,
        upstream: Optional[str] = None,
        host: str = "127.0.0.1",
        port: int = 8787,
        ignore_fields: Iterable[str] = DEFAULT_IGNORE_FIELDS,
        quiet: bool = False,
        timeout: float = 180.0,
    ):
        self.store = CassetteStore(cassette_dir)
        self.mode = Mode(mode)
        if self.mode in (Mode.RECORD, Mode.PASSTHROUGH):
            self.upstream = _validate_upstream(upstream or default_upstream())
        else:
            self.upstream = upstream.rstrip("/") if upstream else ""
        self.host = host
        self.port = port
        self.ignore_fields = tuple(ignore_fields)
        self.quiet = quiet
        self.timeout = timeout
        self.cassette_dir = str(self.store.directory)
        self.url = ""
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        # Keys being recorded in this session (record mode), or keys that
        # missed in passthrough mode and stay in record mode for the session.
        # Handlers run in several threads, so both are read and written under
        # _state_lock.
        self._state_lock = threading.Lock()
        self._recording: set[str] = set()
        self._started: set[str] = set()

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> "Proxy":
        if self._server is not None:
            return self
        handler = partial(_Handler, proxy=self)
        server = ThreadingHTTPServer((self.host, self.port), handler)
        server.daemon_threads = True
        self._server = server
        self.port = server.server_address[1]
        self.url = f"http://{self.host}:{self.port}"
        if self.mode in (Mode.RECORD, Mode.PASSTHROUGH) and self._points_at_itself():
            # not serving yet: close the socket directly (shutdown() would wait
            # for a serve_forever loop that was never started)
            self._server = None
            server.server_close()
            raise ValueError(
                f"upstream {self.upstream} is this proxy ({self.url}); "
                "point --upstream at the real Firecrawl API"
            )
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
            name="replaycrawl-proxy",
        )
        self._thread.start()
        if not self.quiet:
            self.log(
                f"listening on {self.url}  mode={self.mode.value}  "
                f"cassette={self.cassette_dir}"
                + (f"  upstream={self.upstream}" if self.mode != Mode.REPLAY else "")
            )
        return self

    def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()
        self._thread = None

    def __enter__(self) -> "Proxy":
        return self.start()

    def __exit__(self, *exc_info: Any) -> None:
        self.stop()

    # -- helpers -----------------------------------------------------------

    def _points_at_itself(self) -> bool:
        up = urlsplit(self.upstream)
        up_port = up.port or (443 if up.scheme == "https" else 80)
        return up_port == self.port and up.hostname in (
            self.host,
            "127.0.0.1",
            "localhost",
        )

    def log(self, message: str) -> None:
        if not self.quiet:
            print(f"[replaycrawl] {message}", flush=True)

    def forward(
        self,
        method: str,
        path: str,
        query: str,
        body: bytes,
        client_headers: Any,
    ) -> tuple[int, str, bytes]:
        """Send the request to the upstream Firecrawl and return its response."""
        base = urlsplit(self.upstream)
        conn_cls = (
            http.client.HTTPSConnection
            if base.scheme == "https"
            else http.client.HTTPConnection
        )
        conn = conn_cls(base.hostname, base.port, timeout=self.timeout)
        target = base.path.rstrip("/") + path + (("?" + query) if query else "")
        headers: dict[str, str] = {}
        for name, value in client_headers.items():
            low = name.lower()
            if low in _HOP_BY_HOP or low in (
                "host",
                "content-length",
                "accept-encoding",
            ):
                continue
            headers[name] = value
        # Ask for an uncompressed body: the exchange is stored as-is and
        # replayed without the original Accept-Encoding negotiation.
        headers["Accept-Encoding"] = "identity"
        if body:
            headers["Content-Length"] = str(len(body))
        try:
            conn.request(method, target, body=body or None, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            content_type = resp.getheader("Content-Type") or "application/json"
            return resp.status, content_type, data
        finally:
            conn.close()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"replaycrawl/{__version__}"

    def __init__(self, *args: Any, proxy: Proxy, **kwargs: Any):
        self.proxy = proxy
        super().__init__(*args, **kwargs)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # The default handler writes to stderr; Proxy.log replaces it.
        return

    # -- request plumbing --------------------------------------------------

    def _read_body(self) -> bytes:
        transfer = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer:
            chunks: list[bytes] = []
            total = 0
            while True:
                line = self.rfile.readline(65537).strip()
                try:
                    size = int(line.split(b";")[0], 16)
                except ValueError:
                    raise _BadRequest(
                        400, "REPLAYCRAWL_BAD_CHUNK", "malformed chunked request body"
                    ) from None
                if size == 0:
                    while True:  # consume trailers
                        trailer = self.rfile.readline(65537)
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break
                if size < 0:
                    raise _BadRequest(
                        400, "REPLAYCRAWL_BAD_CHUNK", "negative chunk size"
                    )
                total += size
                if total > MAX_BODY_BYTES:
                    raise _BadRequest(
                        413,
                        "REPLAYCRAWL_BODY_TOO_LARGE",
                        f"request body exceeds {MAX_BODY_BYTES} bytes",
                    )
                chunk = self.rfile.read(size)
                if len(chunk) != size:
                    raise _BadRequest(
                        400, "REPLAYCRAWL_SHORT_BODY", "chunked request body ended early"
                    )
                chunks.append(chunk)
                self.rfile.read(2)  # CRLF after each chunk
            return b"".join(chunks)

        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return b""
        try:
            length = int(raw_length)
        except ValueError:
            raise _BadRequest(
                400, "REPLAYCRAWL_BAD_LENGTH", "Content-Length is not a number"
            ) from None
        if length < 0:
            raise _BadRequest(400, "REPLAYCRAWL_BAD_LENGTH", "negative Content-Length")
        if length > MAX_BODY_BYTES:
            raise _BadRequest(
                413,
                "REPLAYCRAWL_BODY_TOO_LARGE",
                f"request body exceeds {MAX_BODY_BYTES} bytes",
            )
        if length == 0:
            return b""
        body = self.rfile.read(length)
        if len(body) != length:
            raise _BadRequest(
                400, "REPLAYCRAWL_SHORT_BODY", "request body ended before Content-Length"
            )
        return body

    def _send(
        self,
        status: int,
        content_type: str,
        body: bytes,
        *,
        source: str,
        key: str,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type or "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Replaycrawl", source)
        self.send_header("X-Replaycrawl-Key", key)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any], key: str) -> None:
        self._send(
            status,
            "application/json",
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            source="error",
            key=key,
        )

    # -- verbs -------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        self._handle()

    def do_POST(self) -> None:  # noqa: N802
        self._handle()

    def do_PUT(self) -> None:  # noqa: N802
        self._handle()

    def do_PATCH(self) -> None:  # noqa: N802
        self._handle()

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle()

    def _handle(self) -> None:
        proxy = self.proxy
        method = self.command.upper()
        split = urlsplit(self.path)
        path, query = split.path, split.query
        try:
            body = self._read_body()
        except _BadRequest as exc:
            self.close_connection = True
            self._send_json(
                exc.status,
                {"success": False, "code": exc.code, "error": f"replaycrawl: {exc}"},
                key="",
            )
            proxy.log(f"{method} {path} {exc.status} {exc.code}")
            return

        canonical = canonical_body(body, proxy.ignore_fields)
        key = request_key(method, path, query, canonical)
        request_info = {
            "query": query,
            "body": _store_request_body(body),
        }

        # Decide, atomically, whether this request is forwarded or replayed:
        # in record mode every request is forwarded (first hit per key resets
        # its cassette); in passthrough a key that already missed stays in
        # record mode for the rest of the session.
        with proxy._state_lock:
            if proxy.mode is Mode.RECORD:
                forward = True
                reset = key not in proxy._started
                proxy._started.add(key)
            elif key in proxy._recording:
                forward = True
                reset = False
            else:
                forward = False
                reset = False

        if forward:
            self._forward_and_record(
                method, path, query, key, request_info, body, reset=reset
            )
            return

        exchange, index, total = proxy.store.next_response(key)
        if exchange is None:
            if proxy.mode is Mode.REPLAY:
                miss = ReplayMiss(key, method, path, proxy.cassette_dir)
                self._send_json(
                    422,
                    {
                        "success": False,
                        "code": "REPLAYCRAWL_NO_CASSETTE",
                        "error": str(miss),
                        "key": key,
                        "method": method,
                        "path": path,
                        "cassette_dir": proxy.cassette_dir,
                    },
                    key,
                )
                proxy.log(f"{method} {path} 422 no cassette  key={key}")
                return
            # passthrough, first time this key shows up: record it for the
            # rest of the session (so a poll loop records every response)
            with proxy._state_lock:
                proxy._recording.add(key)
            self._forward_and_record(
                method, path, query, key, request_info, body, reset=False
            )
            return

        recorded = exchange["response"]
        self._send(
            recorded["status"],
            recorded.get("content_type") or "application/json",
            decode_body(recorded["body"]),
            source="replay",
            key=key,
        )
        proxy.log(
            f"{method} {path} {recorded['status']} replay "
            f"[{index + 1}/{total}]  key={key}"
        )

    def _forward_and_record(
        self,
        method: str,
        path: str,
        query: str,
        key: str,
        request_info: dict[str, Any],
        body: bytes,
        reset: bool = False,
    ) -> None:
        proxy = self.proxy
        try:
            status, content_type, raw = proxy.forward(
                method, path, query, body, self.headers
            )
        except (OSError, http.client.HTTPException, socket.timeout) as exc:
            self._send_json(
                502,
                {
                    "success": False,
                    "code": "REPLAYCRAWL_UPSTREAM_ERROR",
                    "error": f"replaycrawl: upstream {proxy.upstream} failed: {exc}",
                    "key": key,
                },
                key,
            )
            proxy.log(f"{method} {path} 502 upstream error: {exc}")
            return

        response = {
            "status": status,
            "content_type": content_type,
            "body": encode_body(raw),
        }
        proxy.store.append(
            key, method, path, request_info, response, proxy.upstream, reset=reset
        )
        self._send(status, content_type, raw, source="record", key=key)
        proxy.log(f"{method} {path} {status} recorded  key={key}")


def _redact(value: Any) -> Any:
    """Replace credential-bearing keys at any depth of a JSON value."""
    if isinstance(value, dict):
        return {
            k: ("[redacted by replaycrawl]" if k in _SENSITIVE_BODY_FIELDS else _redact(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


def _store_request_body(body: bytes) -> Any:
    """Request body for the cassette: JSON when possible, else text.

    Credential-bearing fields (target ``headers``, ``webhook``, at the top
    level or nested in ``scrapeOptions``) are replaced with a marker before
    the body is written.
    """
    if not body:
        return None
    try:
        parsed = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return body.decode("utf-8", errors="replace")
    return _redact(parsed)
