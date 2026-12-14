#!/usr/bin/env python3
"""Run a few real Firecrawl calls through replaycrawl and print a digest.

Point it at the proxy, not at the API:

    # 1. record (proxy started with: replaycrawl record --cassette ... --upstream ...)
    python examples/demo.py --api-url http://127.0.0.1:8787 --preset local > recorded.json

    # 2. replay (proxy started with: replaycrawl replay --cassette ...)
    python examples/demo.py --api-url http://127.0.0.1:8787 --preset local > replayed.json

    diff recorded.json replayed.json   # empty diff: same data, no network

Presets pick endpoints the upstream actually serves:
  local  — scrape + map + crawl (crawl polls a job, so its exchanges are a sequence)
  cloud  — scrape + search (both work on the keyless free tier)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys

from firecrawl import Firecrawl


def short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def run(preset: str, api_url: str, api_key: str | None) -> dict:
    client = Firecrawl(api_key=api_key, api_url=api_url, timeout=180)
    out: dict = {}

    doc = client.scrape("https://example.com", formats=["markdown"])
    markdown = doc.markdown or ""
    out["scrape"] = {
        "source_url": doc.metadata.source_url,
        "chars": len(markdown),
        "sha256": short_hash(markdown),
    }

    if preset == "local":
        found = client.map("https://docs.firecrawl.dev", limit=5)
        links = sorted(link.url for link in found.links or [])
        out["map"] = {"count": len(links), "links": links}

        job = client.crawl("https://docs.firecrawl.dev", limit=1)
        pages = job.data or []
        out["crawl"] = {
            "status": job.status,
            "pages": len(pages),
            "sha256": short_hash("\n".join(p.markdown or "" for p in pages)),
        }
    else:
        found = client.search("firecrawl v2 api", limit=2)
        results = found.web or []
        out["search"] = {
            "count": len(results),
            "urls": [r.url for r in results],
            "titles": [r.title for r in results],
        }

    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api-url", default=os.environ.get("REPLAYCRAWL_URL", "http://127.0.0.1:8787"))
    parser.add_argument("--api-key", default=os.environ.get("FIRECRAWL_API_KEY"))
    parser.add_argument("--preset", choices=["local", "cloud"], default="local")
    args = parser.parse_args()

    digest = run(args.preset, args.api_url, args.api_key)
    json.dump(digest, sys.stdout, indent=2, sort_keys=True, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
