"""Command line entry point: ``replaycrawl {record,replay,passthrough,list}``."""

from __future__ import annotations

import argparse
import sys
import threading
from typing import Optional, Sequence

from . import __version__
from .cassette import DEFAULT_IGNORE_FIELDS, summarize
from .proxy import CLOUD_URL, Mode, Proxy

_EPILOG = """\
examples:
  # record a session against your local Firecrawl (or the cloud API)
  replaycrawl record --cassette cassettes/demo --upstream http://127.0.0.1:3002

  # point your app / SDK at the proxy instead of the API, e.g.
  #   Firecrawl(api_key="fc-...", api_url="http://127.0.0.1:8787")
  python my_app.py

  # replay it later with no network and no credits spent
  replaycrawl replay --cassette cassettes/demo
"""


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--cassette",
        required=True,
        metavar="DIR",
        help="directory holding the cassette JSON files",
    )
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: 127.0.0.1)")
    parser.add_argument(
        "--port",
        type=int,
        default=8787,
        help="port to listen on, 0 picks a free one (default: 8787)",
    )
    parser.add_argument(
        "--ignore-field",
        action="append",
        dest="ignore_fields",
        metavar="FIELD",
        help=(
            "extra top-level request body field excluded from the matching key; "
            "repeatable (the defaults, %s, always apply)" % ", ".join(DEFAULT_IGNORE_FIELDS)
        ),
    )
    parser.add_argument("--quiet", action="store_true", help="do not log requests")


def _add_upstream(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--upstream",
        default=None,
        metavar="URL",
        help="Firecrawl base URL to forward to (default: $FIRECRAWL_API_URL, else "
        f"{CLOUD_URL})",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="replaycrawl",
        description="Record and replay Firecrawl API responses for offline, credit-free tests.",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    record = sub.add_parser("record", help="forward to the upstream API and record every exchange")
    _add_common(record)
    _add_upstream(record)

    replay = sub.add_parser("replay", help="serve recorded exchanges only; never calls the network")
    _add_common(replay)

    passthrough = sub.add_parser(
        "passthrough", help="replay what is recorded, forward and record what is not"
    )
    _add_common(passthrough)
    _add_upstream(passthrough)

    listing = sub.add_parser("list", help="list the cassettes in a directory")
    listing.add_argument("--cassette", required=True, metavar="DIR")

    return parser


def resolve_ignore_fields(args: argparse.Namespace) -> tuple[str, ...]:
    """Defaults first, then any --ignore-field values, without duplicates."""
    extra = tuple(getattr(args, "ignore_fields", None) or ())
    return tuple(dict.fromkeys(DEFAULT_IGNORE_FIELDS + extra))


def _serve(args: argparse.Namespace, mode: Mode) -> int:
    proxy = Proxy(
        cassette_dir=args.cassette,
        mode=mode,
        upstream=getattr(args, "upstream", None),
        host=args.host,
        port=args.port,
        ignore_fields=resolve_ignore_fields(args),
        quiet=args.quiet,
    )
    proxy.start()
    try:
        # Block the main thread while the daemon thread serves requests.
        threading.Event().wait()
    except KeyboardInterrupt:
        proxy.log("interrupted, shutting down")
    finally:
        proxy.stop()
    return 0


def _list(args: argparse.Namespace) -> int:
    rows = summarize(args.cassette)
    if not rows:
        print(f"no cassettes in {args.cassette}")
        return 1
    width = max(len(f"{r['method']} {r['path']}") for r in rows)
    for row in rows:
        statuses = ",".join(str(s) for s in row["statuses"])
        print(
            f"{row['key']}  {row['method'] + ' ' + row['path']:<{width}}  "
            f"{row['exchanges']} exchange(s)  [{statuses}]"
        )
    print(f"{len(rows)} cassette(s) in {args.cassette}")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "list":
        return _list(args)
    return _serve(args, Mode(args.command))


if __name__ == "__main__":
    sys.exit(main())
