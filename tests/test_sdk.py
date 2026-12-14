"""The official firecrawl SDK, pointed at the proxy with one argument.

Skipped when the SDK is not installed (``pip install -e ".[test]"``).
"""

from __future__ import annotations

import json

import pytest

firecrawl = pytest.importorskip("firecrawl")
from firecrawl import Firecrawl  # noqa: E402

from replaycrawl import Proxy  # noqa: E402


def test_sdk_scrape_recorded_then_replayed(tmp_path, stub):
    with Proxy(tmp_path, mode="record", upstream=stub.url, port=0, quiet=True) as rec:
        client = Firecrawl(api_key="fc-test-key", api_url=rec.url, timeout=20)
        doc = client.scrape("https://example.com", formats=["markdown"])
    assert doc.markdown == "# stub page for https://example.com"
    assert doc.metadata.source_url == "https://example.com"

    files = list(tmp_path.glob("*.json"))
    assert len(files) == 1
    recorded = json.loads(files[0].read_text())
    # The SDK stamps `origin` in the body; it is stored but ignored by the key.
    assert recorded["request"]["body"]["origin"].startswith("python-sdk@")

    with Proxy(tmp_path, mode="replay", port=0, quiet=True) as rep:
        client2 = Firecrawl(api_key="fc-test-key", api_url=rep.url, timeout=20)
        doc2 = client2.scrape("https://example.com", formats=["markdown"])
    assert doc2.markdown == doc.markdown
    assert doc2.metadata.source_url == doc.metadata.source_url
    assert len(stub.requests) == 1


def test_sdk_sees_a_real_error_on_a_replay_miss(tmp_path, stub):
    errors = getattr(firecrawl, "FirecrawlError", Exception)
    with Proxy(tmp_path, mode="replay", port=0, quiet=True) as rep:
        client = Firecrawl(api_key="fc-test-key", api_url=rep.url, timeout=20, max_retries=0)
        with pytest.raises(errors) as excinfo:
            client.scrape("https://not-in-the-cassette.example", formats=["markdown"])
    assert "422" in str(excinfo.value) or "REPLAYCRAWL_NO_CASSETTE" in str(excinfo.value)
