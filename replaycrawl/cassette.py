"""Cassette format: one JSON file per distinct request.

A cassette holds every recorded exchange for one request signature
(method + path + query + normalised body). Repeated identical requests — a
crawl status poll is the common case — are stored as an ordered list and
replayed in order; after the last exchange the last response repeats.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import parse_qsl, urlencode

FORMAT_VERSION = 1

# Top-level body fields dropped before a request is keyed.
# ``origin`` is telemetry stamped by the official SDKs (e.g. "python-sdk@4.62.0"):
# it changes on every SDK bump and must not invalidate a recording.
DEFAULT_IGNORE_FIELDS: tuple[str, ...] = ("origin",)


def canonical_body(
    body: bytes, ignore_fields: Iterable[str] = DEFAULT_IGNORE_FIELDS
) -> str:
    """Return a deterministic string for a request body.

    JSON is parsed, top-level ``ignore_fields`` are removed and the rest is
    re-serialised with sorted keys, so key order and whitespace never change
    the key. A non-JSON body is hashed as raw bytes.
    """
    if not body:
        return ""
    try:
        parsed = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return "raw:" + hashlib.sha256(body).hexdigest()
    if isinstance(parsed, dict) and ignore_fields:
        drop = set(ignore_fields)
        parsed = {k: v for k, v in parsed.items() if k not in drop}
    return json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def normalize_query(query: str) -> str:
    """Sort query parameters so ``?a=1&b=2`` and ``?b=2&a=1`` are one request."""
    if not query:
        return ""
    pairs = parse_qsl(query, keep_blank_values=True)
    return urlencode(sorted(pairs))


def request_key(method: str, path: str, query: str, canonical: str) -> str:
    """16 hex chars identifying a request: method, path, query, canonical body."""
    target = f"{method.upper()} {path}"
    q = normalize_query(query)
    if q:
        target += "?" + q
    digest = hashlib.sha256((target + "\n" + canonical).encode("utf-8")).hexdigest()
    return digest[:16]


def encode_body(raw: bytes) -> dict[str, Any]:
    """Store a body as JSON when possible, base64 otherwise.

    Empty bodies are stored as ``{"empty": true}`` and a JSON ``null`` is
    stored base64, so every byte string round-trips unambiguously.
    """
    if not raw:
        return {"empty": True}
    try:
        parsed = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        parsed = None
    if parsed is not None:
        return {"json": parsed}
    return {"base64": base64.b64encode(raw).decode("ascii")}


def decode_body(stored: dict[str, Any]) -> bytes:
    if stored.get("empty"):
        return b""
    if "json" in stored:
        return json.dumps(stored["json"], ensure_ascii=False).encode("utf-8")
    return base64.b64decode(stored.get("base64", ""))


class CassetteStore:
    """Reads and writes ``<directory>/<key>.json`` cassette files."""

    def __init__(self, directory: str | os.PathLike[str]):
        self.directory = Path(directory)
        self._lock = threading.Lock()
        self._cursor: dict[str, int] = {}

    def path_for(self, key: str) -> Path:
        if not (len(key) == 16 and all(c in "0123456789abcdef" for c in key)):
            raise ValueError(f"not a cassette key: {key!r}")
        return self.directory / f"{key}.json"

    def load(self, key: str) -> Optional[dict[str, Any]]:
        path = self.path_for(key)
        try:
            with path.open("r", encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            return None

    def next_response(
        self, key: str
    ) -> tuple[Optional[dict[str, Any]], int, int]:
        """Return (exchange, index, total) for the next hit on ``key``.

        The first call returns exchange 0, the second exchange 1, and so on;
        once the end is reached the last exchange repeats. Returns
        (None, 0, 0) when the key was never recorded.
        """
        with self._lock:
            doc = self.load(key)
            if not doc or not doc.get("exchanges"):
                return None, 0, 0
            exchanges = doc["exchanges"]
            turn = self._cursor.get(key, 0)
            index = min(turn, len(exchanges) - 1)
            self._cursor[key] = turn + 1
            return exchanges[index], index, len(exchanges)

    def append(
        self,
        key: str,
        method: str,
        path: str,
        request: dict[str, Any],
        response: dict[str, Any],
        upstream: str,
        reset: bool = False,
    ) -> int:
        """Append one exchange to the cassette for ``key``; returns its index.

        ``reset=True`` starts the cassette over (used on the first hit of a
        key in a record session, so re-recording replaces the old session
        instead of appending to it).
        """
        self.directory.mkdir(parents=True, exist_ok=True)
        with self._lock:
            doc = None if reset else self.load(key)
            if doc is None:
                doc = {
                    "replaycrawl": FORMAT_VERSION,
                    "key": key,
                    "method": method.upper(),
                    "path": path,
                    "request": request,
                    "exchanges": [],
                }
            exchange = {
                "response": response,
                "recorded_at": datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "upstream": upstream,
            }
            doc["exchanges"].append(exchange)
            path_on_disk = self.path_for(key)
            payload = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
            fd, tmp = tempfile.mkstemp(
                dir=str(self.directory), prefix=f".{key}.", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                os.replace(tmp, path_on_disk)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            return len(doc["exchanges"]) - 1


def summarize(directory: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """One row per cassette file, for ``replaycrawl list``."""
    root = Path(directory)
    rows: list[dict[str, Any]] = []
    if not root.exists():
        return rows
    for path in sorted(root.glob("*.json")):
        try:
            with path.open("r", encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            continue
        exchanges = doc.get("exchanges") or []
        rows.append(
            {
                "key": doc.get("key", path.stem),
                "method": doc.get("method", "?"),
                "path": doc.get("path", "?"),
                "exchanges": len(exchanges),
                "statuses": [e.get("response", {}).get("status") for e in exchanges],
            }
        )
    return rows
