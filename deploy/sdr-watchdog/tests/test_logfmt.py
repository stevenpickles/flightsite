from __future__ import annotations

import io

from sdr_watchdog.logfmt import Logger, excerpt, format_event
from tests.fakes import parse_logfmt


def test_plain_values_are_unquoted() -> None:
    line = format_event(
        "decoder_restart",
        {"reason": "not_live", "attempt": 2, "backoff_s": 60.0, "dry_run": False},
    )
    assert line == "event=decoder_restart reason=not_live attempt=2 backoff_s=60.0 dry_run=false"


def test_values_with_spaces_quotes_or_equals_are_quoted() -> None:
    line = format_event("restart_failed", {"stderr": 'Error: "x" a=b', "rc": 1, "e": ""})
    assert line == 'event=restart_failed stderr="Error: \\"x\\" a=b" rc=1 e=""'
    assert parse_logfmt(line) == {
        "event": "restart_failed",
        "stderr": 'Error: "x" a=b',
        "rc": "1",
        "e": "",
    }


def test_newlines_never_split_a_line() -> None:
    line = format_event("x", {"v": "a\nb\tc\x00"})
    assert "\n" not in line
    assert parse_logfmt(line)["v"].startswith("a\nb\tc")


def test_none_renders_as_none() -> None:
    assert format_event("dongle_present", {"bus": None}) == "event=dongle_present bus=none"


def test_excerpt_truncates_to_200_and_collapses_whitespace() -> None:
    assert excerpt("a\n  b") == "a b"
    assert len(excerpt("x" * 1000)) == 200


def test_logger_writes_one_flushed_line_per_event() -> None:
    class Spy(io.StringIO):
        flushes = 0

        def flush(self) -> None:
            Spy.flushes += 1
            super().flush()

    stream = Spy()
    logger = Logger(stream)
    logger.event("start", {"version": "0.1.0"})
    logger.event("stop")
    assert stream.getvalue() == "event=start version=0.1.0\nevent=stop\n"
    assert Spy.flushes == 2
