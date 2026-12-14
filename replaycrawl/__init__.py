"""replaycrawl — record and replay Firecrawl API responses for tests.

    from replaycrawl import Proxy

    with Proxy("cassettes/demo", mode="replay").start() as proxy:
        client = Firecrawl(api_key="fc-test", api_url=proxy.url)
        doc = client.scrape("https://example.com")
"""

__version__ = "0.1.0"

from .cassette import DEFAULT_IGNORE_FIELDS, CassetteStore, canonical_body, request_key
from .proxy import Mode, Proxy, ReplayMiss

__all__ = [
    "CassetteStore",
    "DEFAULT_IGNORE_FIELDS",
    "Mode",
    "Proxy",
    "ReplayMiss",
    "canonical_body",
    "request_key",
    "__version__",
]
