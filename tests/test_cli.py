"""CLI option handling."""

from __future__ import annotations

from replaycrawl.cassette import DEFAULT_IGNORE_FIELDS
from replaycrawl.cli import build_parser, resolve_ignore_fields


def test_ignore_field_flag_adds_to_the_defaults(tmp_path):
    args = build_parser().parse_args(
        [
            "replay",
            "--cassette",
            str(tmp_path),
            "--ignore-field",
            "timestamp",
            "--ignore-field",
            "origin",  # already a default: listed once
        ]
    )
    fields = resolve_ignore_fields(args)
    assert fields == ("origin", "timestamp")
    assert DEFAULT_IGNORE_FIELDS[0] in fields


def test_no_flag_keeps_the_defaults(tmp_path):
    args = build_parser().parse_args(["replay", "--cassette", str(tmp_path)])
    assert resolve_ignore_fields(args) == DEFAULT_IGNORE_FIELDS


def test_list_lists_cassettes(tmp_path, capsys):
    from replaycrawl.cassette import CassetteStore
    from replaycrawl.cli import main

    store = CassetteStore(tmp_path)
    store.append(
        "0123456789abcdef",
        "POST",
        "/v2/scrape",
        {"query": "", "body": {"url": "https://example.com"}},
        {"status": 200, "content_type": "application/json", "body": {"json": {"ok": True}}},
        "https://api.firecrawl.dev",
    )
    assert main(["list", "--cassette", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "0123456789abcdef" in out and "POST /v2/scrape" in out and "[200]" in out

    assert main(["list", "--cassette", str(tmp_path / "missing")]) == 1
