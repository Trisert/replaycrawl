"""Shared fixtures: a tiny stand-in for the Firecrawl API."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


class StubUpstream:
    """Serves three routes with Firecrawl-shaped JSON and counts hits."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.poll_count = 0
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        self._server.stub = self  # type: ignore[attr-defined]
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )

    def start(self) -> "StubUpstream":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class _StubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    @property
    def stub(self) -> StubUpstream:
        return self.server.stub  # type: ignore[attr-defined]

    def _json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:  # noqa: N802
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.loads(raw or b"{}")
        self.stub.requests.append(
            {
                "method": "POST",
                "path": self.path,
                "body": body,
                "authorization": self.headers.get("Authorization"),
                "accept_encoding": self.headers.get("Accept-Encoding"),
            }
        )
        if self.path == "/v2/scrape":
            url = body.get("url", "")
            self._json(
                200,
                {
                    "success": True,
                    "data": {
                        "markdown": f"# stub page for {url}",
                        "metadata": {"sourceURL": url, "title": "Stub page"},
                    },
                },
            )
        elif self.path == "/v2/crawl":
            self.stub.poll_count = 0
            self._json(
                200,
                {
                    "success": True,
                    "id": "job-1",
                    "url": f"{self.stub.url}/v2/crawl/job-1",
                },
            )
        else:
            self._json(404, {"success": False, "error": f"stub: no route for {self.path}"})

    def do_GET(self) -> None:  # noqa: N802
        self.stub.requests.append({"method": "GET", "path": self.path})
        if self.path == "/v2/crawl/job-1":
            self.stub.poll_count += 1
            done = self.stub.poll_count >= 3
            self._json(
                200,
                {
                    "status": "completed" if done else "scraping",
                    "total": 1,
                    "completed": 1 if done else 0,
                    "data": [{"markdown": "crawled page"}] if done else [],
                },
            )
        else:
            self._json(404, {"success": False, "error": f"stub: no route for {self.path}"})


@pytest.fixture
def stub():
    upstream = StubUpstream().start()
    try:
        yield upstream
    finally:
        upstream.stop()
