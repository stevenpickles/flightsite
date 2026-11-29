"""A scripted host SDR watchdog for the Health page (slice 107, issue #291).

The demo stack runs no host watchdog, so without this the Health page's SDR
watchdog card would only ever read "not installed" there. Like the rest of
the demo it is a pure function of the wall clock: a version-1 ``status.json``
document (the shape ``deploy/sdr-watchdog`` writes) that reports a present,
live dongle and one restart after a reappearance a few hours ago, run through
the same parser the real file goes through — so the demo exercises the
allowlist rather than bypassing it.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Final

from flightsite.diagnostics.sdr_watchdog import SUPPORTED_VERSION, parse_status

#: How long before "now" the scripted document was written.
DEMO_WRITTEN_AGO_S: Final = 3.0

#: How long before the document the scripted restart happened.
DEMO_ACTION_AGO_S: Final = 3 * 3600.0

#: An arbitrary monotonic reading for the document; only differences matter.
_DEMO_MONO: Final = 864_000.0


def demo_document() -> dict[str, Any]:
    """The scripted version-1 ``status.json`` document."""
    return {
        "version": SUPPORTED_VERSION,
        "updated_mono": _DEMO_MONO,
        "dongle": {
            "present": True,
            "sysfs": "/sys/bus/usb/devices/1-1.3",
            "busnum": 1,
            "devnum": 27,
            "reappearances": 1,
        },
        "decoder": {"live": True, "last_advance_age_s": 1.0},
        "last_action": {
            "mono": _DEMO_MONO - DEMO_ACTION_AGO_S,
            "target": "ultrafeeder",
            "reason": "reappeared",
            "attempt": 1,
            "dry_run": False,
            "ok": True,
            "rc": 0,
        },
        "budget_left": 5,
        "dry_run": False,
    }


def demo_watchdog_status(now: datetime) -> dict[str, Any]:
    """The diagnostics section the scripted watchdog produces at ``now``."""
    return parse_status(
        demo_document(), written_at=now - timedelta(seconds=DEMO_WRITTEN_AGO_S), now=now
    )


__all__ = ["DEMO_ACTION_AGO_S", "DEMO_WRITTEN_AGO_S", "demo_document", "demo_watchdog_status"]
