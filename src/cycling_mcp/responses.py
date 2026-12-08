"""One result shape for every caller of the coach and nutrition layers.

A refusal is an answer, not a crash: "that FTP is outside the range I will
store" is something the caller acts on, and an exception thrown across a tool
or HTTP boundary arrives as an error string with no structure. Both the MCP
server and the web app go through `call`, so they report a refusal identically.
"""

from __future__ import annotations

import json
import sqlite3

from .coach import CoachError
from .garmin_import import GarminPayloadError
from .nutrition import NutritionError
from .store import StoreError, db_status


def call(function, **kwargs) -> dict:
    """Run an operation; return `{"ok": True, **result}` or `{"ok": False, "error": ...}`."""
    try:
        result = function(**kwargs)
    except json.JSONDecodeError as exc:
        # A ValueError subclass, so the clause below would render corrupted
        # stored JSON — a spec_json this server wrote and can no longer read —
        # as an ordinary refusal. It is not one: nothing the caller passed is
        # wrong, and the database needs looking at.
        return {
            "ok": False,
            "error": f"stored JSON in the coaching database could not be parsed: {exc}",
            "database": db_status(),
            "hint": "Restore from an export_data backup, or repair the row by hand.",
        }
    except (
        CoachError,
        NutritionError,
        StoreError,
        GarminPayloadError,
        ValueError,
        OverflowError,
    ) as exc:
        # OverflowError is an ArithmeticError, not a ValueError, so it needs
        # its own name here rather than riding along with ValueError. Defense
        # in depth: `get_form`'s own date-minus-date arithmetic cannot
        # overflow any more (it is clamped before subtracting), but this is
        # the backstop for the next date arithmetic that gets that order
        # wrong, in this tool or another one — a refusal here, not a crash
        # across the MCP boundary with no structure a caller can act on.
        return {"ok": False, "error": str(exc)}
    except sqlite3.Error as exc:
        # A database that cannot be read is the caller's problem to act on —
        # usually a CLAUDE_CYCLING_DB pointing somewhere unexpected. Thrown
        # across the tool boundary it arrives as an unstructured error with no
        # indication of which database it was talking about.
        return {
            "ok": False,
            "error": f"the coaching database could not be used: {exc}",
            "database": db_status(),
        }
    if "ok" in result:
        # Every refusal is raised, so nothing should be setting this itself. A
        # function that returned {"ok": False} used to work only because the
        # spread below happened to come last — reorder that line and a failure
        # is reported as a success.
        raise RuntimeError(f"{function.__name__} returned its own 'ok' key; it should raise")
    return {"ok": True, **result}
