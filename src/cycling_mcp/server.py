"""MCP server: author a cycling workout once, render it for both platforms.

Three layers. The renderers and verifiers are pure and deterministic — a spec
in, a file or a comparison out, nothing stored. The coach layer above them keeps
the athlete's file in a local SQLite database: profile, dated FTP/weight/HR
history, objectives, imported activities, planned sessions, and the load
arithmetic over all of it. The nutrition layer sits beside the coach layer in
the same database: the ingredient base, standard meals, the food log, and
targets computed from the athlete's profile *and* that date's training.

Neither layer makes a network call or holds a credential. Activities reach this
server because the model fetched them from the Garmin MCP and passed them in;
uploads leave it the same way, through the bundled skills, with a human in the
loop — see `.claude/skills/garmin-upload`, `mywhoosh-upload`, `coaching` and `nutrition`.

Filesystem access is limited to the coaching database and to explicit `out_path`
writes. `server_info` reports where that database is.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

try:  # mcp SDK 2.x
    from mcp.server import MCPServer as _Server
except ImportError:  # mcp SDK 1.x, where the same class is called FastMCP
    from mcp.server.fastmcp import FastMCP as _Server

from . import __version__, coach, nutrition
from .coach import CoachError
from .garmin_import import GarminPayloadError
from .metrics import compute_metrics, describe
from .nutrition import NutritionError
from .render_garmin import render_garmin as _render_garmin
from .render_zwo import render_zwo as _render_zwo
from .render_zwo import zwo_filename
from .skills import Skill, _skills_dir, build_skill_message, load_skills
from .spec import FTP_SOURCES, SpecError, load_spec
from .spec import validate_spec as _validate_spec
from .store import StoreError, db_status
from .verify import (
    compare_library_entry,
    compare_mywhoosh_import,
    compare_upload,
    diff_payloads,
    payload_digest,
    shape_problem,
    total_step_seconds,
    ui_checklist,
)


def _build_server():
    """Construct the server, advertising the package version in the handshake.

    The version is the contract an MCP client sees, so it belongs in
    `serverInfo`. Older SDKs do not accept a `version` argument, and passing an
    unknown keyword there would take the server down entirely — so fall back to
    an unversioned handshake rather than failing to start.
    """
    try:
        return _Server("claude-cycling-mcp", version=__version__)
    except TypeError:
        return _Server("claude-cycling-mcp")


app = _build_server()

SPEC_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["name", "ftp", "blocks"],
    "properties": {
        "name": {"type": "string", "description": "Workout title, used on both platforms."},
        "ftp": {
            "type": "number",
            "description": (
                "Functional threshold power in watts. Always required: .zwo stores power "
                "as a fraction of FTP, so it is needed even when blocks are written in watts. "
                "Source it from Garmin's get_cycling_ftp, but check the is_stale flag and "
                "confirm with the athlete rather than trusting a stale profile value."
            ),
        },
        "author": {"type": "string"},
        "description": {"type": "string"},
        "filename": {
            "type": "string",
            "description": (
                "Optional filename stem for the .zwo. MyWhoosh takes the workout's library "
                "name from the uploaded filename, NOT from the <name> tag, so this is what "
                "the athlete sees in their library. Defaults to a slug of 'name'."
            ),
        },
        "garmin_target_band_pct": {
            "type": "number",
            "description": (
                "Half-width of the watt band placed around a scalar power target when "
                "rendering for Garmin, which needs ranges. It is a percentage OF THE "
                "RESOLVED TARGET, not of FTP: at 2.0, a 293 W target becomes 287-299 W "
                "(+/-5.9 W) while a 128 W target becomes 125-131 W (+/-2.6 W). Ignored "
                "where the spec already gives an explicit [low, high]. Omit it and the "
                "width is chosen by role: "
                "2% for interval and rest, 5% for recovery, warmup and cooldown — because "
                "2% of a 140 W easy spin is a 6 W window that alarms continuously, while "
                "2% of a 250 W interval is right. Setting it applies that one number "
                "everywhere."
            ),
        },
        "ftp_source": {
            "enum": list(FTP_SOURCES),
            "description": (
                "Optional. Where the FTP came from. A workout is a set of raw watts once "
                "it is on the head unit, and a .zwo stores only fractions, so neither "
                "file records which number produced it. Recorded in the describe_spec "
                "header and in the .zwo description."
            ),
        },
        "ftp_date": {
            "type": "string",
            "description": "Optional. When that FTP was established, e.g. '2026-08-19'.",
        },
        "blocks": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/block"}},
    },
    "$defs": {
        "duration": {
            "description": 'Whole seconds (600) or a clock string ("10:00", "1:05:00").',
            "oneOf": [{"type": "integer", "minimum": 1}, {"type": "string"}],
        },
        "power": {
            "description": "A single number, or [low, high] for an explicit range.",
            "oneOf": [
                {"type": "number"},
                {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
            ],
        },
        "block": {
            "type": "object",
            # A repeat has no duration of its own — it is the sum of its
            # contents — so requiring one of every block told an author to add
            # a key the server then reported as a probable typo. Branch on the
            # type rather than requiring the union of both shapes.
            "required": ["type"],
            "allOf": [
                {
                    "if": {"properties": {"type": {"const": "repeat"}}},
                    "then": {
                        "required": ["count", "blocks"],
                        "not": {"required": ["duration"]},
                    },
                    "else": {"required": ["duration"]},
                }
            ],
            "properties": {
                "type": {"enum": ["steady", "ramp", "free", "repeat"]},
                "duration": {"$ref": "#/$defs/duration"},
                "power_pct": {
                    "$ref": "#/$defs/power",
                    "description": "steady only. Percent of FTP (91 = 91%). Exclusive with power_w.",
                },
                "power_w": {
                    "$ref": "#/$defs/power",
                    "description": "steady only. Absolute watts. Exclusive with power_pct.",
                },
                "from_pct": {"type": "number", "description": "ramp only. Start, percent of FTP."},
                "to_pct": {"type": "number", "description": "ramp only. End, percent of FTP."},
                "from_w": {"type": "number", "description": "ramp only. Start, watts."},
                "to_w": {"type": "number", "description": "ramp only. End, watts."},
                "ramp_steps": {
                    "type": "integer",
                    "minimum": 1,
                    "default": 1,
                    "description": (
                        "ramp only. Garmin has no ramp primitive; by default a ramp becomes "
                        "one step showing the whole from->to range. Set >1 to stair-step it "
                        "into that many discrete Garmin steps. Does not affect the .zwo."
                    ),
                },
                "count": {"type": "integer", "minimum": 1, "description": "repeat only."},
                "blocks": {
                    "type": "array",
                    "description": "repeat only. Cannot contain further repeats.",
                    "items": {"$ref": "#/$defs/block"},
                },
                "cadence": {
                    "$ref": "#/$defs/power",
                    "description": (
                        "Target rpm, single value or [low, high]. Garmin keeps the range as a "
                        "secondary target; .zwo carries one value, so a range becomes its midpoint."
                    ),
                },
                "message": {
                    "type": "string",
                    "description": (
                        "On-screen text. .zwo fires it ~10s into the block so resistance settles "
                        "first; Garmin carries it as the step description. Non-ASCII is folded "
                        "for MyWhoosh, which renders accents and curly quotes badly."
                    ),
                },
                "hr_note": {
                    "type": "string",
                    "description": (
                        "A heart-rate check figure, carried as a message on both platforms and "
                        "NEVER as a control target. Both platforms drive on power."
                    ),
                },
                "role": {
                    "enum": ["warmup", "interval", "recovery", "cooldown"],
                    "description": (
                        "Picks the Garmin step type; the .zwo ignores it. Inferred when absent: "
                        "first top-level block is warmup, last is cooldown, everything else is "
                        "interval."
                    ),
                },
            },
        },
    },
}

GARMIN_SCHEMA_NOTES = {
    "power_target": (
        "Power targets use workoutTargetTypeId 2 ('power.zone') with an absolute watt range "
        "in targetValueOne/targetValueTwo and no zoneNumber. This is deliberate and verified "
        "against the live API on 2026-08-12. Do NOT rewrite it to id 6 / 'power.between'."
    ),
    "why_not_id_6": (
        "The Garmin MCP's upload_workout docstring says cycling watt ranges take id 6. Against "
        "the live API that is wrong and fails silently: id 6 uploads without error and Garmin "
        "normalises it to 'pace.zone' on a cycling workout — a pace target, not a power one."
    ),
    "evidence": (
        "Garmin's own web UI writes a watt target as id 2 with raw watts (confirmed by reading "
        "the raw DTO of reference workout 1662651131, entered by hand as 200-220 W); an "
        "upload/fetch probe of both encodings; and a visual check in Garmin Connect showing "
        "watts, not percentages."
    ),
    "not_zone_numbers": (
        "Watt values are never read as zone numbers. Zones are 1-7, and the Garmin MCP only "
        "coerces targetValueOne to a zone when it is between 1 and 5."
    ),
    "percent_ftp": (
        "A %FTP target would be the same id-2 shape plus targetValueUnit "
        "{'unitId': 253, 'unitKey': 'percent'}. This renderer emits watts, so it sends no unit "
        "object at all — that absence is what makes the numbers watts."
    ),
    "repeat_groups": (
        "RepeatGroupDTO carries endCondition with the numeric conditionTypeId 7. Omitting the "
        "id makes the API silently corrupt the repeat count."
    ),
}

_AUTHORING_NOTES = """\
Design rules worth knowing before writing a spec:

- Power units are explicit. A steady block carries either power_pct or power_w,
  never both. Ramps use from_pct/to_pct or from_w/to_w. There is no magic
  guessing from magnitude.
- ftp is mandatory. .zwo is fraction-only, so watts cannot be rendered without it.
- Repeats are flattened in the .zwo (MyWhoosh's editor makes IntervalsT blocks
  indivisible) and emitted as a native RepeatGroupDTO for Garmin.
- Ramps always render as an explicit <Ramp PowerLow PowerHigh>, never <Warmup>
  or <Cooldown>, because cooldown ramp direction is ambiguous across
  implementations.
- hr_note is a check figure. It is never emitted as a heart-rate target.
- The .zwo filename, not the <name> tag, becomes the MyWhoosh library name.
"""


def _write(out_path: str, content: str) -> tuple[str | None, str | None]:
    """Write to the *server's* filesystem, or explain why it could not.

    A caller running in a container naturally reaches for a container path, and
    the OS error for one is unhelpful: `/home/claude` on macOS fails with
    ENOTSUP ("Operation not supported") from the autofs mount, which says
    nothing about whose filesystem this is. So name the machine in the error —
    an agent that knows the platform and home directory can retry correctly on
    the first attempt instead of guessing.
    """
    try:
        path = Path(out_path).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    except OSError as exc:
        return None, (
            f"Could not write {out_path!r}: {exc.strerror or exc}. out_path is "
            f"resolved on the machine running this MCP server (platform "
            f"{sys.platform}, home {Path.home()}), which may not be the "
            f"filesystem you are working in. Try a path under {Path.home()}."
        )
    return str(path), None


def _first_target_text(payload: dict) -> str | None:
    """The first watt range in a payload, for use as a worked example."""
    for line in ui_checklist(payload):
        _, _, tail = line.rpartition("· ")
        if tail.endswith(" W"):
            return tail
    return None


def _dump(payload: dict) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False)


@app.tool()
def validate_spec(spec: dict) -> str:
    """Check a workout spec and report every problem found.

    Catches the mistakes that actually bite: empty workouts, zero or negative
    durations, power that resolves outside a sane fraction of FTP (usually watts
    and percentages swapped), ramps whose endpoints are equal, both unit forms
    on one block, percentages with no FTP to resolve them against, and empty or
    nested repeats. Unknown keys are reported as warnings, which catches typos
    like "powr_w" that would otherwise be silently ignored.

    Returns valid/errors/warnings, plus a summary of the workout when it is valid.
    """
    workout, errors, warnings = _validate_spec(spec)
    result: dict[str, Any] = {
        "valid": workout is not None,
        "errors": errors,
        "warnings": warnings,
    }
    if workout is not None:
        result["summary"] = compute_metrics(workout).as_dict()
        result["summary"]["name"] = workout.name
        result["summary"]["ftp_w"] = workout.ftp
        result["summary"]["zwo_filename"] = zwo_filename(workout)
    return _dump(result)


@app.tool()
def describe_spec(spec: dict) -> str:
    """Render a workout spec as a human-readable block table for sanity-checking.

    Shows every block with its computed watts, duration and elapsed time, plus
    total duration, average and normalised power, estimated IF and TSS, and
    total work. Use this before rendering to confirm a session is what was
    intended — it is much easier to spot a wrong number here than in XML.
    """
    try:
        workout = load_spec(spec)
    except SpecError as exc:
        return "Spec is invalid, nothing to describe:\n" + "\n".join(f"  - {e}" for e in exc.errors)
    return describe(workout)


@app.tool()
def render_zwo(spec: dict, out_path: str | None = None) -> str:
    """Render a workout spec to a MyWhoosh-compatible .zwo file.

    Returns the XML and the filename to upload it under. That filename matters:
    MyWhoosh takes the workout's library name from the uploaded filename, not
    from the <name> tag inside the file. Set the spec's "filename" field to
    control it.

    Ramps are emitted as explicit <Ramp PowerLow PowerHigh> and repeats are
    flattened into individual blocks, both so the result stays unambiguous and
    editable inside MyWhoosh's editor.

    Pass out_path to also write the file to disk; the content is returned either
    way. Writing is the only filesystem access this server performs, and it
    happens on the machine running the server, which is not necessarily the
    filesystem the caller is working in — a failed write says which.

    "xml_js_literal" is the same XML as a ready-made JavaScript string literal.
    Use it rather than interpolating "xml" into a template literal: a backtick
    or a "${" in a workout name or message would otherwise break the script.

    A planned session stored by save_planned_workouts holds this same spec
    verbatim: pass its `spec` straight here, no translation. After a verified
    import, record it with update_planned_workout(status="pushed",
    pushed_to="mywhoosh") — otherwise nothing distinguishes a session that
    reached the trainer from one that was only written down.
    """
    try:
        workout = load_spec(spec)
    except SpecError as exc:
        return _dump({"ok": False, "errors": exc.errors})

    xml, warnings = _render_zwo(workout)
    result: dict[str, Any] = {
        "ok": True,
        "filename": zwo_filename(workout),
        "next_step": "Call get_skill('mywhoosh-upload') and follow it.",
        "xml": xml,
        # The MyWhoosh flow injects this XML into a page as JavaScript. A
        # backtick or a "${" in an athlete's workout name or message text
        # breaks a template literal and can inject, so ship a form that cannot:
        # a complete JS string literal, ready to drop in as-is.
        "xml_js_literal": json.dumps(xml),
        "warnings": workout.warnings + warnings,
        "summary": compute_metrics(workout).as_dict(),
    }
    if out_path:
        written, error = _write(out_path, xml)
        result["written_to"] = written
        if error:
            result["write_error"] = error
    return _dump(result)


@app.tool()
def render_garmin(spec: dict, out_path: str | None = None) -> str:
    """Render a workout spec to a Garmin Connect workout payload.

    The returned "payload" is ready to hand to the Garmin MCP's upload_workout
    tool UNCHANGED. Percentages in the spec are resolved to watts against the
    spec's FTP. Repeats become RepeatGroupDTO groups carrying a complete
    endCondition, including the numeric conditionTypeId that Garmin needs to
    avoid silently corrupting the repeat count.

    Read this before "correcting" the payload: power targets are emitted as
    workoutTargetTypeId 2 ("power.zone") carrying an absolute watt range in
    targetValueOne/targetValueTwo, with no zoneNumber. This contradicts the
    Garmin MCP's own upload_workout docstring, which says cycling watt ranges
    take id 6 / "power.between". Against the live API that guidance is wrong,
    and wrong silently: id 6 uploads without error and Garmin normalises it to
    "pace.zone" on a cycling workout — a pace target, not a power one.

    Id 2 with raw watts is byte-for-byte what Garmin's own web UI writes for a
    watt target, confirmed by reading the raw DTO of a workout built by hand in
    Garmin Connect, by an upload/fetch probe of both encodings, and by opening
    the result in Garmin Connect and seeing watts. Watt values are never read as
    zone numbers: zones are 1-7, and the Garmin MCP only coerces targetValueOne
    to a zone when it is between 1 and 5.

    So do not rewrite the targetType to id 6. Doing so is the one change that
    produces a workout which uploads cleanly and is wrong.

    This server does not upload. Use the bundled garmin-upload skill, which
    uploads and then verifies by fetching the workout back and comparing it
    against what was sent — call get_skill("garmin-upload") to read it.

    "payload_digest" is a digest of the payload as rendered. You will retype
    this payload into another tool's arguments, and a single wrong digit gives
    a workout that uploads cleanly and is wrong. Pass what you composed to
    check_garmin_payload with this digest BEFORE uploading.

    Pass out_path to also write the payload as JSON to disk. That path is
    resolved on the machine running this server; a failed write says so.

    A planned session stored by save_planned_workouts holds this same spec
    verbatim: pass its `spec` straight here, no translation. Check
    get_week for a `stale_ftp` flag first — a session written against an FTP
    that has since moved renders watts for the athlete they used to be. After a
    verified upload, record it with update_planned_workout(status="pushed",
    pushed_to="garmin").
    """
    try:
        workout = load_spec(spec)
    except SpecError as exc:
        return _dump({"ok": False, "errors": exc.errors})

    payload, warnings = _render_garmin(workout)
    result: dict[str, Any] = {
        "ok": True,
        "payload": payload,
        # Read at the moment of composing the upload call, which the docstring
        # may not be. A model that never found the skill improvises the upload
        # and skips verification entirely — reported 2026-08-19, where the
        # skill only surfaced on a second, lucky tool search.
        "next_step": (
            "Call get_skill('garmin-upload') and follow it. Before uploading, pass the "
            "payload you composed to check_garmin_payload with BOTH payload_digest and "
            "spec — the spec diff names the field that moved, the digest only says one "
            "did."
        ),
        "payload_digest": payload_digest(payload),
        # Returned here, not only from check_garmin_payload, because this is
        # the manual-verification fallback for when the Garmin read is
        # unavailable — and a fallback that requires another call to this
        # server is no fallback when this server is the thing that stopped
        # answering. Reported after two 4-minute timeouts, 2026-08-20.
        "ui_checklist": ui_checklist(payload),
        # The curated read drops targetValueUnit, so no round-trip can prove a
        # target was stored as watts rather than %FTP. That leaves a visual
        # check as the only evidence — which needs a concrete criterion, not
        # "open it once and see if it looks right".
        "expected_display": (
            "Every power target should read in watts on the head unit, e.g. "
            + (
                f"'{_first_target_text(payload)}'. "
                if _first_target_text(payload)
                else "'245-255 W'. "
            )
            + "If any reads as a percentage or as a zone number instead, targetValueUnit "
            "was added somewhere and the workout is scaled to the wrong athlete."
        ),
        "warnings": workout.warnings + warnings,
        "summary": compute_metrics(workout).as_dict(),
        # Travels with the payload so a client reading it later does not
        # "fix" the target type back into the silently-broken form.
        "schema_notes": GARMIN_SCHEMA_NOTES,
    }
    if out_path:
        written, error = _write(out_path, _dump(payload))
        result["written_to"] = written
        if error:
            result["write_error"] = error
        else:
            # A digest beside the file answers, in a later session with none of
            # this context, whether the JSON on disk is still the JSON that was
            # rendered. Without it a re-upload months later is an act of faith.
            sidecar, sidecar_error = _write(f"{out_path}.sha256", result["payload_digest"] + "\n")
            if sidecar:
                result["digest_written_to"] = sidecar
            else:
                result["write_error"] = sidecar_error
            checklist, _ = _write(f"{out_path}.checklist.txt", "\n".join(result["ui_checklist"]))
            if checklist:
                result["checklist_written_to"] = checklist
    return _dump(result)


@app.tool()
def check_garmin_payload(
    payload: dict, expected_digest: str | None = None, spec: dict | None = None
) -> str:
    """Check a payload you composed against the one the renderer produced.

    Call this BEFORE upload_workout, every time. render_garmin returns the
    payload as text into your context, and upload_workout takes an object you
    compose — so "hand it over unchanged" really means retyping ~90 lines of
    nested JSON. A single wrong digit in targetValueOne produces a workout that
    uploads without error, passes verify_garmin_upload (which compares Garmin
    against what you *sent*, not against what was rendered), and is wrong.

    Pass the payload you are about to upload and the "payload_digest" from
    render_garmin. A mismatch means what you composed is not what was rendered:
    re-copy it rather than hunting for the difference.

    Also returns ui_checklist — what each step should read in the Garmin UI.
    That is the fallback verification when get_workout_by_id is unavailable.

    Pass `spec` as well, or instead, to get a field-by-field diff: the spec is
    re-rendered here and compared against the payload you supply. That answers
    the question directly — was this payload altered after rendering? — and
    names the step and field, rather than only saying that something differs.

    Pure comparison, no network access.

    When the payload came from a stored planned session, this is also the step
    that catches a spec edited in the database but not re-rendered: pass the
    stored `spec` and the diff names the field.
    """
    actual = payload_digest(payload)
    step_seconds = total_step_seconds(payload)
    result: dict[str, Any] = {
        "digest": actual,
        "step_seconds": step_seconds,
        "ui_checklist": ui_checklist(payload),
    }
    if step_seconds is None:
        result["could_not_check"] = [
            "step_seconds: a step has no duration or a repeat no iteration count, so "
            "the total is unknown rather than zero. A repeat missing "
            "numberOfIterations is what a dropped conditionTypeId 7 leaves behind — "
            "fix the payload before uploading."
        ]

    if spec is not None:
        try:
            expected, _ = _render_garmin(load_spec(spec))
        except SpecError as exc:
            result["spec_errors"] = exc.errors
        else:
            differences = diff_payloads(expected, payload)
            result["matches_spec"] = not differences
            result["differences_from_spec"] = differences
            if differences:
                result["problem"] = (
                    "The payload you composed is not what this spec renders to. Do not "
                    "upload it — re-copy the payload from render_garmin."
                )
    if expected_digest is None:
        result["digest_checked"] = False
        if spec is None:
            # Neither reference given, so nothing was actually checked. Say so
            # rather than returning a bare digest that reads like a pass.
            result["warning"] = (
                "Nothing was compared: pass expected_digest (from render_garmin) or spec "
                "to check this payload against what the renderer produces."
            )
        return _dump(result)

    result["digest_checked"] = True
    result["matches_rendered"] = actual == expected_digest.strip()
    if not result["matches_rendered"]:
        result["problem"] = (
            f"This payload digests to {actual}, but render_garmin issued "
            f"{expected_digest.strip()}. What you composed is not what was "
            "rendered. Do not upload it — copy the payload from render_garmin again. "
            "(If the payload is right and the digest was mistyped, re-render and compare.)"
        )
    return _dump(result)


@app.tool()
def verify_garmin_upload(payload: dict, fetched: dict, expected_digest: str | None = None) -> str:
    """Check that Garmin stored the workout that was actually sent.

    Pass the payload given to upload_workout, and the response from
    get_workout_by_id for the workout it created. Returns the list of
    differences; an empty list means Garmin kept what was sent.

    This compares against the sent payload, not against an assumed read shape —
    the difference matters, because get_workout_by_id returns a lossy
    projection that will happily agree with a wrong-units payload. It also
    catches a repeat count silently corrupted by a missing conditionTypeId.

    Pass expected_digest (render_garmin's "payload_digest") to also check that
    what you sent is what was rendered. Without it this proves only that Garmin
    kept what it was given — which a payload mistyped on its way out of your
    context would also pass.

    Two things it cannot prove: whether a power target was stored as watts or
    as %FTP (the curated read drops the targetValueUnit field that distinguishes
    them), and whether the workout displays correctly on a head unit. Confirm
    those by opening the workout in Garmin Connect once.

    Pure comparison, no network access.
    """
    # Refuse a misused comparison rather than diffing two different shapes.
    # Failing open here is worse than not checking at all: the skill's response
    # to a mismatch is to delete the workout.
    misuse = shape_problem(payload, fetched)
    if misuse:
        return _dump({"ok": False, "error": "shape_mismatch", "detail": misuse})

    problems = compare_upload(payload, fetched)
    sent_step_seconds = total_step_seconds(payload)
    result: dict[str, Any] = {
        "ok": True,
        "match": not problems,
        "differences": problems,
        "sent_step_seconds": sent_step_seconds,
        "note": (
            "Garmin's estimated_duration_seconds follows its own rules and can "
            "disagree with the sum of the steps; it is not used for this check."
        ),
    }
    if sent_step_seconds is None:
        result["could_not_check"] = [
            "sent_step_seconds: a step in the sent payload has no duration or a repeat "
            "no iteration count, so its total is unknown rather than zero — and a "
            "fetched workout with the same null would compare equal without being "
            "right. A repeat missing numberOfIterations is what a dropped "
            "conditionTypeId 7 leaves behind."
        ]
    if expected_digest is not None:
        # This check is upstream of the round-trip: it asks whether the payload
        # that was sent is the payload that was rendered. A match here plus a
        # match above is the only combination that means end-to-end correct.
        result["matches_rendered"] = payload_digest(payload) == expected_digest.strip()
        if not result["matches_rendered"]:
            result["match"] = False
            result["differences"] = [
                *result["differences"],
                "The payload sent is not the payload render_garmin produced — it was "
                "altered or mistyped between rendering and upload. Garmin storing it "
                "faithfully does not make it right.",
            ]
    return _dump(result)


@app.tool()
def verify_mywhoosh_import(
    spec: dict,
    workout_time: str,
    training_load: float | str | None = None,
    before_workout_time: str | None = None,
    before_training_load: float | str | None = None,
) -> str:
    """Check a MyWhoosh builder header against the session that was rendered.

    Call this after importing a .zwo and before clicking EXPORT TO MYWHOOSH.
    MyWhoosh has no API to read a workout back, so its header is the only
    evidence the import took — and export spends an irreversible slot credit,
    which is too much to hang on eyeballing two numbers.

    Pass the header's `Workout Time` (as shown, e.g. "68:00") and
    `Training Load`. Pass the pre-import values as before_* too: they are what
    distinguishes a real import from a silent no-op, because "Create New"
    routinely opens an editor already holding a previous workout. Without them
    a header that matches the session might just be what was already loaded.

    Returns safe_to_export plus the individual checks. Pure comparison, no
    network and no browser access — it compares numbers you scraped.
    """
    try:
        workout = load_spec(spec)
    except SpecError as exc:
        return _dump({"ok": False, "errors": exc.errors})

    metrics = compute_metrics(workout)
    before = None
    if before_workout_time is not None or before_training_load is not None:
        before = {"workout_time": before_workout_time, "training_load": before_training_load}

    result = compare_mywhoosh_import(
        expected_seconds=metrics.total_seconds,
        expected_tss=metrics.tss,
        workout_time=workout_time,
        training_load=training_load,
        before=before,
    )
    result["expected"] = {
        "duration": metrics.as_dict()["total_duration"],
        "tss": round(metrics.tss, 1),
        "intensity_factor": round(metrics.intensity_factor, 3),
    }
    return _dump(result)


@app.tool()
def verify_mywhoosh_library_entry(
    spec: dict,
    name: str,
    duration: str,
    tss: float | str | None = None,
    intensity_factor: float | str | None = None,
) -> str:
    """Check a MyWhoosh library card against the session that was exported.

    Call this after EXPORT TO MYWHOOSH, with what the card in My Workouts
    shows. The credit is already spent by then, so this prevents nothing — it
    establishes whether the spend produced the right workout, which is the
    question the redirect alone cannot answer.

    Accepts the card's own formats: "1h 18m" as readily as "78:00". Names are
    compared with multiplication signs folded, because MyWhoosh renders an
    uploaded "Tempo-3x14" as "Tempo-3×14" on the card while the editor header
    shows the ASCII form.

    Pure comparison, no network and no browser access.
    """
    try:
        workout = load_spec(spec)
    except SpecError as exc:
        return _dump({"ok": False, "errors": exc.errors})

    metrics = compute_metrics(workout)
    result = compare_library_entry(
        expected_name=zwo_filename(workout).removesuffix(".zwo"),
        expected_seconds=metrics.total_seconds,
        expected_tss=metrics.tss,
        expected_if=metrics.intensity_factor,
        name=name,
        duration=duration,
        tss=tss,
        intensity_factor=intensity_factor,
    )
    result["expected"] = {
        "name": zwo_filename(workout).removesuffix(".zwo"),
        "duration": metrics.as_dict()["total_duration"],
        "tss": round(metrics.tss, 1),
        "intensity_factor": round(metrics.intensity_factor, 3),
    }
    return _dump(result)


@app.tool()
def server_info() -> str:
    """Identify this server: version, where it is loaded from, what it serves.

    Call it when reporting a problem with this server, or when you want to know
    whether the build you are talking to is the one you expect. A tool surface
    is a build fingerprint — a tool that exists in one release and not another
    dates a session precisely — but only if you can see it alongside a version.

    It answers instantly, so a reply is proof the server is alive and a
    non-reply is not about this server being slow: no tool here has ever taken
    more than a few milliseconds. It is very nearly side-effect free — it stats
    the coaching database and, if one is there, opens it read-only to read the
    schema version. It never creates it.

    "database" reports the coaching store: its path, whether it exists yet, and
    its schema version. Reading it does not create it — a tool whose job is to
    describe the world must not change it, or "exists: true" would only ever
    mean "you asked". A null schema_version on a file that exists means the
    file is there but unreadable, which is worth investigating before writing
    to it.
    """
    skills = load_skills()
    return _dump(
        {
            "name": "claude-cycling-mcp",
            "version": __version__,
            "package_path": str(Path(__file__).resolve().parent),
            "python": sys.version.split()[0],
            "skills": [skill.name for skill in skills],
            "skills_dir": str(_skills_dir()),
            "uploads": False,
            "database": db_status(),
            "note": (
                "No network, no credentials, no uploads; filesystem access is limited to "
                "this server's own database and to explicit out_path writes."
            ),
        }
    )


@app.tool()
def get_skill(name: str | None = None) -> str:
    """Fetch a bundled procedure by name: the upload flows, coaching, or nutrition.

    Read `garmin-upload` or `mywhoosh-upload` before uploading, scheduling or
    exporting a rendered cycling workout — a .zwo to MyWhoosh, or a Garmin
    Connect payload to a watch or head unit. They cover FTP sourcing, the
    upload call, verifying the stored result, and the traps that fail silently.

    Read `coaching` when the athlete is talking about their training rather
    than about one workout file: what to do this week, a session they missed, a
    race they are building toward. It covers the onboarding interview, the
    weekly loop, and the adaptation rules.

    Read `nutrition` when they are talking about food or weight: what they ate,
    where the day stands, whether something fits, a meal idea, a restaurant, or
    fuelling around a race. It covers seeding the food base, the daily logging
    loop, and why a big session is not a deficit day.

    Call this whenever you are asked to follow, use, or run one of this
    server's skills by name — for example "use the mywhoosh-upload skill" — or
    when you are asked to put a workout onto MyWhoosh or Garmin Connect and want
    the procedure rather than improvising one. If you have rendered a workout
    and are about to send it somewhere, you want this first.

    Omit `name` to list what is available. Pass a name to get that skill's full
    instructions, which you should then follow step by step.

    Why this exists: the same procedures ship as `.claude/skills` (which only
    Claude Code reads) and as MCP prompts (which a human must pick from a menu).
    Neither route lets a model retrieve a procedure it has just been asked for,
    which is what this tool is for.

    The upload skills stop and ask before doing anything irreversible — a
    MyWhoosh export spends a finite slot credit — `coaching` proposes a week
    rather than pushing it, and `nutrition` proposes targets rather than
    filing them. Follow them as written rather than summarising
    them.
    """
    skills = load_skills()
    if not skills:
        return _dump({"ok": False, "error": "no bundled skills found in this install"})

    if name is None:
        return _dump(
            {
                "ok": True,
                "skills": [{"name": s.name, "description": s.description} for s in skills],
                "hint": "Call get_skill(name=...) to get the full procedure.",
            }
        )

    wanted = name.strip().lower()
    for skill in skills:
        if skill.name.lower() == wanted:
            return _dump(
                {
                    "ok": True,
                    "name": skill.name,
                    "description": skill.description,
                    "instructions": skill.body,
                    "note": (
                        "Follow these steps as written. They stop for confirmation before any "
                        "irreversible or credit-spending action."
                    ),
                }
            )

    return _dump(
        {
            "ok": False,
            "error": f"no bundled skill named {name!r}",
            "available": [s.name for s in skills],
        }
    )


@app.tool()
def spec_schema() -> str:
    """Return the workout spec's JSON schema plus the notes needed to author one.

    Call this before writing a spec by hand if the format is not already known.
    """
    return _dump({"schema": SPEC_SCHEMA, "authoring_notes": _AUTHORING_NOTES})


# --------------------------------------------------------------------------
# the coach layer
#
# These read and write the athlete's local database. Everything above this
# point is pure; everything below stores state. Still no network and no
# credentials — Claude fetches from the Garmin MCP and passes the result here.
# --------------------------------------------------------------------------


def _coach(function, **kwargs) -> str:
    """Run a coach operation, turning a refusal into a readable result.

    A refusal here is an answer, not a crash: "that FTP is outside the range I
    will store" is something the caller acts on, and an exception thrown across
    the tool boundary arrives as an error string with no structure.
    """
    try:
        result = function(**kwargs)
    except json.JSONDecodeError as exc:
        # A ValueError subclass, so the clause below would render corrupted
        # stored JSON — a spec_json this server wrote and can no longer read —
        # as an ordinary refusal. It is not one: nothing the caller passed is
        # wrong, and the database needs looking at.
        return _dump(
            {
                "ok": False,
                "error": f"stored JSON in the coaching database could not be parsed: {exc}",
                "database": db_status(),
                "hint": "Restore from an export_data backup, or repair the row by hand.",
            }
        )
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
        return _dump({"ok": False, "error": str(exc)})
    except sqlite3.Error as exc:
        # A database that cannot be read is the caller's problem to act on —
        # usually a CLAUDE_CYCLING_DB pointing somewhere unexpected. Thrown
        # across the tool boundary it arrives as an unstructured error with no
        # indication of which database it was talking about.
        return _dump(
            {
                "ok": False,
                "error": f"the coaching database could not be used: {exc}",
                "database": db_status(),
            }
        )
    if "ok" in result:
        # Every refusal is raised, so nothing should be setting this itself. A
        # function that returned {"ok": False} used to work only because the
        # spread below happened to come last — reorder that line and a failure
        # is reported as a success.
        raise RuntimeError(f"{function.__name__} returned its own 'ok' key; it should raise")
    return _dump({"ok": True, **result})


def _nutrition(function, **kwargs) -> str:
    """Run a nutrition operation. Same contract as `_coach`, same reasons.

    Separate only because the two modules raise different refusal types; a
    refusal here — an unresolvable ingredient name, a target under BMR — is an
    answer the caller acts on, not a crash.
    """
    return _coach(function, **kwargs)


@app.tool()
def get_profile() -> str:
    """Read the athlete's file: who they are, current FTP/weight/HR, and what is missing.

    Call this first, every time, before writing a plan or a target. It answers
    the two questions everything downstream depends on — what is the FTP, and
    when was it set — and it is cheap.

    The `gaps` list names every field with nothing on file, each with what it
    is needed for. On a fresh database that list is the whole profile, which is
    the signal to start an onboarding conversation rather than to report an
    error. Ask about the gaps a few at a time, in the athlete's own terms, and
    store answers as they arrive with update_profile / log_ftp / log_weight /
    log_hr. Do not read the list out as a form.

    Creates the database on first call. See server_info for where it lives.
    """
    return _coach(coach.get_profile)


@app.tool()
def update_profile(
    display_name: str | None = None,
    height_cm: float | None = None,
    birth_year: int | None = None,
    gender: str | None = None,
    availability: str | None = None,
    equipment: str | None = None,
    constraints: str | None = None,
    # str | list[str], because pydantic will not coerce a scalar to a list:
    # the coach layer takes a bare field name and a str-only schema would
    # have refused that spelling before any code ran, exactly as the
    # str-only garmin_activity_id did. Same fix, same reason.
    clear: str | list[str] | None = None,
) -> str:
    """Set athlete fields. Anything omitted is left as it was.

    The three free-text fields carry most of the weight, so record what was
    actually said rather than a tidied summary:

    - `availability` — sessions per week, which days, which day the long ride
      can go on, how long an evening session can run.
    - `equipment` — trainer and which app, whether there is a power meter
      outdoors, HR strap or wrist. Whether power exists outdoors decides
      whether outdoor sessions can carry watt targets at all.
    - `constraints` — injuries, travel, shift work, anything the plan has to
      route around.

    `gender` ("male", "female", "other") is asked for by the nutrition layer
    alone: Mifflin-St Jeor's male and female constants differ by 166 kcal/day,
    which is more than a meal, so it is not something to assume. It has no
    effect on any training number.

    Empty text is ignored, never stored: passing `constraints=""` leaves the
    stored constraint exactly as it was. To retire one that has stopped being
    true — the collarbone healed — pass `clear=["constraints"]`, which empties
    it and reports `cleared_fields`. Do **not** write "none" instead: that is a
    constraint string, and every plan afterwards routes around it.

    Returns the stored row. FTP, weight and HR are not here: they are dated
    history, not profile fields — use log_ftp / log_weight / log_hr.
    """
    return _coach(
        coach.update_profile,
        display_name=display_name,
        height_cm=height_cm,
        birth_year=birth_year,
        gender=gender,
        availability=availability,
        equipment=equipment,
        constraints=constraints,
        clear=clear,
    )


@app.tool()
def log_ftp(
    value_watts: float | None = None,
    twenty_min_watts: float | None = None,
    effective_date: str | None = None,
    method: str | None = None,
    note: str | None = None,
) -> str:
    """Record a dated FTP. Give the FTP itself, or a 20-minute test to convert.

    Pass `twenty_min_watts` and the server applies the 0.95 convention and
    records the method and the arithmetic, so nobody later has to guess whether
    a stored number was already scaled. Pass `value_watts` for an FTP the
    athlete states, a ramp-test result, or a Garmin profile figure — and set
    `method` accordingly ("stated", "ramp_test", "garmin_profile", ...), because
    those are not equally trustworthy and only the method records which is which.

    **FTP is dated on purpose.** Every training-load number for a ride is
    computed against the FTP in effect *on that ride's date*, not today's. A
    single overwritten value silently rescales the athlete's whole history: the
    same watts against a bigger FTP is a smaller IF, so a block of training
    shrinks the moment they test better.

    `effective_date` defaults to today. When logging a test, date it to the test
    — not to when it was mentioned — or every ride in between is scored wrong.

    Returns the stored row and the new power zones. When the value has changed,
    it also says so: any planned session written in watts against the old FTP
    now prescribes a different percentage and must be re-rendered before it is
    pushed.
    """
    return _coach(
        coach.log_ftp,
        value_watts=value_watts,
        twenty_min_watts=twenty_min_watts,
        effective_date=effective_date,
        method=method,
        note=note,
    )


@app.tool()
def log_weight(value_kg: float, effective_date: str | None = None, note: str | None = None) -> str:
    """Record a dated weight in kilograms. Returns W/kg against the FTP of that date.

    Kilograms, always, and convert before calling rather than after. The range
    check **cannot** catch a pounds figure: 160 lb is 73 kg, and 160 kg is a
    real weight for someone, so both readings are inside any range wide enough
    to be usable. A heavy value comes back with a query attached; everything
    below it is taken at face value, and every W/kg from a pounds figure is out
    by a factor of 2.2.
    """
    return _coach(coach.log_weight, value_kg=value_kg, effective_date=effective_date, note=note)


@app.tool()
def log_hr(
    threshold_hr: int | None = None,
    max_hr: int | None = None,
    resting_hr: int | None = None,
    effective_date: str | None = None,
    method: str | None = None,
    note: str | None = None,
) -> str:
    """Record dated heart-rate figures: threshold, maximum, resting. Any subset.

    Threshold HR (LTHR) is the one that matters — every HR zone is a fraction
    of it, and it is what a no-power ride's training load is computed against.
    With only a maximum on file the server estimates threshold at 92% of it and
    says so; that estimate is wide enough that a measured figure is worth
    asking for.

    Do not pass an age-predicted maximum (220 minus age) as `max_hr` without
    saying so in `method`. It is wrong by ten beats either way for most people,
    and it propagates into every zone boundary.
    """
    return _coach(
        coach.log_hr,
        threshold_hr=threshold_hr,
        max_hr=max_hr,
        resting_hr=resting_hr,
        effective_date=effective_date,
        method=method,
        note=note,
    )


@app.tool()
def get_zones(as_of: str | None = None) -> str:
    """Power and HR zones from the figures in effect on a date. Defaults to today.

    Six power zones on the classic %FTP boundaries (55/75/90/105/120), plus
    sweet spot quoted separately at 88-94% because it straddles two of them.
    HR zones are the Friel table as fractions of threshold HR — they are not
    the power zones in another unit, and they do not line up effort for effort,
    because heart rate lags.

    Pass `as_of` with a ride's date to see the zones that ride was actually
    performed against. After an FTP change those are not today's zones, and
    reading an old ride against today's table makes it look easier than it was.

    Call this before quoting any target in watts, and again after any log_ftp.
    """
    return _coach(coach.get_zones, as_of=as_of)


@app.tool()
def add_event(
    name: str,
    event_date: str,
    distance_km: float | None = None,
    elevation_m: float | None = None,
    priority: str | None = None,
    status: str | None = None,
    note: str | None = None,
) -> str:
    """Record a race or objective — the thing the training is for.

    An event is not a planned workout: a workout fills a week, an event is what
    the weeks point at. The next priority-A event is the anchor a plan is built
    backwards from, so store it before writing any block of training.

    `priority` is A (the objective), B (raced, but trained through) or C (a hard
    day out). Distance and elevation are what make a session event-specific —
    2400 m of climbing over 148 km is a different event from a flat 148 km, and
    the plan should differ.

    Record **past** races too. Their debriefs, stored by record_race_result, are
    the most specific information available when planning for the same event
    again.
    """
    return _coach(
        coach.add_event,
        name=name,
        event_date=event_date,
        distance_km=distance_km,
        elevation_m=elevation_m,
        priority=priority,
        status=status,
        note=note,
    )


@app.tool()
def update_event(
    event_id: int,
    name: str | None = None,
    event_date: str | None = None,
    distance_km: float | None = None,
    elevation_m: float | None = None,
    priority: str | None = None,
    status: str | None = None,
    note: str | None = None,
    clear: str | list[str] | None = None,
) -> str:
    """Change an event's details: a moved date, a corrected profile, a dropped priority.

    Statuses are `upcoming`, `completed`, `abandoned` (started, did not finish)
    and `dns` (did not start). Use record_race_result rather than this to close
    out a race that was ridden — it links the activity and stores the debrief,
    which this deliberately will not touch.

    A blank `note` is ignored rather than stored; `clear=["note"]` empties it.
    The name is not clearable — an event without one is not a record.
    """
    return _coach(
        coach.update_event,
        event_id=event_id,
        name=name,
        event_date=event_date,
        distance_km=distance_km,
        elevation_m=elevation_m,
        priority=priority,
        status=status,
        note=note,
        clear=clear,
    )


@app.tool()
def list_events(when: str = "all", status: str | None = None, today: str | None = None) -> str:
    """Every stored objective, with the next A-event and how far away it is.

    `when` is "all", "upcoming" or "past". `next_a_event` and
    `weeks_to_next_a_event` are the periodisation anchor: how many weeks remain
    decides whether this is base, build or taper, and a null there means there
    is nothing to build toward — ask.

    Past events carry their `debrief`. Read those before planning for the same
    race again; an athlete's own account of where they cracked last year beats
    any general principle about pacing.

    `today` defaults to the server's date; pass the athlete's when they differ.
    """
    return _coach(coach.list_events, when=when, status=status, today=today)


@app.tool()
def record_race_result(
    event_id: int,
    activity_id: int | None = None,
    # str | int, because Garmin's activityId is a JSON number and pydantic does
    # not coerce one to a string: a str-only schema rejected the call before any
    # code here ran. Same for finish_time, whose docstring promises seconds.
    garmin_activity_id: str | int | None = None,
    finish_time: str | float | None = None,
    debrief: str | None = None,
    status: str | None = None,
    force: bool = False,
    clear: str | list[str] | None = None,
) -> str:
    """Close out a race: link the ride, store the time, write the debrief.

    Refuses to link an activity whose date is not the event's date unless
    `force` — the realistic mistake is linking the Sunday spin after a Saturday
    race, which then makes the A-event look like an easy hour.

    Linking changes what get_week reports: a race-day ride tied to an event
    stops being flagged as unplanned training. It still counts in full toward
    load and CTL — the athlete's body did not know it was a race.

    Omit `status` and an event still marked `upcoming` becomes `completed` —
    but only when the call actually carries a result, so a bare call changes
    nothing at all. One already marked `abandoned` or `dns` **keeps that**:
    adding a debrief months later must not quietly rewrite a race the athlete
    did not finish into one they did. Pass `status` explicitly to change it.

    An empty `debrief` is not an erase instruction. Blank text never overwrites
    what is stored — pass the corrected text instead — and the response names
    any field that was ignored for that reason. Erasing is explicit:
    `clear=["debrief", "finish_time", "linked_activity_id"]` are the three
    parts of a result (`finish_time_s`, the storage column, is still accepted
    as an alias), and retracting one filed against the wrong race means
    all three — a cleared debrief alone leaves a finish time on the
    again-upcoming event and a ride get_week still reads as that race's.
    Clearing is not a result, so it never completes an upcoming event. A full
    retraction of all three reverts `status` back to `upcoming` on its own —
    named in `status_reverted_note` — but only when a result completed the
    event and nothing has written its status since, and never when `status` is
    given explicitly in the same call. A result that arrives beside an
    explicit `completed` is the same completion and is still revertible; a
    status written with no result, or a status other than `completed`, is the
    caller's word and is not. An event completed by add_event's past-date
    default, by a hand status write, or before that was recorded (and that the
    schema-v9 backfill could not attribute to a result) keeps `completed`, and
    the response says so in `status_kept_note`.

    `finish_time` takes "4:32:10" or a number of seconds, and must be
    positive: zero or negative is refused rather than stored as a race that
    finishes before it starts. The **debrief is the point**: what the pacing
    was, what was eaten and when, what went wrong. Write it from the ride data
    plus what the athlete says, in their terms, and store it while it is
    fresh. A year later it is the only part of this record that still teaches
    anything.
    """
    return _coach(
        coach.record_race_result,
        event_id=event_id,
        activity_id=activity_id,
        garmin_activity_id=garmin_activity_id,
        finish_time=finish_time,
        debrief=debrief,
        status=status,
        force=force,
        clear=clear,
    )


@app.tool()
def import_activities(payload: list | dict | str) -> str:
    """Store Garmin activities. Pass the Garmin MCP's output UNCHANGED.

    This server has no network access; you are the transport. Call the Garmin
    MCP's `get_activities` (or `get_activity` for one ride in detail) and hand
    the result straight to this tool. It accepts a bare list, a single activity
    object, a wrapper dict, and the nested `summaryDTO` shape — the field
    mapping happens here.

    **Do not transcribe the numbers into a tidier shape first.** Every retyped
    digit is a chance to turn a 198 W normalised power into 189, and the result
    is a training load that is wrong and looks entirely reasonable. Unknown keys
    are kept, not rejected; Garmin adds fields without warning.

    Idempotent on `activityId`: re-importing the same payload reports
    `unchanged`, so syncing an overlapping window every week costs nothing. A
    stored value is never overwritten with a null, because `get_activities`
    returns a thinner summary than `get_activity` — without that rule,
    re-syncing the list after fetching one ride in detail would blank its
    normalised power while leaving the load number that came from it.

    Returns inserted / updated / unchanged / rejected, with a reason per
    rejection, and flags worth reading:

    - `local_date_from_utc` — no local start time, so the ride's plan date came
      from UTC and may be a day out for an early-morning or late-evening ride.
    - `no_power` / `no_normalized_power` — training load will fall back to
      average power or to heart rate. compute_load says which, per ride.

    An indoor ride arrives as `virtual_ride` or `indoor_cycling`, not
    `cycling`; both are stored with `sport: "cycling"` and the raw key in
    `sub_sport`, so filtering never silently drops a winter's training.
    """
    return _coach(coach.import_activities, payload=payload)


@app.tool()
def import_activity_laps(
    payload: list | dict | str,
    activity_id: int | None = None,
    garmin_activity_id: str | int | None = None,
) -> str:
    """Store one activity's splits, in execution order. Pass get_activity_splits output.

    Laps are what let compliance_report say "the second block fell to 228 W"
    instead of "the ride averaged 210 W". A ride summary cannot tell an interval
    session ridden correctly from the same session ridden as one long tempo;
    the laps can.

    Use the Garmin MCP's `get_activity_splits`. `get_activity_split_summaries`
    is refused: it aggregates by split *type* (climb, descent), not by lap, so
    its rows do not line up with a plan's blocks and comparing against them
    would produce confident statements about the wrong thing.

    Re-importing replaces the stored laps rather than doubling them.

    `duration_check` always says what the lap sum was compared against, because
    the absence of a `warning` cannot distinguish a sum that matched from one
    that was never made:

    * every lap timed — the sum is compared with the activity's duration, and a
      gap either way also returns `warning`, which usually means the splits
      belong to a different ride;
    * some lap carries no duration — `laps_missing_duration` says how many, and
      a *shortfall* is not reported as a mismatch, because the missing laps
      could account for it. An **overshoot** still returns `warning`: untimed
      laps can only add time, so a partial sum already past the ride's duration
      is a mismatch nothing missing can explain;
    * the activity itself carries no duration — nothing to compare against, and
      `duration_check` says so.
    """
    return _coach(
        coach.import_activity_laps,
        payload=payload,
        activity_id=activity_id,
        garmin_activity_id=garmin_activity_id,
    )


@app.tool()
def annotate_activity(
    activity_id: int | None = None,
    garmin_activity_id: str | int | None = None,
    rpe: int | None = None,
    feel: str | None = None,
    note: str | None = None,
    clear: str | list[str] | None = None,
) -> str:
    """Attach the subjective read to a ride: RPE 1-10, how it felt, free text.

    Store this whenever the athlete says anything about how a session went —
    "legs were empty", "easiest 3x10 I've done", "cooked by the third one". It
    is the half of a session no device records and the half that decides the
    next week: two rides with identical power files, one of which felt
    catastrophic, call for different plans.

    Particularly valuable when no HRV or readiness data exists. Sensations are
    then the only fatigue signal there is, and an unrecorded one is gone by the
    next conversation.

    Empty text is never an erase instruction: a blank `feel` or `note` leaves
    the stored one alone and is named in the response. Pass the replacement
    text to change it, or `clear=["note"]` to empty one stored against the
    wrong ride. `clear` also takes `rpe` and the measured channels
    `normalized_power`, `avg_power`, `max_power`, `avg_hr`, `max_hr`,
    `calories`: a zero or null in a re-sync never lowers a stored measurement,
    so a bogus NP from a bad sensor read (or a spurious 4000 kcal) can only be
    corrected by clearing it (load then falls back to average power; the day's
    measured exercise calories become unknown). The clear is remembered: a
    re-sync carrying the same value is ignored, and only a different positive
    value replaces it.
    """
    return _coach(
        coach.annotate_activity,
        activity_id=activity_id,
        garmin_activity_id=garmin_activity_id,
        rpe=rpe,
        feel=feel,
        note=note,
        clear=clear,
    )


@app.tool()
def list_activities(
    start: str | None = None,
    end: str | None = None,
    sport: str | None = None,
    include_load: bool = True,
    limit: int = 200,
) -> str:
    """Stored activities in a date range, newest first, with computed training load.

    Dates filter on the ride's **local** date — the day the athlete believes
    they trained — not the UTC date.

    `sport` filters on the family: "cycling" catches virtual_ride,
    indoor_cycling, gravel_cycling and the rest, which is the point. The
    device's own key is in `sub_sport` on every row. A ride whose payload
    carried no activity type has an *unknown* sport and is excluded — but the
    exclusion is reported as `excluded_unknown_sport` rather than being
    silent, because a real session dropping out of a list without a word is how
    it becomes a missed-session narrative.

    This reads only what has been imported. It is not a view of Garmin: a ride
    that was never passed to import_activities does not exist here, and its
    absence looks exactly like a rest day.
    """
    return _coach(
        coach.list_activities,
        start=start,
        end=end,
        sport=sport,
        include_load=include_load,
        limit=limit,
    )


@app.tool()
def link_activity(
    planned_workout_id: int,
    activity_id: int | None = None,
    garmin_activity_id: str | int | None = None,
    auto: bool = False,
) -> str:
    """Attach the ride that happened to the session that was planned.

    Pass an activity, or set `auto` to have the server propose one: same date,
    cycling, ranked by closeness of duration to the plan. **`auto` links only
    when there is exactly one candidate.** With two rides on one day it returns
    both and links nothing, because an automatic match that picks the wrong one
    produces a compliance report that is confidently about the wrong session,
    and nothing downstream would ever reveal it.

    Sets the planned session's status to `completed` **only if it was still
    `planned` or `pushed`**. A session marked `skipped` or `missed` keeps that
    status and the response says so: linking a ride is evidence about the ride,
    not a reversal of a decision the coach made. Then call compliance_report.
    """
    return _coach(
        coach.link_activity,
        planned_workout_id=planned_workout_id,
        activity_id=activity_id,
        garmin_activity_id=garmin_activity_id,
        auto=auto,
    )


@app.tool()
def save_planned_workouts(
    # list[Any], not list[dict]: pydantic rejects the whole call when one item
    # is the wrong shape, which defeats the promise below that valid items are
    # still stored. The per-item refusal names the index and keeps the rest of
    # the week — it only ever fired in-process while the schema was narrower
    # than the layer beneath it. Same disagreement as a str-only `clear`.
    workouts: list[Any],
) -> str:
    """Store planned sessions, one item per session.

    Each item is {"spec": ..., "scheduled_date": "YYYY-MM-DD", "note": ...}.

    The spec is exactly the document render_garmin and render_zwo consume — call
    spec_schema if the format is not already familiar. It is stored verbatim, so
    a stored session is directly renderable later with no translation step.

    Every spec is validated first. An invalid one is refused rather than stored:
    a plan that cannot be rendered is not a plan, and the failure would
    otherwise surface on the morning it was meant to be ridden. Valid items in
    the same call are still stored, so one bad session does not lose a week.
    Warnings are stored alongside rather than blocking.

    Write the spec against the **current** FTP — check get_profile first. The
    spec carries its own `ftp` field, and get_week flags a stored session whose
    FTP no longer matches, but the flag arrives after the fact.

    Storing is not pushing. Nothing reaches Garmin or MyWhoosh until you render
    it and follow the upload skill, with the athlete's explicit agreement.
    """
    return _coach(coach.save_planned_workouts, workouts=workouts)


@app.tool()
def update_planned_workout(
    planned_workout_id: int,
    status: str | None = None,
    scheduled_date: str | None = None,
    pushed_to: str | None = None,
    note: str | None = None,
    spec: dict | None = None,
    linked_activity_id: int | None = None,
    clear: str | list[str] | None = None,
) -> str:
    """Change a planned session: status, date, push target, note, or the spec itself.

    Statuses: `planned` (written, nowhere yet), `pushed` (uploaded and verified
    — set this with `pushed_to` immediately after a successful upload),
    `completed` (ridden; normally set by link_activity), `missed` (the athlete
    could not do it), `skipped` (the coach withdrew it).

    Missed and skipped are not bookkeeping synonyms. One is a plan reality broke,
    the other a plan you changed; a week of "missed" is a plan that does not fit
    the athlete's life, and that is the thing to fix.

    Replacing `spec` re-validates it and refuses an invalid one, exactly as
    save_planned_workouts does. A blank `note` is ignored rather than stored;
    `clear=["note"]` empties it.

    `clear=["linked_activity_id"]` **unlinks** the ride — the way back when
    link_activity's `auto` grabbed the only activity on the day and the session
    was actually missed. Re-linking can only point at a different ride; without
    the unlink, a session marked `missed` with a link still attached vanishes
    from both of get_week's deviation lists and compliance_report keeps
    answering about the wrong ride.

    Unlinking alone, with no `status` given, reverts `status` from `completed`
    back to the status link_activity auto-completed it FROM — `planned` or
    `pushed` — so it does not sit `completed` with no ride behind it,
    invisible to both deviation lists. This only fires when nothing has set
    `status` by hand since that link: the response names the revert in
    `status_reverted_note`. A `pushed_to` written while the session is linked
    upgrades a recorded `planned` to `pushed`, since a session on a platform
    was sent. A `status` given in the same call is simply applied, with no
    note. With no `status` and no recorded pre-link status — a hand status
    write since the link, a link that never auto-completed the session (it
    was already `completed` when linked), or a link that predates the
    record — `completed` is kept and the response says so in
    `status_kept_note`. A re-link that only corrects which ride is attached
    keeps the first link's record, so unlinking after it still reverts. Pass
    `status` explicitly (`missed`, `skipped`) in the same call to record what
    actually happened.
    """
    return _coach(
        coach.update_planned_workout,
        planned_workout_id=planned_workout_id,
        status=status,
        scheduled_date=scheduled_date,
        pushed_to=pushed_to,
        note=note,
        spec=spec,
        linked_activity_id=linked_activity_id,
        clear=clear,
    )


@app.tool()
def get_week(start: str, end: str, today: str | None = None) -> str:
    """Plan against reality for a date range, and every place they diverge.

    Returns the planned sessions — each with the block table describe_spec
    produces — every stored activity with its computed load, any events in the
    window, and two lists of deviation:

    - `planned_not_ridden` — a session whose date has passed with no activity
      linked and no status explaining it.
    - `ridden_not_planned` — an activity tied to no planned session. A race-day
      ride linked to an event is **not** listed here; it was training the plan
      knew about, and it still counts fully toward load.

    Read this before writing the next week, and before asking the athlete
    anything: the answer to "did you ride Tuesday?" is already here, and asking
    a question the data answers wastes their time and yours.

    A planned session written against an FTP that has since changed is flagged
    `stale_ftp`. Rendering it unedited prescribes the old intensity.

    Deviations are facts, not verdicts. An unplanned three-hour ride with
    friends is training that happened; what it changes about the coming week is
    a judgement, and it belongs in the plan, not in a complaint.
    """
    return _coach(coach.get_week, start=start, end=end, today=today)


@app.tool()
def compute_load(
    start: str | None = None,
    end: str | None = None,
    activity_ids: list[int] | None = None,
    sport: str | None = None,
) -> str:
    """Training load per activity, each scored against the figures of its own date.

    With power: TSS = duration_h x IF^2 x 100, IF = NP / FTP, using the FTP in
    effect **on the ride's date**. Where a ride has no normalised power, average
    power is used and the row is flagged — NP is never below average, so that
    number understates a variable ride.

    Without power, the fallback is hrTSS: the same formula with
    (average HR / threshold HR) replacing the power ratio. **Do not compare the
    two.** hrTSS cannot see variability, so thirty sprints and a steady tempo
    ride at the same average HR score identically; cardiac drift inflates long
    rides; and it inherits every error in a threshold HR that is often itself
    estimated from max HR. `method` on each row says which produced it, and
    `by_method` counts them — a week's total that mixes both means less than it
    looks, and the response says so.

    A ride with neither power nor HR returns a null TSS and a reason, never a
    zero: a zero is indistinguishable from a rest day, and it would drag CTL
    down as if the athlete had not ridden.
    """
    return _coach(coach.compute_load, start=start, end=end, activity_ids=activity_ids, sport=sport)


@app.tool()
def get_form(start: str, end: str, seed_ctl: float = 0.0, seed_atl: float = 0.0) -> str:
    """CTL / ATL / TSB day by day from the stored activities.

    The standard exponentially weighted model, stepped every calendar day
    including rest days:

        CTL(d) = CTL(d-1) + (TSS(d) - CTL(d-1)) / 42      fitness
        ATL(d) = ATL(d-1) + (TSS(d) - ATL(d-1)) / 7       fatigue
        TSB(d) = CTL(d-1) - ATL(d-1)                      form

    TSB here is **yesterday's** balance — the form carried into a day, before
    that day's session lands on it. Some tools report same-day CTL - ATL; the
    two differ by roughly the size of a session, which is the difference
    between reading a hard Tuesday as fresh and reading it as buried.

    The walk starts at the earliest stored activity so CTL entering the window
    is built from real history. When that run-up is under 42 days the numbers
    are still climbing out of zero and `warmup_incomplete` says so — an athlete
    whose first import is three weeks old has a CTL that describes the import
    date, not them.

    A ride that cannot be scored adds nothing, so its day steps as a rest day.
    Four reasons, and they call for different answers: no power **and** no
    heart rate; power but no FTP on file for that date; heart rate but no
    threshold HR; or no duration to multiply by. The middle two are fixed by
    logging an earlier FTP or threshold, not by importing more rides.
    `unscored_warning` says how many did that: read it before calling a falling
    CTL detraining.

    At most five years per call — it steps a day at a time and returns a point
    for each, so a wider window is refused rather than walked.

    `seed_ctl` and `seed_atl` are starting loads, refused outside 0-300 (and
    when not a finite number) by name.

    **Cross-check against the Garmin MCP's `get_training_load_trend`.** Garmin
    computes from everything it holds, this from what was imported, and it uses
    its own load metric rather than TSS. A disagreement is information — usually
    a gap in what was imported, or rides scored by heart rate here. Find the
    cause. Do not average two numbers when only one of them can be explained.
    """
    return _coach(coach.get_form, start=start, end=end, seed_ctl=seed_ctl, seed_atl=seed_atl)


@app.tool()
def compliance_report(planned_workout_id: int, activity_id: int | None = None) -> str:
    """What was prescribed against what was ridden, block by block where the laps allow.

    Uses the activity linked to the session unless `activity_id` overrides it.
    When laps are stored and their count matches the plan's executable blocks —
    repeats expanded, because three intervals are three laps — each block is
    compared to its lap and written out as a sentence you can use directly:
    "the second block fell to 228 W against a 250 W target".

    When the counts differ, **no pairing is invented**. Six laps against nine
    blocks aligned by position produces confident claims about the wrong
    intervals, and lap counts rarely match a plan exactly — an athlete pressing
    lap at a junction, or a head unit auto-lapping every 5 km, breaks it. The
    laps come back as they are, with the totals compared and the mismatch
    stated.

    With no laps at all, only duration and average intensity can be compared.
    That separates a session that was cut short from one that was not; it cannot
    separate an interval session ridden properly from the same average ridden
    as steady tempo. Say which of the two you are looking at.

    A block within 5% of its target counts as on target. That is deliberately
    not the band `render_garmin` shows on the head unit (2% for intervals, 5%
    easy): the rendered band is what the athlete was told to hold, this is how
    far off an average has to be before it is worth mentioning.

    A recovery, warmup or cooldown ridden *below* target is `easier_than_target`
    and not a miss —
    that target is a ceiling.

    **Each block carries two verdicts**, because one can be knowable while the
    other is not: `verdict` for power, `duration_verdict` for time. A lap with
    no watts says nothing about whether a target was held — but if it ran half
    its planned length, that much *is* known, and it counts as a deviation.

    `off_target_blocks` counts wrong power and `off_duration_blocks` counts
    short or long. Every block then falls into exactly one of
    `deviating_blocks`, `unverifiable_blocks` and `compliant_blocks`: a block is
    unverifiable when its power could not be checked **or** its lap carried no
    duration at all, and compliant only when everything asked of it was checked
    and held. The session `verdict` is `deviated` if anything deviated, else
    `unverifiable` if **any** block could not be checked — one clean warmup in
    front of five no-power intervals is not evidence the intervals were ridden
    — else `as_prescribed`.

    A ride with no stored duration is said to be unknown, never rounded to
    0:00, and no shortfall against the plan is computed from it.

    Read `sentences` first: it is the report in order, already phrased.
    """
    return _coach(
        coach.compliance_report, planned_workout_id=planned_workout_id, activity_id=activity_id
    )


@app.tool()
def export_data(athlete_id: int | None = None) -> str:
    """Dump the whole coaching database as JSON, with a digest of the content.

    Every row of every table, `raw_json` included, so a restore loses nothing.
    Keep the `digest` with the file: it is the only way to tell a complete copy
    from a truncated one, and import_data will check it.

    Worth doing before anything destructive, and before a schema upgrade.
    """
    return _coach(coach.export_data, athlete_id=athlete_id)


@app.tool()
def import_data(data: dict, force: bool = False, expected_digest: str | None = None) -> str:
    """Restore the database from export_data output. Refuses to overwrite by default.

    A non-empty database is left untouched unless `force` is set — and `force`
    **deletes every existing row** before inserting. This is a restore, not a
    merge. Merging two training logs is not something to do implicitly: the same
    ride under two Garmin ids, or two FTP entries for one date, would change
    every number computed afterwards without any of it being visible.

    Pass `expected_digest` from the export. A mismatch refuses the restore
    rather than applying a payload that was truncated or edited in transit —
    which matters more here than anywhere else in this server, because after an
    overwrite there is nothing left to compare against.

    An export from before schema v9 (or with no schema_version) gets the same
    completed-event revert-record backfill an in-place upgrade applies; a v9
    export's nulls are kept as exported.

    Export from a newer schema than this build knows is refused outright. So is
    a payload that could not have come from export_data and the write tools, by
    table, row and column, before anything is deleted: a table that is present
    but not a list; a null or missing NOT NULL cell (unless the schema gives it a
    default); a list or an object in any cell; text, a boolean or a non-finite
    number where a number belongs; a figure outside the range the write tools
    enforce (FTP, weight, heart rate, height, birth year, an event's distance and
    elevation, ingredient figures, a goal's weights and rate, a daily target's kcal, protein and fibre); a
    foreign key that points at an id not in the payload; a duplicate unique key.
    The food log, a meal's grams and the measured columns of activities and laps
    take type and finiteness (and a floor of 0 for the first two), not a range,
    because rows the tools stored can exceed any ceiling. A text finish time
    such as "1:02:03" is read as the seconds it names. Every refusal ends by
    naming both remedies — fix it at the source and re-export, or edit the cell
    and omit expected_digest, since an edit changes the digest — and comes back
    as `ok: false`.
    """
    return _coach(coach.import_data, data=data, force=force, expected_digest=expected_digest)


# --------------------------------------------------------------------------
# the nutrition layer
#
# Same database, same athlete. These do every gram of the arithmetic — macro
# sums, running totals, BMR, the day's remainder — so nothing downstream has to
# add numbers in its head. The coaching over the answers lives in the bundled
# `nutrition` skill.
# --------------------------------------------------------------------------


@app.tool()
def add_ingredients(ingredients: list | dict) -> str:
    """Add foods to the athlete's ingredient base, in bulk. Per-item accept or reject.

    Built for onboarding: ask the athlete to paste whatever food base they
    already keep and pass the lot in one call. One malformed row does not lose
    the rest — every rejection comes back with the reason and nothing was
    written for it.

    Each item: `name`, `kcal_100g`, `protein_100g`, `fiber_100g` are required;
    `aliases` (a list, or a comma-separated string) is what makes terse logging
    work — "skyr" resolving to "Skyr nature 0%". Optional: `carbs_100g`,
    `fat_100g`, `sat_fat_100g`, `sugar_100g`, `salt_100g`, and leaving them out
    is expected rather than sloppy: many packets print four numbers.

    **Everything is per 100 g, never per portion.** The portion goes in
    `default_portion_g` with a `portion_label` ("1 pot = 200 g", "1 egg ~ 55 g")
    so `portions: 1` has a meaning. Mixing the two is what turns an egg into
    155 kcal.

    `state` is `raw`, `cooked` or `as_sold`, and it matters more than it looks:
    100 g of dry rice is ~350 kcal and the same rice cooked is ~130. Both are
    "rice, 100 g" to someone weighing a bowl. Store the form the athlete
    actually weighs, and the response warns when you store a raw one.

    `counts_toward_protein: false` is for incomplete proteins — collagen and
    the like. They count in full toward calories and never toward the protein
    target, because hitting a protein number with a powder that does not do
    protein's job is hitting nothing.

    `note` is where the athlete's own know-how goes: "weigh it, this is where
    eyeballing drifts", a rice-cooker water ratio, which shop it comes from.
    `package_price` with `package_weight_g` gives the cost per 100 g that the
    weekly food cost is built from.

    A name already stored is reported as a duplicate, not overwritten — use
    `update_ingredient` for that.
    """
    return _nutrition(nutrition.add_ingredients, items=ingredients)


@app.tool()
def update_ingredient(
    ingredient_id: int | None = None,
    name: str | None = None,
    new_name: str | None = None,
    aliases: list | str | None = None,
    kcal_100g: float | None = None,
    protein_100g: float | None = None,
    fiber_100g: float | None = None,
    carbs_100g: float | None = None,
    fat_100g: float | None = None,
    sat_fat_100g: float | None = None,
    sugar_100g: float | None = None,
    salt_100g: float | None = None,
    state: str | None = None,
    default_portion_g: float | None = None,
    portion_label: str | None = None,
    package_price: float | None = None,
    package_weight_g: float | None = None,
    counts_toward_protein: bool | None = None,
    note: str | None = None,
    clear: list[str] | str | None = None,
) -> str:
    """Correct a stored ingredient. Only the fields given change.

    **This never rewrites history.** Every food_log entry froze its macros and
    its cost at the moment it was logged, so correcting a mistyped protein
    figure or a price that went up changes what happens from now on and leaves
    every day already eaten exactly as it was. The response says how many
    existing entries kept their old figures. That is deliberate: a day that has
    been lived is a measurement, not a view over current data.

    Identify by `ingredient_id`, or by `name` — which resolves exactly, the same
    way logging does. `new_name` renames; a blank `new_name` is ignored rather
    than renaming the ingredient to itself, the same rule as every blank field
    below.

    `clear=["package_price"]` (or `package_weight_g`, `default_portion_g`,
    `portion_label`, `note`, `aliases`, or any of the optional per-100g
    macros) returns that field to unknown. `name`, the required macros and
    `state` cannot be cleared — an ingredient with no calories is a corrupt
    row, not one with an unknown figure — and a name outside that set is
    refused rather than quietly ignored.

    A blank `note` or `portion_label` is ignored rather than stored. `aliases`
    given blank (an empty string, or a list of only blank strings) or as an
    empty list `[]` is ignored the same way — a real, non-empty list still
    replaces what is stored. Every one of these is named in
    `ignored_blank_fields` rather than silently discarded, and `clear=[...]`
    is the one path to actually emptying the field — `clear=["aliases"]` is
    how an ingredient ends up with no aliases at all.
    """
    return _nutrition(
        nutrition.update_ingredient,
        ingredient_id=ingredient_id,
        name=name,
        new_name=new_name,
        clear=clear,
        **{
            key: value
            for key, value in {
                "aliases": aliases,
                "kcal_100g": kcal_100g,
                "protein_100g": protein_100g,
                "fiber_100g": fiber_100g,
                "carbs_100g": carbs_100g,
                "fat_100g": fat_100g,
                "sat_fat_100g": sat_fat_100g,
                "sugar_100g": sugar_100g,
                "salt_100g": salt_100g,
                "state": state,
                "default_portion_g": default_portion_g,
                "portion_label": portion_label,
                "package_price": package_price,
                "package_weight_g": package_weight_g,
                "counts_toward_protein": counts_toward_protein,
                "note": note,
            }.items()
            if value is not None
        },
    )


@app.tool()
def search_ingredients(query: str | None = None, limit: int = 25) -> str:
    """Find a stored food by name or alias. Accent- and case-insensitive.

    Use this to check whether something is already in the base before adding it
    twice, and to find the exact name when a log entry was rejected as
    unresolvable. Omit `query` to list the whole base — which is what to do
    after a bulk paste, to show the athlete what landed.

    This lookup is allowed to be approximate; logging is not. `log_food`
    accepts an exact name or alias only, so a partial match here is a name to
    confirm, not one to log with.
    """
    return _nutrition(nutrition.search_ingredients, query=query, limit=limit)


@app.tool()
def delete_ingredient(ingredient_id: int | None = None, name: str | None = None) -> str:
    """Remove a stored ingredient — refused while anything still points at it.

    A logged entry's macros are frozen, so deleting the ingredient behind it
    would not corrupt the past day directly — but `edit_log_entry` recomputes
    from the ingredient row on a new weight, and a saved meal's macros are
    computed from it on every read. Refused by name and count rather than
    silently cascading; correct the row with `update_ingredient` instead, or
    remove what references it first if it genuinely should not exist.
    """
    return _nutrition(nutrition.delete_ingredient, ingredient_id=ingredient_id, name=name)


@app.tool()
def save_meal(
    name: str,
    items: list | dict,
    default_for_slot: str | None = None,
    note: str | None = None,
    clear: list[str] | str | None = None,
) -> str:
    """Store a standard meal: a name and its ingredients with their grams.

    `items` is a list of `{"ingredient": "skyr", "grams": 200}` — or `portions`
    where the ingredient carries a default portion. Save the athlete's real
    recurring meals during onboarding, starting with the default breakfast:
    that one meal turns the most-repeated logging of the week into one call.

    `default_for_slot` ("breakfast", "lunch", "dinner", "snack") is where
    `log_meal` files it when no slot is given.

    **No macros are stored on the meal.** They are computed from the ingredient
    rows every time it is read, so correcting a yoghurt's protein fixes every
    meal containing it. That is the opposite of a log entry, which freezes —
    and for the opposite reason: a meal is a recipe, a log entry is a
    measurement.

    Saving over an existing name replaces its items, which is what "the usual
    breakfast, but less cruesli now" means. There is no separate update tool;
    `clear=["note"]` / `clear=["default_for_slot"]` returns one of the meal's
    own optional fields to unknown when saving over an existing meal.
    """
    return _nutrition(
        nutrition.save_meal,
        name=name,
        items=items,
        default_for_slot=default_for_slot,
        note=note,
        clear=clear,
    )


@app.tool()
def delete_meal(meal: str | int) -> str:
    """Remove a standard meal, by name or id. Always allowed.

    A meal is a recipe, not a measurement: every entry already logged from it
    keeps the macros and the meal name it was logged with (see `log_meal`'s
    freeze), so deleting the recipe does not touch a single day already eaten
    — only the link from those old rows back to this meal is cleared.
    """
    return _nutrition(nutrition.delete_meal, meal=meal)


@app.tool()
def list_meals() -> str:
    """Every standard meal with its computed macros. Read this before proposing a meal.

    The macros are computed from the ingredients as they stand now, so they
    follow any correction made since the meal was saved. Use it with
    `day_summary`'s remainder to compose an evening: the meal that fits is the
    one whose totals land inside what is left, and both numbers are here rather
    than being estimated.
    """
    return _nutrition(nutrition.list_meals)


@app.tool()
def log_food(
    entries: list | dict,
    log_date: str | None = None,
    slot: str | None = None,
) -> str:
    """Log what was eaten — one row per ingredient, macros frozen at log time.

    Log as the athlete reports, in fragments through the day, rather than
    waiting for a complete picture. Each entry is either:

    - an ingredient plus a quantity — `{"ingredient": "skyr", "grams": 200}` or
      `{"ingredient": "egg", "portions": 2}` when the ingredient has a default
      portion; or
    - a free-form estimate — `{"label": "canteen: chicken and chips",
      "kcal": 700, "protein_g": 35, "fiber_g": 5, "is_estimate": true}` — for
      restaurant or canteen food not worth a row in the base.

    **A name resolves exactly or not at all.** An unresolvable or ambiguous name
    is rejected with near-matches attached and nothing is written for it; the
    other entries in the same call still go in. Never retry a rejection by
    picking one of the suggestions on the athlete's behalf — a fuzzy match
    taken as exact logs the wrong food, and the day's total looks entirely
    reasonable afterwards.

    An estimate is flagged in every summary and is never priced, so it cannot
    quietly pull the week's food cost down.

    `log_date` defaults to the **server's** today, which is not reliably the
    athlete's. Pass theirs when logging late at night or from another timezone:
    a dinner filed on tomorrow breaks two days at once.

    Returns the stored entries and the day's summary, so the answer to "and
    where am I now?" needs no second call.
    """
    return _nutrition(nutrition.log_food, entries=entries, log_date=log_date, slot=slot)


@app.tool()
def log_meal(
    meal: str | int,
    log_date: str | None = None,
    slot: str | None = None,
    overrides: list | dict | None = None,
    extras: list | dict | None = None,
) -> str:
    """Log a standard meal, expanded into one row per ingredient.

    The expansion is the point: "the usual breakfast" stored as a single 620
    kcal row cannot say how much protein came from the skyr and cannot be
    corrected a gram at a time. Each ingredient is logged separately, tagged
    with the meal's name, and `day_summary` groups them back together.

    `overrides` adjusts one ingredient for this logging only — "usual
    breakfast but 30 g of cruesli" is
    `overrides=[{"ingredient": "cruesli", "grams": 30}]`. `grams: 0` leaves an
    ingredient out today. The stored meal is untouched either way. `extras`
    adds things that are not part of the meal, in `log_food`'s shape.

    An ingredient that is not in the meal is refused rather than added
    silently — it belongs in `extras`, where it reads as an addition instead of
    a correction nobody made.
    """
    return _nutrition(
        nutrition.log_meal,
        meal=meal,
        log_date=log_date,
        slot=slot,
        overrides=overrides,
        extras=extras,
    )


@app.tool()
def edit_log_entry(
    entry_id: int,
    grams: float | None = None,
    portions: float | None = None,
    slot: str | None = None,
    log_date: str | None = None,
    note: str | None = None,
    clear: list[str] | str | None = None,
) -> str:
    """Correct one logged entry — usually a weight guessed and then measured.

    A new quantity recomputes that entry's macros from the ingredient as it
    stands now. This is the one case where a stored entry moves, and it is the
    right one: the athlete is restating what they ate, not re-reading old data.
    No other row is touched.

    A free-form estimate has no ingredient behind it, so a new weight cannot be
    recomputed for it — delete it and log it again with the corrected figures.

    `log_date` moves an entry to another day, which is the fix for a late
    dinner filed after midnight. Both days come back in the response.

    A blank `note` is ignored rather than stored; `clear=["note"]` empties it.
    """
    return _nutrition(
        nutrition.edit_log_entry,
        entry_id=entry_id,
        grams=grams,
        portions=portions,
        slot=slot,
        log_date=log_date,
        note=note,
        clear=clear,
    )


@app.tool()
def delete_log_entry(entry_id: int) -> str:
    """Remove one logged entry. Returns what was removed and the day it left behind."""
    return _nutrition(nutrition.delete_log_entry, entry_id=entry_id)


@app.tool()
def set_goal(
    goal_type: str,
    target_weight_kg: float | None = None,
    milestone_weight_kg: float | None = None,
    rate_kg_per_week: float | None = None,
    effective_date: str | None = None,
    note: str | None = None,
) -> str:
    """Set the active nutrition goal: lose, maintain or gain, and how fast.

    `rate_kg_per_week` is **signed** and checked against the goal type — a
    `lose` goal takes a negative rate. It is not inferred, because a rate whose
    sign was guessed sets the deficit the wrong way round and the resulting
    targets look perfectly plausible.

    Faster than about 1 kg/week is stored as asked and warned about: past that,
    most of what moves is water and muscle, and training quality goes with it.

    `milestone_weight_kg` is an intermediate figure worth aiming at when the
    real target is months away.

    One goal is active at a time; setting a new one closes the previous as
    `abandoned` rather than deleting it, so a deficit run in March stays
    readable against the goal that was active in March. Use `close_goal` when
    one is reached.
    """
    return _nutrition(
        nutrition.set_goal,
        goal_type=goal_type,
        target_weight_kg=target_weight_kg,
        milestone_weight_kg=milestone_weight_kg,
        rate_kg_per_week=rate_kg_per_week,
        effective_date=effective_date,
        note=note,
    )


@app.tool()
def close_goal(
    status: str = "reached", closed_date: str | None = None, note: str | None = None
) -> str:
    """Retire the active goal as `reached` or `abandoned`. The record stays on file.

    With no active goal, `suggest_targets` computes maintenance: BMR, daily
    activity and training, with no deficit or surplus. That is the right state
    after a target weight is hit and the right state during a race block.
    """
    return _nutrition(nutrition.close_goal, status=status, closed_date=closed_date, note=note)


@app.tool()
def get_goal() -> str:
    """The active nutrition goal, the goals before it, and where the weight is against it."""
    return _nutrition(nutrition.get_goal)


@app.tool()
def suggest_targets(
    date: str | None = None,
    start: str | None = None,
    end: str | None = None,
    protein_g_per_kg: float = 2.0,
    baseline_factor: float = 1.3,
    exercise_kcal_override: float | None = None,
) -> str:
    """Propose kcal / protein / fibre targets for a date or range, showing every step.

    Deterministic, and **nothing is stored** — this proposes and
    `confirm_targets` files. The whole derivation comes back in `steps` and
    `working`: show it to the athlete, because a target whose arithmetic is
    invisible can only be accepted or refused, never corrected.

    The chain, per day: Mifflin-St Jeor BMR from the weight in effect on that
    date plus height, age and gender → x `baseline_factor` for everything that
    is not training → **+ exercise calories** → +/- the active goal's rate.

    Exercise calories come from Garmin's figure on the imported activity where
    there is one. For a date still in the future, from the planned session's
    own mechanical work at cycling's gross efficiency. Where a date has both an
    import AND a still-planned session that import does not account for — not
    completed, not linked to it — the two are **summed**
    (`exercise_source: "imported_activity+planned_workout"`), because a second
    session that has not happened yet is not the same session as the one that
    has; the response names it and flags its figure as an estimate. Where there
    is neither, zero — said out loud, not hidden — and `exercise_kcal_override`
    is how you supply an estimate for a race or a ride that was never imported.

    **Day type is read off the training tables, never asked for.** An event
    makes its own date `race` and the day before `race_eve`; a long or hard
    ride, imported or planned, makes it `big_session`; any other ride makes it
    `training`; nothing makes it `rest`. On a `big_session`, `race` or
    `race_eve` day the goal's deficit is **withheld** — under-fuelling a hard
    session costs the session and the recovery from it, and those are the least
    useful calories in the week to save. The response says how many were
    withheld.

    A target that would fall below computed BMR is **clamped up to BMR** and
    the response says so. That is a signal to revisit the goal's rate, not a
    number to work around.

    With the profile incomplete — no weight, height, birth year or gender —
    this returns what is missing instead of guessing. A BMR from an assumed
    gender is out by 166 kcal/day.

    Pass `date` for one day, or `start`/`end` for a range. A week is the useful
    unit: the deficit is judged on the weekly average, never on one day.
    """
    return _nutrition(
        nutrition.suggest_targets,
        date_str=date,
        start=start,
        end=end,
        protein_g_per_kg=protein_g_per_kg,
        baseline_factor=baseline_factor,
        exercise_kcal_override=exercise_kcal_override,
    )


@app.tool()
def confirm_targets(
    date: str | None = None,
    kcal: float | None = None,
    protein_g: float | None = None,
    fiber_g: float | None = None,
    day_type: str | None = None,
    note: str | None = None,
    days: list | dict | None = None,
    protein_g_per_kg: float | None = None,
    baseline_factor: float | None = None,
    exercise_kcal_override: float | None = None,
    accept_summed_exercise: bool = False,
) -> str:
    """Store the day's targets — the suggestion as it stands, or with overrides.

    Call with just a date to accept what `suggest_targets` proposed. The
    suggestion is **recomputed here** rather than passed back in, so nothing can
    be filed that this server would not have proposed.

    `protein_g_per_kg`, `baseline_factor` and `exercise_kcal_override` are the
    same three knobs `suggest_targets` takes, and matter here for the same
    reason: a suggestion shown with `exercise_kcal_override=800` has to be
    recomputed with that same 800, or a different number gets filed than the
    one the athlete agreed to. They are inputs to the derivation, not
    overrides of its result — passing them alone does not flip `source` to
    `overridden`.

    Pass any of `kcal` / `protein_g` / `fiber_g` to override the *result*;
    `source` is then recorded as `overridden` rather than `confirmed`, so a
    later reading can tell which numbers were the athlete's own.

    A kcal override below computed BMR is refused, whoever asked for it. If the
    goal keeps producing one, the goal's rate is what needs to change — and a
    sustained intake under BMR alongside training is a conversation to have
    with a dietitian, not a number to file.

    `days` confirms several dates at once:
    `[{"date": "2026-08-24", "kcal": 2600}, {"date": "2026-08-25"}]`. Any of
    the three knobs can be set per date inside `days` too, and a per-date value
    wins over the top-level one. `exercise_kcal_override` only ever describes
    one day, so a top-level one is refused across a multi-date `days` call —
    pass it per date instead.

    A day whose exercise sums an import with a still-planned session
    (`exercise_source: "imported_activity+planned_workout"` in
    `suggest_targets`) is refused here unless `accept_summed_exercise` is set
    — top-level, or per date inside `days`, a per-date value winning. The
    server never guesses that the planned session and the import are the same
    ride: link them with `link_activity` if they are, or pass
    `accept_summed_exercise=true` if there genuinely were two. An explicit
    `exercise_kcal_override` bypasses this — there is no sum to accept.

    Until a date has targets, `day_summary` has no remainder and "can I eat X?"
    has no arithmetic behind it.
    """
    return _nutrition(
        nutrition.confirm_targets,
        date_str=date,
        kcal=kcal,
        protein_g=protein_g,
        fiber_g=fiber_g,
        day_type=day_type,
        note=note,
        days=days,
        protein_g_per_kg=protein_g_per_kg,
        baseline_factor=baseline_factor,
        exercise_kcal_override=exercise_kcal_override,
        accept_summed_exercise=accept_summed_exercise,
    )


@app.tool()
def day_summary(date: str | None = None) -> str:
    """The day's bilan: entries per slot, running totals, targets, and what is left.

    Read this before answering anything about food, and answer from it rather
    than from memory of what was logged earlier in the conversation.

    **"Can I eat X?" is a subtraction, shown.** Where the day stands, what
    remains, where X fits — never a bare yes or no, and never a judgement.
    Entries logged as part of a standard meal are grouped under its name;
    free-form estimates are flagged as approximate; an incomplete protein
    appears in the calorie total and is excluded from the protein line, with
    the excluded grams named.

    `date` defaults to the **server's** today. Pass the athlete's when they
    might differ — this otherwise reports a day that has barely started as
    though it were nearly over.

    `training` carries what the training tables say about the date, which is
    where the day type came from.
    """
    return _nutrition(nutrition.day_summary, date_str=date)


@app.tool()
def week_summary(start: str, end: str) -> str:
    """The week: each day against its targets, the averages, the weight trend, the cost.

    **This is where the deficit is judged — never a single day.** A restaurant
    on Saturday inside a week that averaged on target is a week that went to
    plan, and reading it a day at a time turns a normal life into a series of
    failures.

    The weight trend is the 7-day moving average of the morning weigh-ins
    against the goal's rate, not the scale reading. Day-to-day weight is water,
    glycogen and salt: two kilos can appear after a race and be gone by
    Thursday, and it needs three or four weeks before it means anything.

    Food cost counts only what could be priced. Free-form estimates are never
    priced and ingredients with no package price contribute none; both are
    counted and reported, because a total that treats unpriced entries as free
    reads as a cheap week and is a wrong one.

    A day with nothing logged is reported as unlogged and excluded from the
    averages rather than counted as a zero-calorie day.
    """
    return _nutrition(nutrition.week_summary, start=start, end=end)


def _register_skill_prompts() -> list[str]:
    """Offer each bundled skill as an MCP prompt.

    `.claude/skills` is a Claude Code mechanism, so this is how the same
    procedures reach Claude Desktop and other MCP clients — shipped with the
    server rather than uploaded per user. Unlike a real skill these are
    user-invoked: the client lists them and the human picks one.

    The prompt name matches the skill slug so it reads the same everywhere.
    """
    registered: list[str] = []
    for skill in load_skills():

        def make(bound: Skill):
            def run(session: str | None = None) -> str:
                return build_skill_message(bound, session)

            run.__doc__ = bound.description
            return run

        app.prompt(name=skill.name, description=skill.description)(make(skill))
        registered.append(skill.name)
    return registered


def main() -> None:
    _register_skill_prompts()
    app.run()


if __name__ == "__main__":
    main()
