"""CLI: ``python3 -m sdr_watchdog [--once] [--dry-run] [--check-config]`` (design §4.2).

Exit codes: 0 ok, 2 configuration error, 1 unexpected runtime error.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import traceback
from collections.abc import Mapping, Sequence
from dataclasses import replace
from types import FrameType
from typing import TextIO

from sdr_watchdog.act import Deps, Watchdog, monotonic
from sdr_watchdog.config import Config, ConfigError, load_config
from sdr_watchdog.logfmt import Logger
from sdr_watchdog.notify import Notifier
from sdr_watchdog.observe import Observer, subprocess_run, urllib_fetch
from sdr_watchdog.state import BOOT_ID_PATH, StateStore, read_boot_id

EXIT_OK = 0
EXIT_RUNTIME = 1
EXIT_CONFIG = 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m sdr_watchdog",
        description="Restart the ADS-B decoder container when it stops processing samples "
        "while the RTL-SDR dongle is present and settled.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="run one tick, print the observation and decision as JSON, exit "
        "(read-only: never acts, writes no files)",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="decide and log, never act (overrides env)"
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="validate and print the effective configuration, exit",
    )
    return parser


def default_deps(cfg: Config, logger: Logger, env: Mapping[str, str]) -> Deps:
    observer = Observer(cfg=cfg, fetch=urllib_fetch, run=subprocess_run)
    notifier = Notifier(env.get("NOTIFY_SOCKET"))
    return Deps(
        observe=observer.observe,
        run=subprocess_run,
        clock=monotonic,
        store=StateStore(cfg.state_dir),
        boot_id=lambda: read_boot_id(BOOT_ID_PATH),
        logger=logger,
        notify=notifier.notify,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    deps: Deps | None = None,
    install_signals: bool = True,
) -> int:
    env = os.environ if env is None else env
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    args = build_parser().parse_args(argv)

    try:
        cfg = load_config(env, dry_run_override=args.dry_run)
    except ConfigError as exc:
        err.write("sdr_watchdog: configuration error:\n")
        for problem in exc.problems:
            err.write(f"  {problem}\n")
        err.flush()
        return EXIT_CONFIG

    if args.check_config:
        out.write(json.dumps(cfg.env_items(), indent=2, sort_keys=True) + "\n")
        out.flush()
        return EXIT_OK

    if args.once:
        # Diagnostic only: logs go to stderr so stdout carries just the JSON.
        once_cfg = replace(cfg, dry_run=True)
        logger = Logger(err)
        d = deps or default_deps(once_cfg, logger, env)
        try:
            watchdog = Watchdog(once_cfg, d, persist=False)
            watchdog.start()
            result = watchdog.tick()
        except Exception:
            traceback.print_exc(file=err)
            return EXIT_RUNTIME
        out.write(json.dumps(result.to_json(), indent=2, sort_keys=True) + "\n")
        out.flush()
        return EXIT_OK

    logger = Logger(out)
    d = deps or default_deps(cfg, logger, env)
    stop = threading.Event()
    received: list[str] = []

    def on_signal(signum: int, _frame: FrameType | None) -> None:
        if not stop.is_set():
            received.append(signal.Signals(signum).name)
            d.notify("STOPPING=1")
        stop.set()

    if install_signals:
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)

    watchdog = Watchdog(cfg, d)
    try:
        watchdog.start()
        watchdog.run(stop.wait)
    except Exception as exc:
        d.logger.event("stop", {"reason": "error", "error": type(exc).__name__})
        traceback.print_exc(file=err)
        return EXIT_RUNTIME
    d.logger.event("stop", {"reason": "signal", "signal": received[0] if received else "none"})
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
