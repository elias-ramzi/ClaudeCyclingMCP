"""The coaching operations: read and write the athlete's file, compute from it.

`server.py` wraps each of these in a tool; the judgement about what to do with
the answers lives in the bundled `coaching` skill, which is instructions for a
model rather than code. The split is deliberate. Storing, resolving a dated FTP,
and running 40 days of exponential smoothing are things code does reliably and a
model does not; deciding whether a missed Tuesday matters is the other way round.

Everything here returns plain JSON-shaped dicts. Every write returns what was
actually stored rather than an acknowledgement, so the caller can check what it
believes against what is on disk without a second round trip.
"""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import date, timedelta
from typing import Any

from .garmin_import import (
    PLAUSIBLE_DATE_FLOOR,
    as_activity_list,
    as_lap_list,
    local_date_of,
    normalize_activity,
    normalize_lap,
    row_flags,
)
from .metrics import compute_metrics, describe
from .nutrition import (
    GENDERS,
    GRAMS_LIMITS,
    KCAL_100G_LIMITS,
    MACRO_100G_LIMITS,
    PACKAGE_PRICE_LIMITS,
    PACKAGE_WEIGHT_G_LIMITS,
    RATE_KG_PER_WEEK_LIMITS,
    TARGET_FIBER_G_LIMITS,
    TARGET_KCAL_LIMITS,
    TARGET_PROTEIN_G_LIMITS,
)
from .spec import (
    FTP_PLAUSIBLE_W,
    FTP_USUAL_W,
    SpecError,
    format_duration,
    load_spec,
    parse_duration,
)
from .spec import validate_spec as _validate_spec
from .store import (
    CURRENT_SCHEMA_VERSION,
    DEFAULT_ATHLETE_ID,
    PRE_RESULT_BACKFILL_SQL,
    now_utc,
    open_db,
)
from .training import (
    BLOCK_CLASSES,
    DEVIATING_DURATION_VERDICTS,
    DEVIATING_VERDICTS,
    LTHR_FROM_MAX_HR,
    PLACEHOLDER_ZERO_FIELDS,
    TWENTY_MINUTE_FACTOR,
    WEIGHT_LIMITS_KG,
    Load,
    _positive,
    caller_fields,
    classify_block,
    compare_block,
    compute_activity_load,
    finite_or_none,
    form_series,
    format_duration_or,
    hr_zones,
    parse_date,
    power_zones,
)
from .training import (
    NON_STARTING_EVENT_STATUSES as NON_STARTING_EVENT_STATUSES,  # re-exported: see below
)
from .training import (
    _dict as _dict,  # shared with nutrition.py: one conversion, one definition
)
from .training import (
    _text as _text,  # shared with nutrition.py: one coercion, one definition
)
from .training import agree as _agree
from .training import one_of as _training_one_of
from .training import (
    plural as _plural,
)
from .training import real_number as _training_real_number
from .training import row_id as _training_row_id
from .training import whole_number as _training_whole_number
from .verify import payload_digest

PLANNED_STATUSES = ("planned", "pushed", "completed", "missed", "skipped")
EVENT_STATUSES = ("upcoming", "completed", "abandoned", "dns")
# NON_STARTING_EVENT_STATUSES lives in training.py (cycle-free home for shared
# vocabulary) and is imported above; re-exposed as `coach.NON_STARTING_EVENT_STATUSES`
# for out-of-tree importers — everything in-tree now reads it from `.training`.
# The re-export is pinned by a test; drop it only with a deprecation, not silently.
EVENT_PRIORITIES = ("A", "B", "C")
PUSH_TARGETS = ("garmin", "mywhoosh")
#: Statuses that linking a ride may turn into `completed`. Anything else is
#: a decision the coach made, and a link is not a reason to reverse it.
AUTO_COMPLETABLE_STATUSES = ("planned", "pushed")

#: The widest window `get_form` will walk in one call. It steps a day at a time
#: and returns a point per day, so the bound is on the answer's size as much as
#: on the work: five years of daily CTL/ATL is already more than any reading
#: needs, and "all of history" spelled as 0001..9999 is 3.65 million points.
MAX_FORM_SPAN_DAYS = 1830

#: The ceiling on `get_form`'s `seed_ctl` / `seed_atl`. A chronic training load
#: above ~200 TSS/day is not a human number, so 300 leaves headroom for a coach
#: seeding from another platform's scale without letting a typo (or a NaN that
#: pydantic's lax float let through) walk a nonsense series into every point.
MAX_FORM_SEED = 300.0

#: How far before the window `get_form` will walk to build the CTL entering it.
#: The span cap alone does not bound the work: the walk starts at the earliest
#: stored ride, so a five-year window ending in 9999 still crosses eight
#: thousand years to reach it. Ten years of run-up is far past the ~42 days CTL
#: needs to stop being dominated by its starting value.
MAX_FORM_RUNUP_DAYS = 3660

# What each update tool will erase when asked explicitly, via `clear=[...]`.
# The criterion is not "free text" — it is that **empty is a meaning the record
# can carry**. A note nobody wrote, a race with no finish time, a session with
# no ride linked to it are all real states; an event with no name is not a
# record at all, and `events.name` is NOT NULL, so a name is replaced rather
# than emptied. Naming a field outside these is a refusal — a caller clearing
# the wrong one is destroying something, and must not be told it worked.
CLEARABLE_PROFILE_FIELDS = ("availability", "constraints", "display_name", "equipment")
#: `distance_km`/`elevation_m` are deliberately NOT here, unlike `note`. Those
#: are the event's own facts — the race's distance, not a comment about it —
#: and there is no "unknown distance" state for a named race that a coach or
#: athlete would ever ask to clear rather than correct; `update_event` still
#: replaces either with a right number. Revisit if a use case for "delete the
#: distance and leave it unknown" turns up.
CLEARABLE_EVENT_FIELDS = ("note",)
#: A result is three things — the status, the time, the ride — and undoing one
#: filed against the wrong race means retracting all three. Clearing the
#: debrief alone left a finish time on an again-upcoming event and a ride still
#: read as that race's.
#:
#: Named in the caller's vocabulary — `finish_time`, the parameter that sets it —
#: not the storage column, so a name the response reports is one the caller can
#: hand straight back to `clear`. `finish_time_s` is still accepted as an alias
#: (see `_RESULT_CLEAR_ALIASES`).
CLEARABLE_RESULT_FIELDS = ("debrief", "finish_time", "linked_activity_id")
#: Caller name -> storage column, for the clearable names that differ.
_RESULT_CLEAR_COLUMNS = {"finish_time": "finish_time_s"}
#: The storage column's own name, folded to the caller's before `_stage_clear`,
#: so a caller who read the column in an export can still say it.
_RESULT_CLEAR_ALIASES = {"finish_time_s": "finish_time"}
#: Prose for `status_reverted_note` — named after the field that actually held
#: a value, never the fixed three regardless of what the caller cleared.
_RESULT_FIELD_PROSE = {
    "debrief": "debrief",
    "finish_time": "finish time",
    "linked_activity_id": "linked ride",
}
#: `update_event`'s and `record_race_result`'s storage columns, named back for
#: `updated_fields` (see `training.caller_fields`). `pre_result_status` is
#: bookkeeping for the next retraction and no read surface exposes it;
#: `record_race_result` takes `finish_time` and stores `finish_time_s`.
_EVENT_STORAGE_COLUMNS: dict[str, str | None] = {"pre_result_status": None}
_RESULT_STORAGE_COLUMNS: dict[str, str | None] = {
    "pre_result_status": None,
    "finish_time_s": "finish_time",
}
#: `rpe` is here because an unrated ride is a real state, same as no `note` —
#: the write path still forces 1-10 when a value is given; clearing is the only
#: way back to "not rated" once one was logged in error.
#:
#: The measured channels are here because the null-preserving import merge and
#: the placeholder fold together mean a spurious stored measurement (an NP of
#: 450 from a bad sensor read, a spurious 4000 kcal) survives every zero or null
#: re-sync and is otherwise replaced only by a different *positive* payload —
#: nothing else deletes a row's figure. The clear verb is the deliberate
#: exception to "never overwrite with a null". `calories` belongs with them: it
#: is import-only like NP and feeds the day's `measured_exercise_kcal`, so a
#: figure that could never be removed would sit in every target for that date.
#:
#: The clear is remembered, in `activities.cleared_channels_json`
#: (`{channel: value_that_was_cleared}`): Garmin keeps sending the bogus value
#: and the coaching skill re-imports the last week every session, so a clear
#: that the identical payload undid would last until the next sync. See
#: `import_activities` for the merge rule.
CLEARABLE_ACTIVITY_FIELDS = (
    "avg_hr",
    "avg_power",
    "calories",
    "feel",
    "max_hr",
    "max_power",
    "normalized_power",
    "note",
    "rpe",
)
#: The clearable fields that are measurements the import writes — the ones a
#: clear has to remember, because the platform will send them again.
_MEASURED_CLEARABLE_CHANNELS = tuple(
    field for field in CLEARABLE_ACTIVITY_FIELDS if field in PLACEHOLDER_ZERO_FIELDS
)
#: `linked_activity_id` is here because "no ride linked" is the state a
#: mislinked session has to be able to return to. `link_activity` only ever
#: re-links to another real ride, so a session auto-linked to the wrong one and
#: actually missed could never be told apart from one that was ridden: the week
#: dropped it from both deviation lists at once.
CLEARABLE_PLANNED_FIELDS = ("linked_activity_id", "note")
#: `update_planned_workout`'s storage columns, named back for `updated_fields`
#: (see `training.caller_fields`).
_PLANNED_STORAGE_COLUMNS: dict[str, str | None] = {
    "spec_json": "spec",
    "warnings_json": None,
    "pre_link_status": None,
}
FTP_METHODS = (
    "stated",
    "20min_test",
    "ramp_test",
    "8min_test",
    "garmin_profile",
    "estimated",
    "race",
    "other",
)
HR_METHODS = ("stated", "lab_test", "field_test", "garmin_profile", "estimated", "other")
SPORTS = ("cycling", "running", "swimming", "other")

# Plausibility limits. Outside these a value is far more likely to be the wrong
# unit or the wrong field than a real measurement, and storing it would poison
# every zone and every load figure computed afterwards. `WEIGHT_LIMITS_KG` lives
# in `training` (the nutrition layer's goal weights share it) and is imported above.
# Above this a weight is worth querying as a possible pounds figure. It is a
# question, not a limit: the two ranges genuinely overlap for adults.
POUNDS_SUSPICION_KG = 120.0
HR_LIMITS = (25, 240)
HEIGHT_LIMITS_CM = (100.0, 250.0)
BIRTH_YEAR_FLOOR = 1900

_ACTIVITY_OUT_FIELDS = (
    "id",
    "garmin_activity_id",
    "name",
    "sport",
    "sub_sport",
    "start_time_utc",
    "start_time_local",
    "local_date",
    "duration_s",
    "moving_duration_s",
    "distance_m",
    "elevation_gain_m",
    "avg_hr",
    "max_hr",
    "avg_power",
    "max_power",
    "normalized_power",
    "calories",
    "source",
    "rpe",
    "feel",
    "note",
    "imported_at",
)

# The fields an import writes. Everything else on the row — the subjective
# layer, the local id — belongs to this server, not to Garmin.
_IMPORT_FIELDS = (
    "name",
    "sport",
    "sub_sport",
    "start_time_utc",
    "start_time_local",
    "local_date",
    "duration_s",
    "moving_duration_s",
    "distance_m",
    "elevation_gain_m",
    "avg_hr",
    "max_hr",
    "avg_power",
    "max_power",
    "normalized_power",
    "calories",
    "source",
)

#: The activity columns every read needs. Naming them keeps `raw_json` — the
#: whole Garmin payload, by far the largest column — out of queries that return
#: hundreds of rows and never look at it. Every read of an activity row uses
#: this one list: a query that names a narrower set silently hands `None` back
#: through `_project` for whatever it left out, which is a wrong value wearing
#: the shape of a real one. A test pins that it covers `_IMPORT_FIELDS`.
_ACTIVITY_SELECT = ", ".join(_ACTIVITY_OUT_FIELDS)

_LAP_OUT_FIELDS = (
    "lap_index",
    "duration_s",
    "moving_duration_s",
    "distance_m",
    "avg_power",
    "max_power",
    "normalized_power",
    "avg_hr",
    "max_hr",
    "avg_cadence",
    "elevation_gain_m",
)


class CoachError(ValueError):
    """A refusal with a reason the caller can act on."""


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------


def _project(row: sqlite3.Row | dict, fields: tuple[str, ...]) -> dict:
    source = row if isinstance(row, dict) else _dict(row) or {}
    return {field: source.get(field) for field in fields}


#: The fields on an activity row where a stored 0 or negative means "not
#: measured" rather than "measured as zero" — the same list the import folds at
#: write time (`training.PLACEHOLDER_ZERO_FIELDS`). Only `distance_m` and
#: `elevation_gain_m` stay raw: nothing computes from them and a trainer ride's
#: 0 there is real. `calories` is guarded because its only computing reader
#: (`nutrition._day_type_and_training_from_rows`) already reads it through
#: `_positive`, so a stored 0 and a None mean the same thing.
_ACTIVITY_GUARDED_FIELDS = PLACEHOLDER_ZERO_FIELDS
#: The raw-by-design activity fields, read through `finite_or_none` instead.
_ACTIVITY_RAW_FIELDS = ("distance_m", "elevation_gain_m")


def _activity_out(row: sqlite3.Row | dict) -> dict:
    """An activity row projected through `_ACTIVITY_OUT_FIELDS`, with every
    guarded field routed through `_positive` and its flags recomputed fresh.

    `_project` alone hands back whatever is stored, including a placeholder
    `duration_s: 0` or `avg_power: -50` from a payload with no meter, strap or
    readable duration on that channel — read raw at a display surface, those
    sit next to a null TSS or print as "00:00"/"-1:59:00" in a summary
    sentence as if they were real. Every `_project(row, _ACTIVITY_OUT_FIELDS)`
    call site uses this instead, so the guard cannot be applied at some and
    missed at others.

    `flags` is derived from this projection via `row_flags` on every read, so
    the flags and the nulled fields below tell one story about one row even
    when the row carries a placeholder from before the import fold or from an
    older export. The `flags_json` column is legacy and unread; no code path
    writes it.
    """
    out = _project(row, _ACTIVITY_OUT_FIELDS)
    out["flags"] = row_flags(out)
    for field in _ACTIVITY_GUARDED_FIELDS:
        out[field] = _positive(out.get(field))
    # Raw by design, but never non-finite: `Infinity` is not JSON.
    for field in _ACTIVITY_RAW_FIELDS:
        out[field] = finite_or_none(out.get(field))
    return out


#: The fields on a lap row where a stored 0 or negative means "not measured"
#: — `PLACEHOLDER_ZERO_FIELDS` less `calories`, which laps do not carry.
#: `distance_m`/`elevation_gain_m` stay raw: a stored 0 there can be a real
#: trainer datum. `avg_cadence` is left raw on purpose too: a 0 there is the same kind of
#: placeholder as the others, but cadence is not part of compliance scoring or
#: any TSS method, so nothing downstream reads it as a measurement — there is
#: no confident-wrong-number surface for it to sit next to.
_LAP_GUARDED_FIELDS = tuple(field for field in PLACEHOLDER_ZERO_FIELDS if field != "calories")
#: The raw-by-design lap fields, read through `finite_or_none` instead.
_LAP_RAW_FIELDS = ("distance_m", "elevation_gain_m", "avg_cadence")


def _lap_out(row: sqlite3.Row | dict) -> dict:
    """A lap row projected through `_LAP_OUT_FIELDS`, with every guarded
    field routed through `_positive` first — the lap-level twin of
    `_activity_out`. A lap carrying `duration_s: 0` or `avg_hr: -150` from a
    payload with no meter, strap or readable duration on that channel would
    otherwise be echoed verbatim at a display surface, next to a null TSS or
    a compliance verdict, as if it were a real number.
    """
    out = _project(row, _LAP_OUT_FIELDS)
    for field in _LAP_GUARDED_FIELDS:
        out[field] = _positive(out.get(field))
    # Raw by design, but never non-finite: `Infinity` is not JSON.
    for field in _LAP_RAW_FIELDS:
        out[field] = finite_or_none(out.get(field))
    return out


def _stage_text(updates: dict[str, Any], fields: dict[str, Any]) -> list[str]:
    """Stage free-text fields for an UPDATE. Blank means "leave it alone".

    One rule for every `_text`-coerced update field, because they all had the
    same hole: `if value is not None` admits `""`, `_text("")` returns None, and
    the UPDATE writes NULL over what is stored. An empty form field erased a
    race debrief — the one part of that record still useful a year later — and
    the empty-updates guard could not see it, because `updates` was not empty.

    So a blank is never an instruction to erase: the field is skipped and the
    caller is told which, by name. Omitted and blank now mean the same thing,
    which is the only pair of meanings that cannot silently destroy text.

    Returns the names that were given blank, for `_blank_text_note`.
    """
    blanked = []
    for key, value in fields.items():
        if value is None:
            continue
        text = _text(value)
        if text is None:
            blanked.append(key)
            continue
        updates[key] = text
    return blanked


def _stage_clear(
    updates: dict[str, Any],
    clear: Any,
    clearable: tuple[str, ...],
    blanked: list[str] | None = None,
) -> list[str]:
    """Stage an explicit erase of the named fields. The only path to a NULL.

    Blank text means "leave it alone", which is what stops a stray empty form
    field destroying a debrief — but it left no way at all to retire a stored
    note that has stopped being true. A healed injury in `constraints` then
    routes every future plan around an injury that is over, and the alternative
    the coach reaches for — writing "none" — is a constraint string downstream
    reads as real.

    So the erase is a verb rather than a magic value: `clear=["constraints"]`
    says it explicitly, and `cleared_fields` in the response says it happened.
    A field this tool does not own is a refusal, raised, because a caller who
    names the wrong one is trying to erase something and must not be told it
    worked.

    Not only text. The criterion each tool's clearable set encodes is that
    empty is a state the record can be in: a race with no finish time and no
    ride linked, a planned session nothing is linked to. Those had the same gap
    the notes did — `link_activity` re-links but never unlinks, so a session
    auto-linked to the wrong ride could not be returned to "not ridden".
    """
    if clear is None:
        return []
    # A bare name is taken as a one-element list. The tool signatures say
    # `str | list[str]` for the same reason: pydantic will not coerce a scalar
    # to a list, so a spelling this layer accepts but the schema rejects is a
    # tool that behaves differently depending on which side you call it from.
    names = [clear] if isinstance(clear, str) else clear
    if not isinstance(names, (list, tuple)):
        raise CoachError(f"clear must be a list of field names, got {type(clear).__name__}")
    cleared: list[str] = []
    for name in names:
        key = str(name).strip()
        if key not in clearable:
            raise CoachError(
                f"cannot clear {key!r} here — this tool clears {list(clearable)}. Nothing was "
                "changed."
            )
        if updates.get(key) is not None:
            # Both an erase and a replacement for one field, in one call. There
            # is no reading of that which is not a mistake, and guessing which
            # half was meant would either destroy the value or ignore an
            # explicit instruction to destroy it.
            raise CoachError(
                f"{key} was given both a new value and a request to clear it. Pass one or the "
                "other. Nothing was changed."
            )
        updates[key] = None
        cleared.append(key)
        if blanked is not None and key in blanked:
            # Blank *and* cleared is not a contradiction — the blank was a
            # no-op and the clear is the instruction — but reporting the field
            # as ignored beside a `cleared_fields` naming it would be a
            # response arguing with itself.
            blanked.remove(key)
    return sorted(set(cleared))


def _fold_result_clear_aliases(clear: Any) -> Any:
    """`finish_time_s` -> `finish_time` in a `clear` argument, shape preserved.

    Anything that is not a str or a list/tuple is returned untouched so
    `_stage_clear` still owns that refusal, as it does an unknown name.
    """
    names = [clear] if isinstance(clear, str) else clear
    if not isinstance(names, (list, tuple)):
        return clear
    return [_RESULT_CLEAR_ALIASES.get(str(name).strip(), name) for name in names]


def _blank_phrase(blanked: list[str]) -> str:
    """ "note was given empty" — the clause both blank answers open with.

    Shape-neutral on purpose: "empty text" reads wrong for `aliases`, which is
    a list, not text — a caller who passes `aliases=[]` and reads "given as
    empty text" back has no reason to think the tool understood what they
    sent.
    """
    names = ", ".join(sorted(blanked))
    return f"{names} {_agree(len(blanked), 'was')} given empty"


def _clear_notes(cleared: list[str], blanked: list[str], clearable: tuple[str, ...]) -> dict:
    """Everything an update has to say about the empty values it was given.

    One call per tool rather than two. The pair was threaded by hand into every
    update tool, and `_blank_text_note`'s `clearable` argument had a default
    that existed only for a future caller to forget — at which point a blank
    field would stop being told how to erase itself, in one tool and not the
    others.
    """
    return {**_cleared_note(cleared), **_blank_text_note(blanked, clearable)}


def _blank_text_note(blanked: list[str], clearable: tuple[str, ...]) -> dict:
    """What a blank field did — nothing — said out loud rather than silently."""
    if not blanked:
        return {}
    erasable = [name for name in sorted(blanked) if name in clearable]
    how = (
        f" To erase {'it' if len(erasable) == 1 else 'them'}, pass clear={erasable!r}."
        if erasable
        else ""
    )
    return {
        "ignored_blank_fields": sorted(blanked),
        "ignored_blank_note": (
            f"{_blank_phrase(blanked)}, which is not an instruction to erase what is stored, "
            f"so the stored value was left unchanged. Pass the corrected value to replace it.{how}"
        ),
    }


def _cleared_note(cleared: list[str]) -> dict:
    """The erase, reported by name — a NULL nobody can see is a NULL nobody meant."""
    if not cleared:
        return {}
    return {
        "cleared_fields": cleared,
        "cleared_note": (
            f"{', '.join(cleared)} {_agree(len(cleared), 'was')} erased and now "
            f"{_agree(len(cleared), 'hold')} nothing. This is the only way to empty a "
            "stored field; a blank value is ignored."
        ),
    }


def _nothing_given(blanked: list[str], hint: str) -> str:
    """The refusal for an update call that carried nothing usable."""
    if not blanked:
        return hint
    return (
        f"{_blank_phrase(blanked)}, which never overwrites a stored value, so there is "
        f"nothing to do. {hint}"
    )


def _today(value: str | None = None) -> date:
    """The reference "today", explicit when given.

    Every tool that needs one takes it as an argument. A plan is read and
    written across timezones and after midnight, and "the server's today" is
    not always the athlete's — nor is it reproducible in a test.
    """
    return parse_date(value, "today") if value else date.today()


def _check_range(value: float, limits: tuple[float, float], what: str, unit: str) -> None:
    low, high = limits
    if not (low <= value <= high):
        raise CoachError(
            f"{what} of {value:g} {unit} is outside {low:g}-{high:g} {unit} — refusing to "
            f"store it. Check the units; a wrong {what} silently rescales every zone and "
            f"every training-load number computed from it."
        )


def _non_negative(value: Any, what: str) -> float:
    """A distance or elevation cannot be negative; `_check_range` talks about zones and units,
    which is the wrong message for a field that just needs a floor. Shared by `add_event` and
    `update_event` so their two copies of the same check cannot drift apart. Takes the value
    as given and coerces it here, so an in-process caller's refusal quotes what was sent
    (`'-1'`), not the float it became. Over MCP the typed `float` parameter has already
    coerced it, so the wire sees `got -1.0`."""
    number = _real_number(value, what)
    if number < 0:
        raise CoachError(f"{what} must be at least 0, got {value!r}")
    return number


def _one_of(value: str | None, allowed: tuple[str, ...], what: str) -> str | None:
    """See `training.one_of`: case-insensitive, returns the stored spelling."""
    try:
        return _training_one_of(value, allowed, what)
    except ValueError as exc:
        raise CoachError(str(exc)) from exc


def _whole_number(value: Any, what: str) -> int:
    """See `training.whole_number`: a genuine whole number, or a `CoachError`
    naming the field and the value exactly as given."""
    try:
        return _training_whole_number(value, what)
    except ValueError as exc:
        raise CoachError(str(exc)) from exc


def _row_id(value: Any, what: str) -> int:
    """See `training.row_id`: a value that can be a row id, or a `CoachError`
    naming the field and the value exactly as given."""
    try:
        return _training_row_id(value, what)
    except ValueError as exc:
        raise CoachError(str(exc)) from exc


def _real_number(value: Any, what: str) -> float:
    """See `training.real_number`: a genuine number, or a `CoachError` naming
    the field — never the bare `TypeError` that `float()` raises on a list,
    which is the one exception `_coach`'s catch tuple does not hold."""
    try:
        return _training_real_number(value, what)
    except ValueError as exc:
        raise CoachError(str(exc)) from exc


def _ensure_athlete(conn: sqlite3.Connection, athlete_id: int) -> dict:
    """The athlete row, created empty if this is the first call.

    Reading the profile is the onboarding entry point, so it has to work before
    anything has been said — an empty row with a full `gaps` list is the
    interview.
    """
    row = conn.execute("SELECT * FROM athlete WHERE athlete_id = ?", (athlete_id,)).fetchone()
    if row is None:
        stamp = now_utc()
        conn.execute(
            "INSERT INTO athlete (athlete_id, created_at, updated_at) VALUES (?, ?, ?)",
            (athlete_id, stamp, stamp),
        )
        row = conn.execute("SELECT * FROM athlete WHERE athlete_id = ?", (athlete_id,)).fetchone()
    return _dict(row) or {}


#: Dated history tables. Named here rather than interpolated from a caller's
#: argument, so a table name in a query is always one of these.
_HISTORY_TABLES = ("ftp_history", "weight_history", "hr_history")


def _load_history(conn: sqlite3.Connection, athlete_id: int, table: str) -> list[dict]:
    """Every entry in one dated history table, oldest first.

    Loaded whole. These tables hold one row per FTP test, weigh-in or HR entry
    — tens of rows for a serious athlete after years — so reading one once per
    request costs less than the per-activity queries it replaces: scoring a
    season used to issue up to eight indexed lookups per ride, for the same
    handful of rows every time.
    """
    if table not in _HISTORY_TABLES:
        raise CoachError(f"unknown history table {table!r}")
    return [
        _dict(row) or {}
        for row in conn.execute(
            f"SELECT * FROM {table} WHERE athlete_id = ? ORDER BY effective_date, id",
            (athlete_id,),
        )
    ]


def _resolve_rows(rows: list[dict], as_of: str | None, column: str | None = None) -> dict | None:
    """The entry in effect on `as_of`, from an oldest-first list.

    One resolver for every dated figure, because the rule is the same for all
    of them and two copies of it drift: the latest entry at or before the date,
    else — when the date precedes all of them — the earliest, flagged
    `extrapolated_backwards`.

    That fallback is deliberate. A ride from before the first recorded FTP has
    to be scored against *something*; refusing makes it vanish out of CTL,
    which reads as a rest week that never happened. The flag says the number is
    a guess about an athlete who was probably fitter or less fit than it says.

    `column` restricts the search to entries where that field is set, which is
    what lets a lone resting-HR entry sit in the table without shadowing the
    threshold recorded before it.
    """
    candidates = [row for row in rows if column is None or row.get(column) is not None]
    if not candidates:
        return None
    in_effect = [row for row in candidates if as_of is None or row["effective_date"] <= as_of]
    if in_effect:
        return {**in_effect[-1], "extrapolated_backwards": False}
    return {**candidates[0], "extrapolated_backwards": True}


class History:
    """The athlete's dated figures, read once and resolved in memory.

    Build one at the top of any tool that scores more than a single activity.
    The alternative — resolving from the database per ride — is what turns a
    loop over a season into thousands of queries for the same forty rows.

    Each table is read on first use and kept, so asking for one figure costs
    one query rather than three: `get_zones` never looks at weight, `log_hr`
    never looks at FTP, and eagerly loading all three made every one of them
    pay for the other two. The connection has to outlive the object — every
    caller builds it inside its own `with open_db()`.
    """

    def __init__(self, conn: sqlite3.Connection, athlete_id: int) -> None:
        self._conn = conn
        self._athlete_id = athlete_id
        self._rows: dict[str, list[dict]] = {}

    def rows(self, table: str) -> list[dict]:
        """Every entry in one dated history table, read once and kept."""
        if table not in self._rows:
            self._rows[table] = _load_history(self._conn, self._athlete_id, table)
        return self._rows[table]

    @property
    def ftp_rows(self) -> list[dict]:
        return self.rows("ftp_history")

    @property
    def weight_rows(self) -> list[dict]:
        return self.rows("weight_history")

    @property
    def hr_rows(self) -> list[dict]:
        return self.rows("hr_history")

    def ftp(self, on_date: str | None) -> dict | None:
        """The FTP in effect on a date. See `resolve_ftp` for why it is dated."""
        return _resolve_rows(self.ftp_rows, on_date)

    def weight(self, on_date: str | None) -> dict | None:
        return _resolve_rows(self.weight_rows, on_date)

    def latest(self, table: str, on_date: str | None) -> dict | None:
        """The most recent entry in one table at or before `on_date`, no backwards guess.

        "What was on file then", where None means nothing was — as against
        `ftp`/`weight`, which extrapolate backwards so a ride from before the
        first entry can still be scored.
        """
        resolved = _resolve_rows(self.rows(table), on_date)
        if resolved is None or resolved["extrapolated_backwards"]:
            return None
        return {key: value for key, value in resolved.items() if key != "extrapolated_backwards"}

    def hr(self, on_date: str | None) -> dict | None:
        """The HR figures in effect on a date, each resolved on its own.

        Threshold, maximum and resting are resolved **per field**, not by
        taking the latest row wholesale. `log_hr` accepts any subset — logging
        a resting HR on its own is a normal thing to do — and a row-at-a-time
        resolution would let that entry shadow the threshold recorded six
        months earlier. The athlete would then be told they have no threshold
        HR on file, and every no-power ride would stop being scored, because
        they mentioned their morning pulse.

        When only a maximum HR is known, threshold is estimated at 92% of it
        and flagged `threshold_hr_estimated`. That estimate is wide — measured
        LTHR lands either side of it routinely — so anything computed from it
        is a direction, not a measurement.
        """
        fields = {
            column: _resolve_rows(self.hr_rows, on_date, column)
            for column in ("threshold_hr", "max_hr", "resting_hr")
        }
        if not any(fields.values()):
            return None

        entry: dict[str, Any] = {
            column: (row[column] if row else None) for column, row in fields.items()
        }
        # Each figure keeps the date of the entry it actually came from; one
        # effective_date across three fields from three different days would be
        # a provenance claim that is not true.
        entry["effective_dates"] = {
            column: (row["effective_date"] if row else None) for column, row in fields.items()
        }
        entry["extrapolated_backwards"] = any(
            row["extrapolated_backwards"] for row in fields.values() if row
        )

        if entry.get("threshold_hr"):
            entry["threshold_hr_estimated"] = False
        elif entry.get("max_hr"):
            entry["threshold_hr"] = round(entry["max_hr"] * LTHR_FROM_MAX_HR)
            entry["threshold_hr_estimated"] = True
        else:
            entry["threshold_hr_estimated"] = False
        return entry


def _latest(
    conn: sqlite3.Connection, table: str, athlete_id: int, as_of: str | None
) -> dict | None:
    """`History.latest` for a caller that wants one figure and holds no History."""
    return History(conn, athlete_id).latest(table, as_of)


def _row_by_id(conn: sqlite3.Connection, table: str, row_id: int | None) -> dict | None:
    """Read back exactly the row that was just written.

    Not `_latest`. A backdated entry — "my FTP test was actually three weeks
    ago" — is a normal thing to log, and re-reading by date returns a different
    row than the one just inserted. The write would then report someone else's
    numbers as what it stored, which is the one thing a write is supposed to be
    trustworthy about.
    """
    if row_id is None:
        return None
    if table not in _HISTORY_TABLES:
        raise CoachError(f"unknown history table {table!r}")
    return _dict(conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone())


def _dated_write_outcome(
    conn: sqlite3.Connection,
    table: str,
    athlete_id: int,
    effective_date: str,
    row_id: int,
    column: str | None = None,
) -> dict:
    """What a just-written dated entry means: does it govern today, what did it replace?

    Shared by all three loggers, because a backdated entry is a normal
    correction in every one of them and only `log_ftp` used to say so. Being
    handed today's W/kg after logging last month's weigh-in, or zones that are
    not in force after logging a threshold from March, is the same defect
    wearing different units.

    `column` narrows both questions to one field, which is what HR needs: a
    backdated resting HR supersedes nothing about the threshold.
    """
    return _write_outcome(_load_history(conn, athlete_id, table), effective_date, row_id, column)


def _write_outcome(
    rows: list[dict], effective_date: str, row_id: int, column: str | None = None
) -> dict:
    """`_dated_write_outcome` over rows already in hand — log_hr asks three times."""
    others = [
        row
        for row in rows
        if row["id"] != row_id and (column is None or row.get(column) is not None)
    ]
    later = [row for row in others if (row["effective_date"], row["id"]) > (effective_date, row_id)]
    earlier = [row for row in others if row["effective_date"] <= effective_date]
    return {
        "is_current": not later,
        "superseded_by": later[0] if later else None,
        "previous": earlier[-1] if earlier else None,
    }


def resolve_ftp(conn: sqlite3.Connection, athlete_id: int, on_date: str | None) -> dict | None:
    """The FTP in effect on `on_date` — the latest entry dated at or before it.

    This is the whole reason `ftp_history` is a table and not a column. Scoring
    a March ride against a July FTP inflates nothing and deflates everything:
    the same watts against a bigger number is a smaller IF, so a block of
    training silently shrinks the moment the athlete tests better.

    A ride *before* the first recorded FTP falls back to that earliest entry,
    flagged `extrapolated_backwards` — see `_resolve_rows`.

    Scoring more than one activity? Build a `History` once instead; this reads
    the table on every call.
    """
    return _resolve_rows(_load_history(conn, athlete_id, "ftp_history"), on_date)


def resolve_hr(conn: sqlite3.Connection, athlete_id: int, on_date: str | None) -> dict | None:
    """The HR figures in effect on `on_date`. See `History.hr`.

    Reads `hr_history` once. Fine for a single call; build a `History` and keep
    it where more than one figure, or more than one date, is wanted.
    """
    return History(conn, athlete_id).hr(on_date)


def _find_activity(
    conn: sqlite3.Connection,
    athlete_id: int,
    activity_id: int | None = None,
    garmin_activity_id: str | int | None = None,
) -> dict:
    """One activity by local id or Garmin id, or a refusal naming what was searched."""
    if activity_id is not None:
        activity_id = _row_id(activity_id, "activity_id")
        row = conn.execute(
            "SELECT * FROM activities WHERE id = ? AND athlete_id = ?", (activity_id, athlete_id)
        ).fetchone()
        if row is None:
            raise CoachError(f"no stored activity with id {activity_id}")
        return _dict(row) or {}
    if garmin_activity_id is not None:
        key = str(garmin_activity_id).strip()
        row = conn.execute(
            "SELECT * FROM activities WHERE garmin_activity_id = ? AND athlete_id = ?",
            (key, athlete_id),
        ).fetchone()
        if row is None:
            raise CoachError(
                f"no stored activity with garmin_activity_id {key!r} — import it first with "
                "import_activities"
            )
        return _dict(row) or {}
    raise CoachError("pass either activity_id or garmin_activity_id")


def _activity_load(history: History, activity: dict) -> Load:
    """Score one activity against the figures in effect on its own date.

    Takes a `History` rather than a connection: every caller scores a list, and
    resolving from the database per ride issued the same handful of lookups
    over and over for the same forty rows.
    """
    on_date = activity.get("local_date")
    ftp = history.ftp(on_date)
    hr = history.hr(on_date)
    load = compute_activity_load(
        activity,
        ftp["value_watts"] if ftp else None,
        hr.get("threshold_hr") if hr else None,
        bool(hr and hr.get("threshold_hr_estimated")),
    )
    if ftp and ftp.get("extrapolated_backwards") and load.method.startswith("power"):
        load.flags.append("ftp_extrapolated_backwards")
    return load


def _aggregate_load(entries: list[dict]) -> dict:
    """Total the loads in a list of rows, without lying about what went into it.

    Two things a bare `sum(... or 0)` gets wrong, both of which this repo says
    out loud elsewhere and so must not drift here:

    * **A null TSS is not a zero.** It means the ride could not be scored — no
      power, no heart rate, no FTP for that date. Folding it to zero makes a
      week with three unscored rides read as a light week, which is the same
      mistake as treating a rest day and an unmeasured ride alike.
    * **Power TSS and hrTSS are different quantities.** Adding them gives a
      number on the TSS scale that is not a TSS. It is reported, because a
      partial total beats no total, but never without saying what it is made
      of.

    Returns the total plus `scored`, `unscored`, `by_method`, and a warning
    string when the total mixes methods.
    """
    by_method: dict[str, int] = {}
    scored: list[float] = []
    unscored = 0
    for entry in entries:
        load = entry.get("load") or entry
        method = load.get("method", "none")
        by_method[method] = by_method.get(method, 0) + 1
        if load.get("tss") is None:
            unscored += 1
        else:
            scored.append(float(load["tss"]))

    result: dict[str, Any] = {
        "total_tss": round(sum(scored), 1),
        "scored": len(scored),
        "unscored": unscored,
        "by_method": by_method,
    }
    if by_method.get("hr") and (by_method.get("power") or by_method.get("power_avg")):
        result["mixed_methods_warning"] = (
            "This total adds power TSS and hrTSS together. They are different quantities on "
            "the same scale — read it as an order of magnitude, and compare like with like "
            "when judging whether a week was harder than the last."
        )
    if unscored:
        result["unscored_warning"] = _unscored_warning(
            unscored,
            ("activity", "activities"),
            "this total",
            "compute_load says why, per ride.",
        )
    return result


def _unscored_warning(
    count: int,
    noun: tuple[str, str],
    total: str,
    pointer: str,
    ids: list[Any] | None = None,
    understates: str = "the week",
) -> str:
    """The sentence every total says when something in it could not be scored.

    One helper because the planned side of a week, the actual side, and the
    form series say the same thing about the same hole, and a total that
    quietly omits what it could not score reads as a light week — or as
    detraining — rather than as an unmeasured one.
    """
    where = f" (ids {', '.join(str(value) for value in ids)})" if ids else ""
    # `understates` is a subject rather than the object of a relative clause,
    # so the verb agrees whatever the caller passes: "which therefore
    # understates" read as agreeing with `total`, and `get_form`'s plural
    # "these figures" made the sentence ungrammatical.
    return (
        f"{count} {noun[0] if count == 1 else noun[1]} could not be scored{where} and "
        f"contributed nothing to {total}, so {understates} is understated by an unknown "
        f"amount. {pointer}"
    )


def _sport_filter(sport: str | None) -> tuple[list[str], list[Any]]:
    """The WHERE fragment for a sport filter, and its parameters.

    One helper because there are three of these queries and the NULL branch was
    fixed in two of them. A ride imported from a payload with no activity type
    has an *unknown* sport, and a bare `sport = ?` drops it silently — which is
    how a real session turns into a missed-session narrative.
    """
    return ([], []) if sport is None else (["sport = ?"], [sport])


def _scope_by_sport(
    clauses: list[str], params: list[Any], sport: str | None
) -> tuple[list[str], list[Any], list[str], list[Any]]:
    """Splice the sport filter in, keeping the query without it.

    Both halves are needed together every time: the filtered one selects, the
    unfiltered one counts what the filter hid. Snapshotting the clauses before
    the splice and then counting NULL-sport rows was copied verbatim between
    two tools, which is exactly how the NULL-sport branch came to be fixed in
    some of these queries and not others.
    """
    unfiltered_clauses, unfiltered_params = list(clauses), list(params)
    sport_clauses, sport_params = _sport_filter(sport)
    return (
        [*clauses, *sport_clauses],
        [*params, *sport_params],
        unfiltered_clauses,
        unfiltered_params,
    )


def _unknown_sport_count(
    conn: sqlite3.Connection, clauses: list[str], params: list[Any], sport: str | None
) -> int:
    """How many rides in range the sport filter hid because Garmin sent no type."""
    if not sport:
        return 0
    return conn.execute(
        f"SELECT COUNT(*) AS n FROM activities WHERE {' AND '.join(clauses)} AND sport IS NULL",
        params,
    ).fetchone()["n"]


def _unknown_sport_note(count: int) -> dict:
    """What a sport filter hid, said out loud rather than dropped."""
    if not count:
        return {}
    return {
        "excluded_unknown_sport": count,
        "excluded_unknown_sport_note": (
            f"{_plural(count, 'activity')} in this range {_agree(count, 'carry')} no sport "
            f"from Garmin and {_agree(count, 'is')} not in this result. That is training that "
            "happened; drop the sport filter to see it."
        ),
    }


def _spec_of(row: dict) -> dict:
    return json.loads(row["spec_json"])


def _planned_summary(row: dict) -> dict:
    """A stored planned workout, with the session read back out of its spec."""
    out = {
        "id": row["id"],
        "scheduled_date": row["scheduled_date"],
        "status": row["status"],
        "pushed_to": row["pushed_to"],
        "linked_activity_id": row["linked_activity_id"],
        "note": row["note"],
        "spec": _spec_of(row),
        "warnings": json.loads(row["warnings_json"]) if row.get("warnings_json") else [],
    }
    try:
        workout = load_spec(out["spec"])
    except SpecError as exc:
        out["spec_errors"] = exc.errors
        out["summary"] = "stored spec no longer validates"
        return out
    metrics = compute_metrics(workout)
    out["name"] = workout.name
    out["summary"] = (
        f"{workout.name} — {format_duration(metrics.total_seconds)} · "
        f"IF {metrics.intensity_factor:.2f} · TSS {metrics.tss:.0f}"
    )
    out["planned_seconds"] = metrics.total_seconds
    out["planned_tss"] = round(metrics.tss, 1)
    out["table"] = describe(workout)
    out["spec_digest"] = payload_digest(out["spec"])
    return out


# --------------------------------------------------------------------------
# profile and history
# --------------------------------------------------------------------------

_GAP_REASONS = {
    "display_name": "what to call the athlete when writing a plan",
    "height_cm": "context for weight; not used in any computation here",
    "birth_year": "age-based HR estimates, how much recovery a block needs, and BMR",
    "gender": "the Mifflin-St Jeor BMR every calorie target is built on — the male and female constants differ by 166 kcal/day, so it cannot be guessed",
    "availability": "how many sessions a week fit, and which day the long ride goes on",
    "equipment": "whether indoor sessions are possible, and whether power is measured at all",
    "constraints": "injuries, travel, work patterns — what the plan must route around",
    "ftp": "every power target and every power-based training-load number",
    "weight": "W/kg, which is what a hilly event is actually decided on",
    "threshold_hr": "heart-rate targets, and load for any ride recorded without power",
    "max_hr": "a fallback threshold estimate when no threshold test exists",
    "resting_hr": "a baseline for reading fatigue from morning HR",
    "objective": "the event the plan is anchored to; without one there is nothing to build toward",
}


def get_profile(athlete_id: int = DEFAULT_ATHLETE_ID) -> dict:
    """The athlete record, the current dated figures, and what is still unknown."""
    with open_db() as conn:
        athlete = _ensure_athlete(conn, athlete_id)
        # One History for all three figures: three tables, three queries.
        history = History(conn, athlete_id)
        ftp = history.latest("ftp_history", None)
        weight = history.latest("weight_history", None)
        # Per-field, so a lone resting-HR entry does not read as "no threshold
        # on file" and reopen a gap that was closed months ago.
        hr = history.hr(None)
        events = conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE athlete_id = ? AND status = 'upcoming'",
            (athlete_id,),
        ).fetchone()["n"]
        activities = conn.execute(
            "SELECT COUNT(*) AS n FROM activities WHERE athlete_id = ?", (athlete_id,)
        ).fetchone()["n"]

    gaps: list[dict] = []
    for field in (
        "display_name",
        "height_cm",
        "birth_year",
        "gender",
        "availability",
        "equipment",
    ):
        if not athlete.get(field):
            gaps.append({"field": field, "matters_for": _GAP_REASONS[field]})
    if not ftp:
        gaps.append({"field": "ftp", "matters_for": _GAP_REASONS["ftp"]})
    if not weight:
        gaps.append({"field": "weight", "matters_for": _GAP_REASONS["weight"]})
    # `resolve_hr` substitutes 92% of max HR for a missing threshold, so testing
    # the resolved dict closed this gap the moment a max HR existed — the
    # athlete was never asked for a measured LTHR again, and every no-power
    # ride's load stayed pinned to the estimate.
    if not hr or not hr.get("threshold_hr") or hr.get("threshold_hr_estimated"):
        reason = _GAP_REASONS["threshold_hr"]
        if hr and hr.get("threshold_hr_estimated"):
            reason = (
                f"{reason} — currently estimated at {hr['threshold_hr']} bpm from max HR, "
                "which is wide enough to be worth replacing with a measured figure"
            )
        gaps.append({"field": "threshold_hr", "matters_for": reason})
    if not hr or not hr.get("max_hr"):
        gaps.append({"field": "max_hr", "matters_for": _GAP_REASONS["max_hr"]})
    if not events:
        gaps.append({"field": "objective", "matters_for": _GAP_REASONS["objective"]})

    watts_per_kg = None
    if ftp and weight and weight["value_kg"]:
        watts_per_kg = round(ftp["value_watts"] / weight["value_kg"], 2)

    return {
        "athlete": {
            key: athlete.get(key)
            for key in (
                "athlete_id",
                "display_name",
                "height_cm",
                "birth_year",
                "gender",
                "availability",
                "equipment",
                "constraints",
                "updated_at",
            )
        },
        "ftp": ftp,
        "weight": weight,
        "hr": hr,
        "watts_per_kg": watts_per_kg,
        "upcoming_events": events,
        "stored_activities": activities,
        "gaps": gaps,
        "gaps_note": (
            "Each gap is a field with nothing on file. Ask about them conversationally, a "
            "few at a time, and store the answers as they arrive — an empty profile is the "
            "start of an interview, not an error."
        ),
    }


def update_profile(
    display_name: str | None = None,
    height_cm: float | None = None,
    birth_year: int | None = None,
    gender: str | None = None,
    availability: str | None = None,
    equipment: str | None = None,
    constraints: str | None = None,
    clear: list[str] | None = None,
    athlete_id: int = DEFAULT_ATHLETE_ID,
) -> dict:
    """Set any subset of the athlete fields. Omitted fields are left alone.

    So is a field given as empty text: blank never overwrites a stored value,
    and the response names any field ignored for that reason. `clear=[...]` is
    the explicit erase — `clear=["constraints"]` when the injury heals — and
    writing "none" instead leaves a constraint string downstream reads as real.
    See `_stage_clear` for why the erase is a verb.
    """
    updates: dict[str, Any] = {}
    if height_cm is not None:
        height = _real_number(height_cm, "height_cm")
        _check_range(height, HEIGHT_LIMITS_CM, "height", "cm")
        updates["height_cm"] = height
    if birth_year is not None:
        # birth_year=[1] was a bare TypeError escaping _coach; a non-integral
        # float truncated silently onto a plausible year. Same shared guard.
        year = _whole_number(birth_year, "birth_year")
        if not (BIRTH_YEAR_FLOOR <= year <= date.today().year):
            raise CoachError(f"birth_year of {year} is not a year an athlete was born in")
        updates["birth_year"] = year
    if gender is not None:
        # Only ever asked for because Mifflin-St Jeor needs it; `other` takes
        # the midpoint of its two constants, and the nutrition layer flags
        # every target computed that way as the compromise it is.
        updates["gender"] = _one_of(gender, GENDERS, "gender")
    blanked = _stage_text(
        updates,
        {
            "display_name": display_name,
            "availability": availability,
            "equipment": equipment,
            "constraints": constraints,
        },
    )
    cleared = _stage_clear(updates, clear, CLEARABLE_PROFILE_FIELDS, blanked)

    if not updates:
        raise CoachError(_nothing_given(blanked, "nothing to update — pass at least one field"))

    with open_db() as conn:
        _ensure_athlete(conn, athlete_id)
        assignments = ", ".join(f"{key} = ?" for key in updates)
        conn.execute(
            f"UPDATE athlete SET {assignments}, updated_at = ? WHERE athlete_id = ?",
            (*updates.values(), now_utc(), athlete_id),
        )
        row = conn.execute("SELECT * FROM athlete WHERE athlete_id = ?", (athlete_id,)).fetchone()
    return {
        "updated_fields": caller_fields(updates, {}),
        "athlete": _dict(row),
        **_clear_notes(cleared, blanked, CLEARABLE_PROFILE_FIELDS),
    }


def log_ftp(
    value_watts: float | None = None,
    twenty_min_watts: float | None = None,
    effective_date: str | None = None,
    method: str | None = None,
    note: str | None = None,
    athlete_id: int = DEFAULT_ATHLETE_ID,
) -> dict:
    """Append a dated FTP. Give either the FTP itself or a 20-minute test result."""
    if (value_watts is None) == (twenty_min_watts is None):
        raise CoachError(
            "give exactly one of value_watts (the FTP) or twenty_min_watts (the best "
            "20-minute average, which is multiplied by 0.95)"
        )

    derived_note = _text(note)
    if twenty_min_watts is not None:
        raw = _real_number(twenty_min_watts, "twenty_min_watts")
        _check_range(raw, (50, 800), "20-minute power", "W")
        value = round(raw * TWENTY_MINUTE_FACTOR)
        method = method or "20min_test"
        detail = f"{raw:g} W for 20 min x {TWENTY_MINUTE_FACTOR} = {value} W"
        derived_note = f"{derived_note} ({detail})" if derived_note else detail
    else:
        value = round(_real_number(value_watts, "value_watts"))
        method = method or "stated"

    _check_range(value, FTP_PLAUSIBLE_W, "FTP", "W")
    method = _one_of(method, FTP_METHODS, "method")
    when = parse_date(effective_date, "effective_date") if effective_date else date.today()

    warnings: list[str] = []
    if not (FTP_USUAL_W[0] <= value <= FTP_USUAL_W[1]):
        warnings.append(f"{value} W is an unusual FTP — stored as given, but worth confirming")

    with open_db() as conn:
        _ensure_athlete(conn, athlete_id)
        cursor = conn.execute(
            "INSERT INTO ftp_history (athlete_id, value_watts, effective_date, method, note, "
            "recorded_at) VALUES (?, ?, ?, ?, ?, ?)",
            (athlete_id, value, when.isoformat(), method, derived_note, now_utc()),
        )
        row_id = cursor.lastrowid
        stored = _row_by_id(conn, "ftp_history", row_id)
        outcome = _dated_write_outcome(
            conn, "ftp_history", athlete_id, when.isoformat(), row_id or 0
        )

    result: dict[str, Any] = {
        "stored": stored,
        "zones": power_zones(value),
        "zones_apply_from": when.isoformat(),
        "is_current": outcome["is_current"],
        "warnings": warnings,
    }
    previous = outcome["previous"]
    if previous and previous["value_watts"] != value:
        delta = value - previous["value_watts"]
        result["change"] = (
            f"{previous['value_watts']} W ({previous['effective_date']}) -> {value} W "
            f"({when.isoformat()}), {delta:+d} W"
        )
    superseded = outcome["superseded_by"]
    if superseded:
        # Backdated. The zones above are the ones this entry establishes, which
        # are not today's — saying otherwise would have the athlete training to
        # a number that a later test already replaced.
        result["note"] = _backdated_note(
            when.isoformat(),
            f"{superseded['value_watts']} W",
            superseded["effective_date"],
            "today's zones are unchanged",
        )
    elif result.get("change"):
        result["note"] = (
            "Zones have moved. Any planned workout written in watts against the old FTP "
            "now targets a different percentage — re-render before pushing it, and "
            "recheck the targets in this week's plan."
        )
    return result


def _backdated_note(effective_date: str, later_value: str, later_date: str, unchanged: str) -> str:
    """The same sentence for every dated logger, with the units filled in."""
    return (
        f"This entry is backdated: {later_value} ({later_date}) still applies from that date "
        f"onward, so {unchanged}. What it does change is how the window from {effective_date} "
        f"to {later_date} is read — recompute with compute_load if that matters."
    )


def log_weight(
    value_kg: float,
    effective_date: str | None = None,
    note: str | None = None,
    athlete_id: int = DEFAULT_ATHLETE_ID,
) -> dict:
    """Append a dated weight in kilograms.

    The range check cannot catch a weight given in pounds: 160 lb is 73 kg, and
    160 is a plausible weight in kilograms for someone. So a heavy figure asks
    the question rather than refusing — but every W/kg computed from a pounds
    figure is wrong by a factor of 2.2, so the question is worth asking.
    """
    value = _real_number(value_kg, "value_kg")
    _check_range(value, WEIGHT_LIMITS_KG, "weight", "kg")
    when = parse_date(effective_date, "effective_date") if effective_date else date.today()

    with open_db() as conn:
        _ensure_athlete(conn, athlete_id)
        cursor = conn.execute(
            "INSERT INTO weight_history (athlete_id, value_kg, effective_date, note, recorded_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (athlete_id, value, when.isoformat(), _text(note), now_utc()),
        )
        row_id = cursor.lastrowid
        stored = _row_by_id(conn, "weight_history", row_id)
        outcome = _dated_write_outcome(
            conn, "weight_history", athlete_id, when.isoformat(), row_id or 0
        )
        ftp = _latest(conn, "ftp_history", athlete_id, when.isoformat())

    result: dict[str, Any] = {"stored": stored, "is_current": outcome["is_current"]}
    if ftp:
        # Against the FTP of the weigh-in's own date, so a backdated entry
        # yields the W/kg the athlete had then rather than a figure mixing two
        # points in time.
        result["watts_per_kg"] = round(ftp["value_watts"] / value, 2)
        result["watts_per_kg_as_of"] = when.isoformat()
    superseded = outcome["superseded_by"]
    if superseded:
        result["note"] = _backdated_note(
            when.isoformat(),
            f"{superseded['value_kg']:g} kg",
            superseded["effective_date"],
            "today's weight is unchanged",
        )
    if value > POUNDS_SUSPICION_KG:
        result["warning"] = (
            f"{value:g} kg is heavy for a cyclist — check it is not pounds. {value:g} lb would "
            f"be {value / 2.20462:.1f} kg, and every W/kg from the wrong one is out by 2.2."
        )
    return result


def log_hr(
    threshold_hr: int | None = None,
    max_hr: int | None = None,
    resting_hr: int | None = None,
    effective_date: str | None = None,
    method: str | None = None,
    note: str | None = None,
    athlete_id: int = DEFAULT_ATHLETE_ID,
) -> dict:
    """Append a dated heart-rate entry. Any of the three figures may be omitted."""
    values: dict[str, int | None] = {}
    for key, raw in (
        ("threshold_hr", threshold_hr),
        ("max_hr", max_hr),
        ("resting_hr", resting_hr),
    ):
        if raw is None:
            values[key] = None
            continue
        number = round(_real_number(raw, key))
        _check_range(number, HR_LIMITS, key, "bpm")
        values[key] = number

    if not any(values.values()):
        raise CoachError("give at least one of threshold_hr, max_hr, resting_hr")
    if values["threshold_hr"] and values["max_hr"] and values["threshold_hr"] > values["max_hr"]:
        raise CoachError(
            f"threshold HR ({values['threshold_hr']}) is above max HR ({values['max_hr']}) — "
            "one of the two is wrong"
        )

    method = _one_of(method, HR_METHODS, "method")
    when = parse_date(effective_date, "effective_date") if effective_date else date.today()

    with open_db() as conn:
        _ensure_athlete(conn, athlete_id)
        cursor = conn.execute(
            "INSERT INTO hr_history (athlete_id, threshold_hr, max_hr, resting_hr, "
            "effective_date, method, note, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                athlete_id,
                values["threshold_hr"],
                values["max_hr"],
                values["resting_hr"],
                when.isoformat(),
                method,
                _text(note),
                now_utc(),
            ),
        )
        row_id = cursor.lastrowid
        stored = _row_by_id(conn, "hr_history", row_id)
        # One History, read once: the outcomes, today's figures and the ones
        # this entry establishes are three questions about the same rows.
        history = History(conn, athlete_id)
        # Per field: a backdated resting HR supersedes nothing about the
        # threshold, so asking the question row-at-a-time would answer it about
        # figures this entry never touched.
        outcomes = {
            column: _write_outcome(history.hr_rows, when.isoformat(), row_id or 0, column)
            for column, given in values.items()
            if given is not None
        }
        in_effect = history.hr(None)
        # The figures in force on this entry's own date, which is what the
        # zones below are of. Resolved, not read off this entry: keying the
        # zones on what *this* call carried returned zones estimated from max
        # HR — and a note saying no threshold was on file — to an athlete whose
        # measured threshold was sitting in the table, and whose `in_effect`
        # in the same response said so.
        on_date = history.hr(when.isoformat())

    superseded_fields = {
        column: outcome["superseded_by"]
        for column, outcome in outcomes.items()
        if outcome["superseded_by"]
    }
    result: dict[str, Any] = {
        "stored": stored,
        "in_effect_today": in_effect,
        "is_current": not superseded_fields,
    }
    # The threshold these zones would be of, or None for "no zones here".
    # Zones only when this entry could have moved them — a lone resting-HR
    # entry says nothing about where threshold sits — and only when a threshold
    # resolves on the entry's own date. Carrying the *value* rather than a
    # boolean is what lets the branch below read it without re-asserting a
    # state the gate already decided; an assertion that could never fire would
    # still have escaped `_coach`'s refusal rendering as an AssertionError if
    # it ever did.
    zone_threshold: int | None = None
    if (values["threshold_hr"] or values["max_hr"]) and on_date:
        zone_threshold = on_date.get("threshold_hr")
    if superseded_fields:
        # The backdating warning is unconditional; the sentence pointing at the
        # zones is not. It used to promise "the zones below" on a response that
        # the gate above had left without any — so a resting-HR entry backdated
        # over a later one returned a pointer to nothing, and a model relaying
        # it either reported the contradiction or filled the gap itself.
        result["note"] = (
            "This entry is backdated for "
            + ", ".join(
                f"{column} (a later entry dated {row['effective_date']} still applies)"
                for column, row in sorted(superseded_fields.items())
            )
            + (
                f". The zones below are the ones in force on {when.isoformat()}, not today's."
                if zone_threshold
                else ". It does not change what is in force today — see in_effect_today."
            )
        )
    if zone_threshold:
        result["hr_zones"] = hr_zones(zone_threshold)
        if (on_date or {}).get("threshold_hr_estimated"):
            result["threshold_hr_estimated"] = zone_threshold
            # A separate key: `note` may already carry the backdating warning,
            # and reassigning it here dropped the statement that these zones
            # are not the ones in force today.
            result["estimation_note"] = (
                f"No threshold HR on file for {when.isoformat()}, so these zones use "
                f"{LTHR_FROM_MAX_HR:.0%} of max HR ({zone_threshold} bpm) as an "
                "estimate. A measured threshold routinely lands several bpm either side of "
                "that, and every boundary moves with it."
            )
    return result


def get_zones(as_of: str | None = None, athlete_id: int = DEFAULT_ATHLETE_ID) -> dict:
    """Power and heart-rate zones from the figures in effect on a date.

    `as_of` defaults to today. Pass the date of a ride to see the zones that
    ride was actually performed against, which is not the same table as today's
    once an FTP has moved.
    """
    when = as_of if as_of is None else parse_date(as_of, "as_of").isoformat()
    with open_db() as conn:
        # One History for both figures: resolving them separately read
        # ftp_history twice and hr_history four times for one answer.
        history = History(conn, athlete_id)
        ftp = history.ftp(when)
        hr = history.hr(when)

    result: dict[str, Any] = {"as_of": when or date.today().isoformat()}
    if ftp:
        result["ftp"] = {
            "value_watts": ftp["value_watts"],
            "effective_date": ftp["effective_date"],
            "method": ftp["method"],
            "extrapolated_backwards": ftp["extrapolated_backwards"],
        }
        result["power_zones"] = power_zones(ftp["value_watts"])
    else:
        result["ftp"] = None
        result["power_zones"] = []
        result["problem"] = "no FTP on file — log one with log_ftp before writing power targets"

    if hr and hr.get("threshold_hr"):
        result["threshold_hr"] = hr["threshold_hr"]
        result["threshold_hr_estimated"] = hr["threshold_hr_estimated"]
        result["hr_zones"] = hr_zones(hr["threshold_hr"])
        if hr["threshold_hr_estimated"]:
            result["hr_zones_note"] = (
                f"Threshold HR estimated at {LTHR_FROM_MAX_HR:.0%} of max HR. Treat these "
                "boundaries as approximate."
            )
    else:
        result["threshold_hr"] = None
        result["hr_zones"] = []
    return result


# --------------------------------------------------------------------------
# events
# --------------------------------------------------------------------------


def _event_out(row: dict) -> dict:
    out = dict(row)
    # Raw by design (a legacy 0 or negative is reported as stored), but never
    # non-finite: a restored `1e400` would serialise as `Infinity`, not JSON.
    for field in ("distance_km", "elevation_m", "finish_time_s"):
        out[field] = finite_or_none(out.get(field))
    # Through `_positive`: the column carries no type constraint, so a legacy
    # negative or a restored text value can be stored, and rendering either as a
    # duration is a wrong time or a raised ValueError that takes every listing
    # of the row down. The raw value is still reported; only the rendering is
    # withheld.
    seconds = _positive(out.get("finish_time_s"))
    # `_positive` already withholds a non-finite value; what is left to guard is a
    # fraction of a second, which would render as a zero-length finish.
    if seconds is not None and int(seconds) > 0:
        out["finish_time"] = format_duration(int(seconds))
    # Bookkeeping for the next retraction; no caller can read or pass it back.
    out.pop("pre_result_status", None)
    return out


def add_event(
    name: str,
    event_date: str,
    distance_km: float | None = None,
    elevation_m: float | None = None,
    priority: str | None = None,
    status: str | None = None,
    note: str | None = None,
    athlete_id: int = DEFAULT_ATHLETE_ID,
) -> dict:
    """Record a race or objective, past or planned.

    An event is not a planned workout. A workout fills a week; an event is what
    the weeks are pointing at, and the next A-event is what a periodised plan
    is anchored to. Recording past races matters as much as future ones —
    that is where `record_race_result`'s debriefs accumulate, and a debrief
    from the same event last year is the most specific information available
    when planning for it again.

    A past date defaults the status to `completed`, and that completion records
    no result: a later retraction in `record_race_result` never reverts it,
    because it was not a result that completed it.
    """
    label = _text(name)
    if not label:
        raise CoachError("an event needs a name")
    when = parse_date(event_date, "event_date")
    priority = _one_of(priority.upper() if priority else None, EVENT_PRIORITIES, "priority")
    status = _one_of(status, EVENT_STATUSES, "status") or (
        "upcoming" if when >= date.today() else "completed"
    )

    stamp = now_utc()
    with open_db() as conn:
        _ensure_athlete(conn, athlete_id)
        cursor = conn.execute(
            "INSERT INTO events (athlete_id, name, event_date, distance_km, elevation_m, "
            "priority, status, note, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                athlete_id,
                label,
                when.isoformat(),
                None if distance_km is None else _non_negative(distance_km, "distance_km"),
                None if elevation_m is None else _non_negative(elevation_m, "elevation_m"),
                priority,
                status,
                _text(note),
                stamp,
                stamp,
            ),
        )
        row = conn.execute("SELECT * FROM events WHERE id = ?", (cursor.lastrowid,)).fetchone()
    return {"stored": _event_out(_dict(row) or {})}


def update_event(
    event_id: int,
    name: str | None = None,
    event_date: str | None = None,
    distance_km: float | None = None,
    elevation_m: float | None = None,
    priority: str | None = None,
    status: str | None = None,
    note: str | None = None,
    clear: list[str] | None = None,
    athlete_id: int = DEFAULT_ATHLETE_ID,
) -> dict:
    """Change any subset of an event's fields. Results are set by record_race_result.

    An omitted field is left alone, and so is one given as empty text — see
    `_stage_text`. `clear=["note"]` is the way to empty the note. The name is
    not clearable: an event without one is not a record, so it is replaced.
    """
    event_id = _row_id(event_id, "event_id")
    updates: dict[str, Any] = {}
    if event_date is not None:
        updates["event_date"] = parse_date(event_date, "event_date").isoformat()
    if distance_km is not None:
        updates["distance_km"] = _non_negative(distance_km, "distance_km")
    if elevation_m is not None:
        updates["elevation_m"] = _non_negative(elevation_m, "elevation_m")
    if priority is not None:
        updates["priority"] = _one_of(priority.upper(), EVENT_PRIORITIES, "priority")
    if status is not None:
        updates["status"] = _one_of(status, EVENT_STATUSES, "status")
        # A status written by hand supersedes what `record_race_result`
        # recorded about the status it auto-completed FROM; a later retraction
        # must not revert past the caller's word.
        updates["pre_result_status"] = None
    blanked = _stage_text(updates, {"name": name, "note": note})
    cleared = _stage_clear(updates, clear, CLEARABLE_EVENT_FIELDS, blanked)
    if not updates:
        raise CoachError(_nothing_given(blanked, "nothing to update — pass at least one field"))

    with open_db() as conn:
        row = conn.execute(
            "SELECT * FROM events WHERE id = ? AND athlete_id = ?", (event_id, athlete_id)
        ).fetchone()
        if row is None:
            raise CoachError(f"no event with id {event_id}")
        assignments = ", ".join(f"{key} = ?" for key in updates)
        conn.execute(
            f"UPDATE events SET {assignments}, updated_at = ? WHERE id = ?",
            (*updates.values(), now_utc(), event_id),
        )
        stored = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        # Built before the block commits: a projection error after the UPDATE
        # would report a refusal for a write the database already holds.
        response = {
            "updated_fields": caller_fields(updates, _EVENT_STORAGE_COLUMNS),
            "stored": _event_out(_dict(stored) or {}),
            **_clear_notes(cleared, blanked, CLEARABLE_EVENT_FIELDS),
        }
    return response


def list_events(
    when: str = "all",
    status: str | None = None,
    today: str | None = None,
    athlete_id: int = DEFAULT_ATHLETE_ID,
) -> dict:
    """Every event, newest objective first, with the next A-event called out.

    `when` is "all", "upcoming" or "past", judged on the event date against
    `today` (which defaults to the server's date — pass it when the athlete's
    date differs). `next_a_event` is the earliest upcoming priority-A event and
    is the anchor a periodised plan is built backwards from; it is null when
    there is none, which is itself the answer to "what are we training for".
    """
    reference = _today(today)
    if when not in ("all", "upcoming", "past"):
        raise CoachError("when must be 'all', 'upcoming' or 'past'")
    status = _one_of(status, EVENT_STATUSES, "status")

    with open_db() as conn:
        rows = [
            _dict(row)
            for row in conn.execute(
                "SELECT * FROM events WHERE athlete_id = ? ORDER BY event_date ASC", (athlete_id,)
            )
        ]

    events = []
    for row in rows:
        assert row is not None
        if status and row["status"] != status:
            continue
        is_future = parse_date(row["event_date"], "event_date") >= reference
        if when == "upcoming" and not is_future:
            continue
        if when == "past" and is_future:
            continue
        entry = _event_out(row)
        entry["days_away"] = (parse_date(row["event_date"], "event_date") - reference).days
        events.append(entry)

    next_a = next(
        (
            event
            for event in sorted(events, key=lambda e: e["event_date"])
            if event["priority"] == "A"
            and event["status"] == "upcoming"
            and event["days_away"] >= 0
        ),
        None,
    )
    return {
        "today": reference.isoformat(),
        "count": len(events),
        "events": events,
        "next_a_event": next_a,
        "weeks_to_next_a_event": (None if next_a is None else round(next_a["days_away"] / 7.0, 1)),
    }


def record_race_result(
    event_id: int,
    activity_id: int | None = None,
    garmin_activity_id: str | int | None = None,
    finish_time: str | float | None = None,
    debrief: str | None = None,
    status: str | None = None,
    force: bool = False,
    clear: list[str] | None = None,
    athlete_id: int = DEFAULT_ATHLETE_ID,
) -> dict:
    """Close out an event: link the race-day ride, record the time, store the debrief.

    Refuses to link an activity whose `local_date` is not the event date unless
    `force` is set. That check has caught the realistic mistake — linking the
    Sunday recovery spin after a Saturday race, which then makes the A-event
    look like an easy hour.

    Linking matters beyond tidiness: `get_week` stops reporting a linked
    race-day ride as unplanned training. It still counts in full toward load
    and CTL, because the athlete's body does not know it was a race, but it is
    no longer a deviation from a plan that never prescribed it.

    `finish_time` accepts "4:32:10" or a number of seconds. The debrief is free
    text and is the most valuable thing stored here: pacing, nutrition, where
    it went wrong, what to do differently. `list_events` hands it back the next
    time this event is planned for. An empty debrief is not an erase: blank
    text never overwrites the stored one — see `_stage_text`. `clear=[...]` is
    the explicit way to empty one, and it is not a result: clearing never
    completes an upcoming event. A result is three things, so all three are
    clearable — `clear=["debrief", "finish_time", "linked_activity_id"]`
    retracts one filed against the wrong race entirely (`finish_time_s`, the
    storage column, is still accepted as an alias). Clearing only the debrief
    left a finish time on an again-upcoming event and a ride `get_week` still
    read as that race's.

    Retracting all three at once, on a call that actually cleared something
    and left the event with no result at all, reverts `status` from
    `completed` back to the status a result completed it from (`upcoming`),
    unless `status` is given explicitly in the same call. It reverts only a
    completion a result produced: the status a result completed the event
    FROM is recorded — including when the result arrives beside an explicit
    `completed`, which is the same completion — and a status write that
    arrives with no result, or with a status other than `completed`, is the
    caller's word about the outcome and consumes that record (as does a hand
    write in `update_event`). An event completed by `add_event`'s past-date
    default, by a hand status write, or before that record existed and that
    migration 9's backfill could not attribute to a result, keeps `completed`,
    and the response says so in `status_kept_note`. The response names a
    revert in `status_reverted_note`.
    A call that cleared nothing never reverts status this way, whatever result
    fields happen to be empty — a bare existence probe on an event a
    past-dated `add_event` already completed with no result must not rewrite
    it to `upcoming`.

    A call carrying no result at all writes nothing, including the status: an
    upcoming event is completed by a result, not by being asked about.
    """
    event_id = _row_id(event_id, "event_id")
    # Omitted means "leave it alone", not "completed". Adding a debrief to a
    # race the athlete abandoned used to quietly rewrite it as finished — and
    # nothing in the response said so. An upcoming event is completed only by a
    # call that actually carries a result; a bare one writes nothing at all.
    status = _one_of(status, EVENT_STATUSES, "status")
    seconds: int | None = None
    if finish_time is not None:
        try:
            seconds = parse_duration(finish_time)
        except ValueError as exc:
            raise CoachError(f"finish_time: {exc}") from None
        # parse_duration has no sign check of its own — spec blocks do their
        # own <= 0 refusal at their own call site, and a race result is the
        # other caller. Unchecked, finish_time=-272 stored and auto-completed
        # the event with a finish time that renders as "-1:55:28"; finish_time
        # =0 did the same while the display hid the problem entirely.
        if seconds <= 0:
            raise CoachError(f"finish_time must be greater than zero, got {seconds}s")

    with open_db() as conn:
        event = _dict(
            conn.execute(
                "SELECT * FROM events WHERE id = ? AND athlete_id = ?", (event_id, athlete_id)
            ).fetchone()
        )
        if event is None:
            raise CoachError(f"no event with id {event_id}")

        activity = None
        if activity_id is not None or garmin_activity_id is not None:
            activity = _find_activity(conn, athlete_id, activity_id, garmin_activity_id)
            if activity["local_date"] != event["event_date"] and not force:
                raise CoachError(
                    f"activity {activity['id']} is dated {activity['local_date']} but "
                    f"'{event['name']}' is on {event['event_date']}. Linking the wrong ride "
                    "makes the race look like whatever that day's session was. Pass "
                    "force=true if the date genuinely differs (a race that ran past "
                    "midnight, a mis-set device clock)."
                )

        updates: dict[str, Any] = {}
        if status is not None:
            updates["status"] = status
        if activity is not None:
            updates["linked_activity_id"] = activity["id"]
        if seconds is not None:
            updates["finish_time_s"] = seconds
        blanked = _stage_text(updates, {"debrief": debrief})
        # Staged under the caller's name, translated to the column afterwards, so
        # `_stage_clear`'s both-given refusal and its unknown-name refusal speak
        # `finish_time`, the word the caller used, not the storage column.
        if "finish_time_s" in updates:
            updates["finish_time"] = updates.pop("finish_time_s")
        cleared = _stage_clear(
            updates, _fold_result_clear_aliases(clear), CLEARABLE_RESULT_FIELDS, blanked
        )
        for name, column in _RESULT_CLEAR_COLUMNS.items():
            if name in updates:
                updates[column] = updates.pop(name)

        def _column(field: str) -> str:
            return _RESULT_CLEAR_COLUMNS.get(field, field)

        # A result is three fields; retracting all three — the docstring's own
        # recipe, `clear=["debrief", "finish_time", "linked_activity_id"]` —
        # left `completed` standing over an event with no time, no ride and no
        # debrief. Reverting mirrors the auto-complete below, the other way.
        def _final(field: str) -> Any:
            column = _column(field)
            return updates[column] if column in updates else event.get(column)

        no_result_left = all(_final(field) is None for field in CLEARABLE_RESULT_FIELDS)
        # Gated on an actual retraction, not just on "nothing survives": a
        # call that never removed anything (an existence probe, a clear on a
        # column that was already NULL) also satisfies no_result_left, and
        # reverting THAT rewrites a status somebody chose into one nobody
        # asked for — a past-dated add_event defaults a race to completed
        # with no result at all. `cleared` alone is not that evidence:
        # `_stage_clear` records a name whether or not the column held
        # anything, so the gate reads the stored row — every name in
        # `cleared` is a result field, and "did this call remove something
        # real" is exactly whether the event held any of them.
        # Truthiness, not `is not None`, used to be the test here — and a
        # legacy `finish_time_s = 0` (storable by every pre-0.3.0 release,
        # before the <= 0 refusal above existed) then read as "nothing held",
        # so `clear=["finish_time_s"]` against one of those rows never
        # retracted anything and left `completed` standing over no result.
        # Empty-string debriefs are unreachable — `_stage_text` never stores
        # "" — so `is not None` is the whole boundary. Computed once and
        # reused for the note below, so the note can never name a field the
        # gate did not actually count.
        retracted_fields = [field for field in cleared if event.get(_column(field)) is not None]
        retracted = bool(retracted_fields)
        # A retraction that left no result on a `completed` event: the
        # revert's precondition. Whether it can revert is a separate question,
        # answered by `recorded` — computed once so the revert and the kept
        # note are exact complements and can never both fire, or neither.
        retracting_completed = (
            retracted
            and no_result_left
            and "status" not in updates
            and event["status"] == "completed"
        )
        # The status a result completed this event FROM, if one did and
        # nothing has written status since. NULL is "no recorded pre-result
        # status" — completed by hand or by the past-date default, or before
        # the record existed — which is not the same as "no result completed it".
        recorded = event.get("pre_result_status")
        status_reverted = retracting_completed and recorded is not None
        # After the fields, not before them, and on the result itself rather
        # than on "did anything change". Auto-completing first meant a bare
        # `record_race_result(event_id)` — a partial retry, an existence probe —
        # injected `status = completed` into an otherwise empty update and
        # closed an upcoming race with no finish time, no ride and no debrief.
        # Erasing a debrief is a change and still not a result, which is why
        # this reads the fields and not the length of `updates`.
        carries_result = activity is not None or seconds is not None or bool(updates.get("debrief"))
        if status_reverted:
            # A call that clears cannot also carry a result (a value beside its
            # clear is refused, and `retracted` needs every field empty), so
            # this branch and the completion below never both apply.
            updates["status"] = recorded
            updates["pre_result_status"] = None
        elif (
            carries_result
            and event["status"] == "upcoming"
            and updates.get("status", "completed") == "completed"
        ):
            # No result recorded yet, so filing one completes it — and a result
            # beside an explicit `completed` is the same completion, so it
            # records the revert point too; treating it as a hand write left the
            # retraction unable to undo it, under a note saying no result had
            # completed the event. An event already marked abandoned or dns
            # keeps that: it is the outcome.
            updates["status"] = "completed"
            # Recorded so a full retraction can undo exactly this and nothing
            # else; see `_migrate_8_pre_result_status`.
            updates["pre_result_status"] = event["status"]
        elif "status" in updates and not (
            carries_result and event["status"] == "completed" and updates["status"] == "completed"
        ):
            # The caller's word supersedes the record, as in `update_event`: a
            # status with no result behind it, or one that is not `completed`.
            # An explicit `completed` beside a result on an event that is
            # already `completed` restates what is stored and leaves the record
            # alone.
            updates["pre_result_status"] = None

        if updates:
            assignments = ", ".join(f"{key} = ?" for key in updates)
            conn.execute(
                f"UPDATE events SET {assignments}, updated_at = ? WHERE id = ?",
                (*updates.values(), now_utc(), event_id),
            )
        # Read back even when nothing was written, so a call that changes
        # nothing returns the same shape — debrief nudge included — as one that
        # does. "UPDATE events SET , updated_at = ?" is not a statement, so the
        # write is what gets skipped, not the answer.
        stored = _dict(conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone())
        load = _activity_load(History(conn, athlete_id), activity).as_dict() if activity else None
        # Built before the block commits: a projection error after the UPDATE
        # would report a refusal for a write the database already holds.
        result: dict[str, Any] = {
            "stored": _event_out(stored or {}),
            "updated_fields": caller_fields(updates, _RESULT_STORAGE_COLUMNS),
            **_clear_notes(cleared, blanked, CLEARABLE_RESULT_FIELDS),
        }
    if "status" not in updates:
        result["status_unchanged"] = (
            f"'{event['name']}' stays {event['status']}. Pass status explicitly to change it."
            if updates
            else f"'{event['name']}' stays {event['status']}, and nothing else was given. "
            "Pass a finish time, a debrief, an activity, or an explicit status."
        )
    if retracting_completed:
        # Named from `retracted_fields` — the fields that were both in `cleared`
        # and actually held a value on the stored row — not the fixed three, so
        # a debrief-only retraction does not claim a finish time and a linked
        # ride were cleared too.
        names = [_RESULT_FIELD_PROSE[field] for field in retracted_fields]
        joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    if status_reverted:
        result["status_reverted_note"] = (
            f"'{event['name']}' had its {joined} cleared, leaving no result — so status "
            f"reverted from completed to {recorded} rather than standing over nothing. Pass "
            "status explicitly ('abandoned', 'dns') if that is what actually happened."
        )
    elif retracting_completed:
        result["status_kept_note"] = (
            f"'{event['name']}' had its {joined} cleared and status stays completed: there is "
            "no recorded pre-result status to revert to (completed by hand, by add_event's "
            "past-date default, or a status written since), so nothing was reverted. Pass "
            "status explicitly ('upcoming', 'abandoned', 'dns') if that is wrong."
        )
    if activity is not None:
        result["linked_activity"] = _activity_out(activity)
        result["linked_activity_load"] = load
    if not (stored or {}).get("debrief"):
        result["missing"] = (
            "No debrief stored. Write one now while the ride is fresh — pacing, nutrition, "
            "where it cracked, what to change. It is the only part of this record that is "
            "still useful a year from now."
        )
    return result


# --------------------------------------------------------------------------
# activities
# --------------------------------------------------------------------------


def _read_cleared_channels(cell: Any) -> tuple[dict[str, float], bool]:
    """The durable-clear record on an activity row: (record, unreadable).

    An unreadable cell — bad JSON, not an object, a channel that is not a
    measured one, a value that is not a finite number — reads as *no record*
    and says so, rather than raising: it is bookkeeping, and one damaged cell
    must not refuse a whole weekly sync or an unrelated annotation. The worst
    case of treating it as empty is that one bogus figure comes back once,
    which the response names.
    """
    if cell is None:
        return {}, False
    try:
        record = json.loads(cell)
    except (TypeError, ValueError):
        return {}, True
    if not isinstance(record, dict):
        return {}, True
    clean: dict[str, float] = {}
    for channel, value in record.items():
        if (
            channel not in _MEASURED_CLEARABLE_CHANNELS
            or isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            return {}, True
        clean[channel] = float(value)
    return clean, False


#: What an unreadable durable-clear record costs, said where it was met.
_UNREADABLE_CLEAR_NOTE = (
    "the record of measured channels cleared on this ride is unreadable, so it was treated as "
    "empty: a value that was cleared may have come back from Garmin. Clear it again with "
    "annotate_activity if it did."
)


def _same(left: Any, right: Any) -> bool:
    """Equal for change detection, with 3600 and 3600.0 counting as the same number."""
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return abs(float(left) - float(right)) < 1e-9
    return left == right


def import_activities(payload: Any, athlete_id: int = DEFAULT_ATHLETE_ID) -> dict:
    """Store raw Garmin MCP activity output, keyed on `activityId`.

    Pass the Garmin result **unchanged** — a list from `get_activities`, one
    object from `get_activity`, or a wrapper dict around either. The field
    mapping happens here on purpose: transcribing numbers into a clean schema
    on the way in is the one step that can silently corrupt an average power,
    and a corrupt average power is a training load that is wrong and looks
    entirely reasonable.

    Idempotent on `activityId`. Re-importing the same payload reports
    `unchanged`, so syncing an overlapping window every week is free and safe.

    **A null never overwrites a stored value.** `get_activities` returns a
    thinner summary than `get_activity`, so re-importing the list after
    fetching one ride in detail would otherwise blank its normalised power —
    and the ride would keep its load number while losing the field that
    produced it.

    **A cleared channel stays cleared for the same value.** `annotate_activity`
    can erase a measured channel that was stored wrong, and Garmin keeps
    sending it; so the erase records the value it removed, and an incoming
    positive value equal to that one is treated as absent (the ride is
    `unchanged`). A *different* positive value replaces it as usual and drops
    the record, because that is a new measurement.

    Returns counts plus, for every rejected item, the reason. An activity with
    no `activityId` or no readable start time is rejected; an unknown extra key
    never is.
    """
    # Raised, not returned as {"ok": False}. The tool layer renders every
    # refusal in one place; a function returning its own ok flag worked only
    # because the caller happened to spread this dict last, and the next person
    # to reorder that line would have shipped a failure reported as a success.
    items = as_activity_list(payload)

    inserted: list[dict] = []
    updated: list[dict] = []
    unchanged: list[dict] = []
    rejected: list[dict] = []
    unreadable_records: list[dict] = []
    stamp = now_utc()

    with open_db() as conn:
        _ensure_athlete(conn, athlete_id)
        for index, item in enumerate(items):
            row, reason = normalize_activity(item)
            if row is None:
                rejected.append({"index": index, "reason": reason})
                continue

            # Named columns, not SELECT *: an idempotent weekly re-sync would
            # otherwise pull back the full stored Garmin payload for every ride
            # only to discard it. `_ACTIVITY_SELECT` and not the import fields
            # alone, because this row is both merged against the payload *and*
            # projected through `_ACTIVITY_OUT_FIELDS` on the unchanged path —
            # and `_project` fills a missing column with None, so the narrower
            # list handed back `garmin_activity_id: null` for every unchanged
            # ride and anchored its data-quality flags to no identifiable
            # activity.
            existing = conn.execute(
                f"SELECT {_ACTIVITY_SELECT}, cleared_channels_json FROM activities "
                f"WHERE athlete_id = ? AND garmin_activity_id = ?",
                (athlete_id, row["garmin_activity_id"]),
            ).fetchone()

            # Flags are derived from the row on every read; the `flags_json`
            # column is legacy and unread, so nothing writes it here.
            if existing is None:
                columns = [
                    "athlete_id",
                    "garmin_activity_id",
                    *_IMPORT_FIELDS,
                    "raw_json",
                    "imported_at",
                ]
                values = [athlete_id, row["garmin_activity_id"]]
                values += [row.get(field) for field in _IMPORT_FIELDS]
                values += [json.dumps(item, sort_keys=True, ensure_ascii=False), stamp]
                placeholders = ", ".join("?" for _ in columns)
                cursor = conn.execute(
                    f"INSERT INTO activities ({', '.join(columns)}) VALUES ({placeholders})",
                    values,
                )
                stored = conn.execute(
                    f"SELECT {_ACTIVITY_SELECT} FROM activities WHERE id = ?",
                    (cursor.lastrowid,),
                ).fetchone()
                inserted.append(_activity_out(stored))
                continue

            current = _dict(existing) or {}
            # Bookkeeping, popped so it can never reach a projection, a merge
            # comparison or `changed_fields`.
            cleared_cell = current.pop("cleared_channels_json", None)
            cleared_record, unreadable = _read_cleared_channels(cleared_cell)
            if unreadable:
                unreadable_records.append(
                    {
                        "garmin_activity_id": current["garmin_activity_id"],
                        "note": _UNREADABLE_CLEAR_NOTE,
                    }
                )
            # The row as it will stand after the merge, so the flags describe
            # what is stored rather than what this particular payload carried.
            merged = {
                **current,
                **{
                    field: value
                    for field, value in row.items()
                    if value is not None and field in _IMPORT_FIELDS
                },
            }
            # A channel the athlete cleared stays NULL when Garmin sends the
            # very value that was cleared; a different positive value is a new
            # measurement, lands as usual and retires the record. A record
            # entry is only ever dropped by a payload that also changes that
            # field, so a record-only change never occurs on its own.
            remaining = dict(cleared_record)
            for channel, cleared_value in cleared_record.items():
                incoming = row.get(channel)
                if incoming is None:
                    continue
                if _same(incoming, cleared_value):
                    merged[channel] = current.get(channel)
                else:
                    del remaining[channel]
            record_changed = remaining != cleared_record
            # Derived, not merged. A payload with no local start time carries a
            # UTC-derived local_date that is non-None, so merging it as an
            # ordinary field let a thin re-sync move an evening ride to the next
            # day — while the stored start_time_local still said otherwise and
            # the flag stayed clear, because the flag reads the start times.
            merged["local_date"] = local_date_of(merged)
            changes = {
                field: merged.get(field)
                for field in _IMPORT_FIELDS
                if not _same(merged.get(field), current.get(field))
            }
            if not changes and not record_changed:
                unchanged.append(_activity_out(current))
                continue
            # Serialised here rather than above, so an unchanged ride — the
            # common case on a re-sync — never pays for a dump it discards.
            raw = json.dumps(item, sort_keys=True, ensure_ascii=False)
            writes = dict(changes)
            if record_changed:
                writes["cleared_channels_json"] = (
                    json.dumps(remaining, sort_keys=True) if remaining else None
                )
            assignments = ", ".join(f"{key} = ?" for key in writes)
            conn.execute(
                f"UPDATE activities SET {assignments}, raw_json = ?, imported_at = ? WHERE id = ?",
                (*writes.values(), raw, stamp, current["id"]),
            )
            stored = conn.execute(
                f"SELECT {_ACTIVITY_SELECT} FROM activities WHERE id = ?", (current["id"],)
            ).fetchone()
            entry = _activity_out(stored)
            # `local_date` stays named though it is derived: it is the key every
            # date tool selects by and, for an identical payload, equals the
            # stored value — so it is never a phantom, and a re-sync that moves a
            # ride's day is a change the caller must be told about.
            entry["changed_fields"] = caller_fields(changes, {})
            if unreadable:
                entry["cleared_channels_note"] = _UNREADABLE_CLEAR_NOTE
            updated.append(entry)

    result: dict[str, Any] = {
        "seen": len(items),
        "inserted": len(inserted),
        "updated": len(updated),
        "unchanged": len(unchanged),
        "rejected": len(rejected),
        "activities": {
            "inserted": inserted,
            "updated": updated,
            "unchanged": [entry["garmin_activity_id"] for entry in unchanged],
        },
        "rejections": rejected,
    }
    flagged = [
        {"garmin_activity_id": entry["garmin_activity_id"], "flags": entry["flags"]}
        for entry in [*inserted, *updated, *unchanged]
        if entry.get("flags")
    ]
    if unreadable_records:
        result["unreadable_cleared_records"] = unreadable_records
    if flagged:
        result["flags"] = flagged
        result["flags_note"] = (
            "local_date_from_utc: no local start time, so the plan date came from UTC and may "
            "be a day off for an early-morning or late-evening ride. no_utc_time: no UTC start "
            "time, so the ride has nothing to break ties against other rides on the same date "
            "in list_activities, link_activity and get_week. no_power / no_normalized_power: "
            "training load falls back to average power or to heart rate; compute_load says "
            "which was used per ride."
        )
    return result


def import_activity_laps(
    payload: Any,
    activity_id: int | None = None,
    garmin_activity_id: str | int | None = None,
    replace: bool = True,
    athlete_id: int = DEFAULT_ATHLETE_ID,
) -> dict:
    """Store the splits of one activity, in execution order.

    Pass the Garmin MCP's `get_activity_splits` result unchanged, plus which
    activity it belongs to. Laps are what make `compliance_report` able to say
    "the second block fell to 228 W" instead of "the ride averaged 210 W" — a
    summary cannot distinguish an interval session ridden correctly from the
    same session ridden as one long tempo.

    `get_activity_split_summaries` is refused: it aggregates by split *type*,
    not by lap, so its rows do not line up with the blocks of a plan.

    `replace=True` (the default) clears the stored laps first, so re-importing
    is idempotent rather than doubling them.

    The laps are summed and compared against the activity's own duration, and
    `duration_check` always says what that comparison was — the absence of a
    `warning` cannot distinguish a sum that matched from one that was never
    made. With a lap that carries no duration the comparison goes one way only:
    a shortfall is not called a mismatch, because the missing laps could be it,
    but an overshoot still is, because untimed laps can only add time.
    """
    laps = as_lap_list(payload)

    with open_db() as conn:
        activity = _find_activity(conn, athlete_id, activity_id, garmin_activity_id)
        if replace:
            conn.execute("DELETE FROM activity_laps WHERE activity_id = ?", (activity["id"],))
        for index, item in enumerate(laps, start=1):
            row = normalize_lap(item, index)
            columns = ["activity_id", *_LAP_OUT_FIELDS, "raw_json"]
            values = [activity["id"]]
            values += [row.get(field) for field in _LAP_OUT_FIELDS]
            values.append(json.dumps(item, sort_keys=True, ensure_ascii=False))
            placeholders = ", ".join("?" for _ in columns)
            conn.execute(
                f"INSERT INTO activity_laps ({', '.join(columns)}) VALUES ({placeholders})",
                values,
            )
        stored = [
            _lap_out(row)
            for row in conn.execute(
                "SELECT * FROM activity_laps WHERE activity_id = ? ORDER BY lap_index",
                (activity["id"],),
            )
        ]
        # The whole response is built inside the transaction. It rounds and sums
        # stored numbers, and a failure out here after the DELETE/INSERTs had
        # committed reported a refusal for laps the database already held (or,
        # under `replace`, had already lost). Inside, the import rolls back with it.
        # A stored 0 counts as untimed, not as a zero-length lap: it is the same
        # placeholder the ride's own duration can carry, and adding it to the sum
        # would understate the total and manufacture a shortfall against the ride.
        timed = [lap for lap in stored if _positive(lap["duration_s"]) is not None]
        total = sum(lap["duration_s"] for lap in timed)
        untimed = len(stored) - len(timed)
        result: dict[str, Any] = {
            "activity_id": activity["id"],
            "garmin_activity_id": activity["garmin_activity_id"],
            "stored_laps": len(stored),
            "laps": stored,
            "lap_total_seconds": round(total),
        }
        # The cross-check is one-directional once a lap has no duration. A partial
        # sum can never *clear* it — the missing laps could account for any
        # shortfall, which is why a lap with no duration must not be read as zero
        # and accused of a gap. But it can still *fail* it: the untimed laps can
        # only add time, so a partial sum already past the activity's duration is a
        # mismatch no missing lap can explain, and suppressing that let a genuine
        # wrong-ride import through in silence.
        # A stored zero goes with the null, not with the real durations. Manual
        # entries and thin payloads carry `"duration": 0`, and `normalize_activity`
        # stores NULL for a placeholder zero — this `_positive` read is defence for
        # a row stored before the fold or restored by `import_data` from an older
        # export. Without it, reading a
        # placeholder as a length made the ride's own splits get accused of
        # belonging to a different ride — the zero-versus-null rule one comparison
        # over: a placeholder zero is not a measurement, and comparing against it
        # manufactures the deviation. Anything at or below zero, in fact, which is
        # the same test `compute_activity_load` applies before it will score a
        # ride.
        ride_seconds = _positive(activity.get("duration_s"))
        overshoot = ride_seconds is not None and total - ride_seconds > 60
        shortfall = ride_seconds is not None and ride_seconds - total > 60
        if untimed:
            result["laps_missing_duration"] = untimed
        # Always said, in every branch. "No warning" alone cannot distinguish a sum
        # that matched from one that was never compared, and a model reading the
        # absence as verification is the failure this key exists to prevent.
        if ride_seconds is None:
            result["duration_check"] = (
                f"the activity carries no usable duration, so the {round(total)} s of laps could "
                "not be checked against it."
            )
        elif untimed:
            result["duration_check"] = (
                f"{untimed} of {len(stored)} laps carry no duration, so the {round(total)} s "
                "total covers only part of the ride"
                + (
                    " — and already exceeds it, which no missing lap can explain."
                    if overshoot
                    else ", and a shortfall against it could be those laps rather than a gap."
                )
            )
        else:
            result["duration_check"] = (
                f"the {_plural(len(timed), 'lap')} {_agree(len(timed), 'sum')} to {round(total)} s "
                f"against the activity's {round(ride_seconds)} s"
                + ("." if not (overshoot or shortfall) else " — see warning.")
            )
        if overshoot or (shortfall and not untimed):
            result["warning"] = (
                f"the {_plural(len(timed), 'timed lap')} {_agree(len(timed), 'sum')} to "
                f"{round(total)} s but the activity is {round(ride_seconds)} s. Either these "
                "splits belong to a different ride, or the file has gaps the splits do not cover."
            )
    return result


def annotate_activity(
    activity_id: int | None = None,
    garmin_activity_id: str | int | None = None,
    rpe: int | None = None,
    feel: str | None = None,
    note: str | None = None,
    clear: list[str] | None = None,
    athlete_id: int = DEFAULT_ATHLETE_ID,
) -> dict:
    """Attach the subjective layer to a ride: RPE 1-10, how it felt, free text.

    This is the half of a session no device records, and it is what makes a
    plan adaptable: two rides with identical power files, one of which felt
    catastrophic, call for different weeks. Store it whenever the athlete says
    anything about how a session went. A blank `feel` or `note` leaves the
    stored one alone rather than erasing it — see `_stage_text`; to empty one
    that was stored against the wrong ride, pass `clear=["note"]`.

    `clear` also erases a measured channel (`normalized_power`, `avg_power`,
    `max_power`, `avg_hr`, `max_hr`, `calories`) that was stored wrong: a zero
    or null in a re-sync never lowers a stored measurement, so a bogus NP from
    a bad sensor read (or a spurious 4000 kcal) can only be corrected by
    clearing it — load then falls back to average power, and the day's
    measured exercise calories become unknown. The clear is remembered: a
    re-sync carrying the same value is ignored, and only a different positive
    value replaces it.
    """
    updates: dict[str, Any] = {}
    if rpe is not None:
        # RPE is a stored measurement that feeds coaching judgement — the same
        # `training.whole_number` guard list_activities' `limit` uses, so
        # rpe=True doesn't store as 1, rpe=9.7 doesn't silently truncate to 9,
        # and rpe=[1] / rpe=inf raise a named refusal instead of a bare
        # TypeError/OverflowError escaping _coach's catch tuple.
        value = _whole_number(rpe, "rpe")
        if not (1 <= value <= 10):
            raise CoachError(f"rpe must be 1-10, got {rpe!r}")
        updates["rpe"] = value
    blanked = _stage_text(updates, {"feel": feel, "note": note})
    cleared = _stage_clear(updates, clear, CLEARABLE_ACTIVITY_FIELDS, blanked)
    if not updates:
        raise CoachError(
            _nothing_given(blanked, "nothing to store — pass rpe, feel, note or clear")
        )

    measured = [channel for channel in cleared if channel in _MEASURED_CLEARABLE_CHANNELS]
    remembered: dict[str, float] = {}
    unreadable = False
    with open_db() as conn:
        activity = _find_activity(conn, athlete_id, activity_id, garmin_activity_id)
        if measured:
            # Read before the erase: the value about to be removed is what the
            # record has to hold, and a NULL has no value to remember. The raw
            # cell, not the projection — the record is bookkeeping and is not
            # in `_ACTIVITY_OUT_FIELDS`.
            current = conn.execute(
                f"SELECT cleared_channels_json, {', '.join(measured)} FROM activities WHERE id = ?",
                (activity["id"],),
            ).fetchone()
            record, unreadable = _read_cleared_channels(current["cleared_channels_json"])
            for channel in measured:
                # `_positive`: a legacy stored 0 is the placeholder the fold
                # refuses, so there is no measurement in it to remember.
                value = _positive(current[channel])
                if value is not None:
                    remembered[channel] = record[channel] = value
            if remembered:
                updates["cleared_channels_json"] = json.dumps(record, sort_keys=True)
        assignments = ", ".join(f"{key} = ?" for key in updates)
        conn.execute(
            f"UPDATE activities SET {assignments}, annotated_at = ? WHERE id = ?",
            (*updates.values(), now_utc(), activity["id"]),
        )
        stored = conn.execute(
            f"SELECT {_ACTIVITY_SELECT} FROM activities WHERE id = ?", (activity["id"],)
        ).fetchone()
    result = {
        "updated_fields": caller_fields(updates, {"cleared_channels_json": None}),
        "stored": _activity_out(stored),
        **_clear_notes(cleared, blanked, CLEARABLE_ACTIVITY_FIELDS),
    }
    if remembered:
        result["cleared_measurements"] = remembered
        result["durable_clear_note"] = (
            f"{', '.join(sorted(remembered))} will stay empty through a re-import: a re-sync "
            "carrying the same value is ignored, and a different positive value replaces it."
        )
    if unreadable:
        result["cleared_channels_note"] = _UNREADABLE_CLEAR_NOTE
    return result


def list_activities(
    start: str | None = None,
    end: str | None = None,
    sport: str | None = None,
    include_load: bool = True,
    limit: int = 200,
    athlete_id: int = DEFAULT_ATHLETE_ID,
) -> dict:
    """Stored activities in a date range, newest first, with computed load.

    Dates are `local_date` — the day the athlete rode, not the UTC day. `sport`
    filters on the family ("cycling", "running", "swimming", "other"), which
    deliberately catches every indoor and virtual sub-type; the device's own
    key is in `sub_sport`.

    A ride imported from a payload carrying no activity type has an **unknown**
    sport, not "other", and a sport filter excludes it — it is not known to be
    cycling. That exclusion is reported rather than silent: the response
    carries `excluded_unknown_sport` when the filter hid any, because a ride
    dropping out of a list without a word is how a real session becomes a
    missed-session narrative.
    """
    sport = _one_of(sport, SPORTS, "sport")
    given_limit = limit
    # None/non-numeric reaches this only from an in-process caller — the MCP
    # schema types `limit` as an int — but `int(None)` is a bare TypeError,
    # outside _coach's catch tuple, so it escaped as an ungraceful crash
    # instead of a refusal naming the field. bool (isinstance(True, int) is
    # True) and a non-integral float (1.9) are refused the same way, by the
    # shared coercer — see `training.whole_number`.
    limit = _whole_number(limit, "limit")
    if limit < 1:
        # limit=0 used to report count 0 with truncated=True — a caller reading
        # that as "no activities" instead of "the limit was nonsense" would
        # believe an empty log. Negative limits hit the same LIMIT clause with
        # the same silent misread.
        raise CoachError(f"limit must be at least 1, got {limit}")
    # The query below binds `limit + 1` (one extra row, to tell "there is more"
    # from "exactly limit matched" as a fact rather than a guess). SQLite's
    # INTEGER column is a signed 64-bit value, so a `limit` at or above
    # 2**63 - 1 makes `limit + 1` itself unrepresentable — sqlite3 raises a
    # bare `OverflowError: Python int too large to convert to SQLite INTEGER`
    # out of `conn.execute`, past this function's own guards and reported at
    # the coerced int rather than naming `limit`. Refused here instead, at the
    # value as given, before it reaches the query.
    if limit > 2**63 - 2:
        raise CoachError(f"limit is too large, got {given_limit!r}")
    clauses = ["athlete_id = ?"]
    params: list[Any] = [athlete_id]
    if start:
        clauses.append("local_date >= ?")
        params.append(parse_date(start, "start").isoformat())
    if end:
        clauses.append("local_date <= ?")
        params.append(parse_date(end, "end").isoformat())

    # The date filter alone, kept separately: it is what counts the rides a
    # sport filter would hide rather than report.
    clauses, params, date_clauses, date_params = _scope_by_sport(clauses, params, sport)

    with open_db() as conn:
        # One more than asked for, so "there is more" is a fact rather than the
        # guess `len(rows) == limit` makes when exactly `limit` rows match.
        rows = conn.execute(
            f"SELECT {_ACTIVITY_SELECT} FROM activities WHERE {' AND '.join(clauses)} "
            f"ORDER BY local_date DESC, start_time_utc DESC, id DESC LIMIT ?",
            (*params, limit + 1),
        ).fetchall()
        truncated = len(rows) > limit
        rows = rows[:limit]
        unknown_sport = _unknown_sport_count(conn, date_clauses, date_params, sport)
        history = History(conn, athlete_id) if include_load else None
        activities = []
        for row in rows:
            entry = _activity_out(row)
            if history is not None:
                entry["load"] = _activity_load(history, _dict(row) or {}).as_dict()
            activities.append(entry)

    result: dict[str, Any] = {
        "count": len(activities),
        "start": start,
        "end": end,
        "sport": sport,
        "activities": activities,
        "truncated": truncated,
    }
    if include_load:
        result.update(_aggregate_load(activities))
    else:
        result["total_tss"] = None
    result.update(_unknown_sport_note(unknown_sport))
    return result


def link_activity(
    planned_workout_id: int,
    activity_id: int | None = None,
    garmin_activity_id: str | int | None = None,
    auto: bool = False,
    athlete_id: int = DEFAULT_ATHLETE_ID,
) -> dict:
    """Attach the ride that was done to the session that was planned.

    Pass an activity explicitly, or set `auto` to have the server propose one:
    same `local_date`, same sport family, ranked by how close the duration is
    to the plan. **`auto` only links when there is exactly one candidate.**
    Anything else returns the candidates and links nothing — an automatic match
    that picks the wrong ride out of two on the same day produces a compliance
    report that is confidently about the wrong session, and nothing downstream
    would reveal it.

    Linking marks the session `completed` **only if it was still expected** —
    `planned` or `pushed`. A session the coach marked `skipped` or `missed`
    keeps that status and the response says so: a matching ride is evidence
    about the ride, not a reversal of the decision. An already-`completed`
    session is simply re-linked, which corrects a mislink *to another ride*.
    When the right answer is no ride at all — auto-link took the only activity
    on the day and the session was actually missed — re-linking cannot say so:
    unlink with `update_planned_workout(clear=["linked_activity_id"])`, then
    set the status the session deserves.
    """
    planned_workout_id = _row_id(planned_workout_id, "planned_workout_id")
    with open_db() as conn:
        planned = _dict(
            conn.execute(
                "SELECT * FROM planned_workouts WHERE id = ? AND athlete_id = ?",
                (planned_workout_id, athlete_id),
            ).fetchone()
        )
        if planned is None:
            raise CoachError(f"no planned workout with id {planned_workout_id}")

        chosen: dict | None = None
        candidates: list[dict] = []
        if activity_id is not None or garmin_activity_id is not None:
            chosen = _find_activity(conn, athlete_id, activity_id, garmin_activity_id)
        elif auto:
            try:
                # total_seconds sums the blocks; compute_metrics would expand a
                # 1 Hz power series for the whole session to reach the same number.
                planned_seconds = load_spec(_spec_of(planned)).total_seconds
            except SpecError:
                planned_seconds = None
            # NULL sport means the payload carried no activity type, not that
            # the ride was something other than a bike. Excluding it reported
            # "no cycling activity stored on that date" for a ride sitting in
            # the log on exactly that date — a missed-session narrative for a
            # session that happened.
            rows = conn.execute(
                f"SELECT {_ACTIVITY_SELECT} FROM activities WHERE athlete_id = ? "
                f"AND local_date = ? AND (sport = ? OR sport IS NULL) ORDER BY start_time_utc",
                (athlete_id, planned["scheduled_date"], "cycling"),
            ).fetchall()
            for row in rows:
                entry = _activity_out(row)
                # A negative stored duration is a bad datum, not a fast ride —
                # routed through _positive the same way compute_activity_load
                # and compare_block treat every other stored duration, so a
                # candidate cannot carry a confident nonsense delta.
                duration = _positive(entry["duration_s"])
                if planned_seconds and duration is not None:
                    entry["duration_delta_s"] = round(duration - planned_seconds)
                if entry["sport"] is None:
                    entry["sport_note"] = (
                        "Garmin sent no activity type for this ride, so its sport is unknown. "
                        "It is offered as a candidate rather than hidden."
                    )
                candidates.append(entry)
            # Missing last, not zero. A candidate with no duration sorted as a
            # perfect match and was presented ahead of a near-exact one.
            candidates.sort(
                key=lambda e: (
                    e.get("duration_delta_s") is None,
                    abs(e.get("duration_delta_s") or 0),
                )
            )
            if len(candidates) == 1:
                chosen = _find_activity(conn, athlete_id, candidates[0]["id"], None)
        else:
            raise CoachError("pass activity_id/garmin_activity_id, or auto=true")

        if chosen is None:
            return {
                "linked": False,
                "planned_workout_id": planned_workout_id,
                "scheduled_date": planned["scheduled_date"],
                "candidates": candidates,
                "reason": (
                    "no cycling activity stored on that date"
                    if not candidates
                    else f"{len(candidates)} cycling activities on that date — ambiguous, so "
                    "nothing was linked. Pick one and call link_activity with its id."
                ),
            }

        if chosen["local_date"] != planned["scheduled_date"]:
            date_note = (
                f"the activity is dated {chosen['local_date']} and the session was planned "
                f"for {planned['scheduled_date']}"
            )
        else:
            date_note = None

        # Auto-complete only from a status that means "still expected". A
        # session the coach marked `skipped` or `missed` keeps that: linking a
        # ride to it is evidence about the ride, not a reversal of the
        # decision, and silently flipping it lost the coaching information.
        completes = planned["status"] in AUTO_COMPLETABLE_STATUSES
        if completes:
            # `pre_link_status` non-NULL means exactly one thing: this link
            # auto-completed the session and nothing has written status since
            # (update_planned_workout nulls it the moment a caller passes
            # `status` by hand). An unlink can then revert to it directly,
            # with no guessing from `pushed_to` (a `pushed_to` written later
            # upgrades a recorded `planned` to `pushed`). Only written on this branch
            # — a re-link of an already-`completed` session is a mislink
            # correction, not a fresh completion, and must not overwrite
            # whatever the first link recorded.
            conn.execute(
                "UPDATE planned_workouts SET linked_activity_id = ?, "
                "status = 'completed', pre_link_status = ?, updated_at = ? WHERE id = ?",
                (chosen["id"], planned["status"], now_utc(), planned_workout_id),
            )
        else:
            # A re-link of a session that is already `completed` (mislink
            # correction) or that the coach deliberately left `skipped`/
            # `missed`. `pre_link_status` is untouched: if the first link's
            # value is still sitting there it is still the truth, because
            # any status written by hand since would already have nulled it.
            conn.execute(
                "UPDATE planned_workouts SET linked_activity_id = ?, updated_at = ? WHERE id = ?",
                (chosen["id"], now_utc(), planned_workout_id),
            )
        # Only for a status that is a coaching decision. Firing it on a
        # `completed` session — re-linking one to the correct ride, the routine
        # mislink correction — warned that completion had been withheld from a
        # session that is already completed, and invited a pointless status
        # update to fix nothing.
        status_note = None
        if not completes and planned["status"] != "completed":
            status_note = (
                f"the session stays {planned['status']}; linking did not mark it completed. "
                "Pass status explicitly to update_planned_workout if that is wrong."
            )
        stored = _dict(
            conn.execute(
                "SELECT * FROM planned_workouts WHERE id = ?", (planned_workout_id,)
            ).fetchone()
        )
        load = _activity_load(History(conn, athlete_id), chosen).as_dict()
        # Built before the block commits: a projection error after the UPDATE
        # would report a refusal for a link the database already holds.
        result: dict[str, Any] = {
            "linked": True,
            "planned_workout": _planned_summary(stored or {}),
            "activity": _activity_out(chosen),
            "activity_load": load,
            "next_step": (
                "Call compliance_report to compare what was prescribed against what was ridden."
            ),
        }
    if status_note:
        result["status_unchanged"] = status_note
    if date_note:
        result["warning"] = date_note
    return result


# --------------------------------------------------------------------------
# planning
# --------------------------------------------------------------------------


def save_planned_workouts(workouts: list[dict], athlete_id: int = DEFAULT_ATHLETE_ID) -> dict:
    """Store planned sessions. Each item is {spec, scheduled_date, note?}.

    The spec is the same document `render_garmin` and `render_zwo` consume, and
    it is stored verbatim — a stored plan is directly renderable months later
    with no translation step. Every spec is validated first and an invalid one
    is refused rather than stored: a plan that cannot be rendered is not a
    plan, and the failure would otherwise surface on the morning it was meant
    to be ridden. Warnings are stored alongside rather than blocking.

    Valid items are stored even when others in the same call are refused, so
    one bad session does not lose a week's work. The response says which.

    Note the FTP question. A spec carries its own `ftp`, and it is the FTP at
    the time of writing; if the athlete tests before riding it, the watts in
    the stored spec are stale. `get_week` flags that comparison.
    """
    if not isinstance(workouts, list) or not workouts:
        raise CoachError("workouts must be a non-empty list of {spec, scheduled_date}")

    saved: list[dict] = []
    refused: list[dict] = []
    stamp = now_utc()

    with open_db() as conn:
        _ensure_athlete(conn, athlete_id)
        for index, item in enumerate(workouts):
            if not isinstance(item, dict):
                refused.append({"index": index, "errors": ["item must be an object"]})
                continue
            spec = item.get("spec")
            try:
                when = parse_date(item.get("scheduled_date"), "scheduled_date").isoformat()
            except ValueError as exc:
                refused.append({"index": index, "errors": [str(exc)]})
                continue

            workout, errors, warnings = _validate_spec(spec)
            if workout is None:
                refused.append(
                    {
                        "index": index,
                        "scheduled_date": when,
                        "errors": errors,
                        "reason": "spec is invalid, so it was not stored",
                    }
                )
                continue

            # The same "still expected" set link_activity completes from: a
            # session already ridden, missed or withdrawn is not a clash.
            clash = conn.execute(
                "SELECT id FROM planned_workouts WHERE athlete_id = ? AND scheduled_date = ? "
                f"AND status IN ({', '.join('?' for _ in AUTO_COMPLETABLE_STATUSES)})",
                (athlete_id, when, *AUTO_COMPLETABLE_STATUSES),
            ).fetchall()
            cursor = conn.execute(
                "INSERT INTO planned_workouts (athlete_id, spec_json, scheduled_date, status, "
                "note, warnings_json, created_at, updated_at) VALUES (?, ?, ?, 'planned', ?, ?, "
                "?, ?)",
                (
                    athlete_id,
                    json.dumps(spec, sort_keys=True, ensure_ascii=False),
                    when,
                    _text(item.get("note")),
                    json.dumps(warnings),
                    stamp,
                    stamp,
                ),
            )
            stored = _dict(
                conn.execute(
                    "SELECT * FROM planned_workouts WHERE id = ?", (cursor.lastrowid,)
                ).fetchone()
            )
            entry = _planned_summary(stored or {})
            if clash:
                entry["warning"] = (
                    f"another session is already planned for {when} "
                    f"(id {', '.join(str(row['id']) for row in clash)}). Two sessions on one "
                    "day is a real plan sometimes and a duplicate more often — use "
                    "update_planned_workout to reschedule or skip one if this was not intended."
                )
            saved.append(entry)

    return {
        "saved": len(saved),
        "refused": len(refused),
        "planned_workouts": saved,
        "refusals": refused,
        "next_step": (
            "These specs are renderable as they stand: pass spec_json to render_garmin or "
            "render_zwo. After a successful upload, call "
            "update_planned_workout(status='pushed', pushed_to=...)."
        ),
    }


def update_planned_workout(
    planned_workout_id: int,
    status: str | None = None,
    scheduled_date: str | None = None,
    pushed_to: str | None = None,
    note: str | None = None,
    spec: dict | None = None,
    linked_activity_id: int | None = None,
    clear: list[str] | None = None,
    athlete_id: int = DEFAULT_ATHLETE_ID,
) -> dict:
    """Change a planned session: status, date, push target, note, or the spec itself.

    Statuses: `planned` (written, not sent anywhere), `pushed` (on a platform —
    set this after a verified upload, with `pushed_to`), `completed` (ridden,
    normally set by `link_activity`), `missed` (not done), `skipped`
    (deliberately dropped). The distinction between missed and skipped is
    coaching information, not bookkeeping: one is a plan the athlete could not
    follow, the other a plan the coach withdrew.

    Replacing `spec` re-validates it and refuses an invalid one, exactly as
    `save_planned_workouts` does. A blank `note` is ignored rather than stored;
    `clear=["note"]` empties it, and `clear=["linked_activity_id"]` unlinks the
    ride — the one way back to "nothing was ridden for this" once auto-link has
    guessed wrong. Without it a session linked to the wrong ride and then
    marked `missed` fell out of both of `get_week`'s deviation lists at once,
    and `compliance_report` kept answering about that ride forever.

    `link_activity` is what sets `completed`; clearing the only ride behind it
    without saying otherwise once left a `completed` session with no ride at
    all — invisible to `planned_not_ridden` (no AUTO_COMPLETABLE status left to
    walk back from) and to `ridden_not_planned` (there is no ride). Clearing a
    real link with no explicit `status` in the same call reverts `status` from
    `completed` back to the status `link_activity` auto-completed it FROM —
    `planned` or `pushed` — but only when nothing has set `status` by hand
    since that link; the response says so in `status_reverted_note`. A
    `pushed_to` written while the session is linked upgrades a recorded
    `planned` to `pushed`, since a session on a platform was sent. A `status`
    given in the same call is simply applied, with no note. With no `status`
    and no recorded pre-link status — a hand status write since the link, a
    link that never auto-completed the session (it was already `completed`
    when linked), or a link that predates the record — there is nothing to
    revert to, so `completed` is kept and the response says so in
    `status_kept_note`. A re-link that only corrects which ride is attached
    keeps the first link's record, so unlinking after it still reverts. Pass
    `status` explicitly to set anything else.
    """
    planned_workout_id = _row_id(planned_workout_id, "planned_workout_id")
    updates: dict[str, Any] = {}
    if status is not None:
        updates["status"] = _one_of(status, PLANNED_STATUSES, "status")
        # A status set by hand supersedes the link's bookkeeping: whatever
        # `link_activity` recorded about the status it auto-completed FROM no
        # longer describes what an unlink should revert to, once the caller
        # has stated a status directly. Staged unconditionally — cheap when
        # the column is already NULL, and the only way an unlink can later
        # tell "auto-completed, nothing since" apart from "someone set this
        # status by hand" (see the revert branch below).
        updates["pre_link_status"] = None
    if scheduled_date is not None:
        updates["scheduled_date"] = parse_date(scheduled_date, "scheduled_date").isoformat()
    if pushed_to is not None:
        updates["pushed_to"] = _one_of(pushed_to, PUSH_TARGETS, "pushed_to")
    blanked = _stage_text(updates, {"note": note})
    if linked_activity_id is not None:
        # linked_activity_id=[1] was a bare TypeError escaping _coach.
        updates["linked_activity_id"] = _row_id(linked_activity_id, "linked_activity_id")
    # After every field is staged, so that asking to set and to clear the same
    # one is caught as the contradiction it is rather than silently resolved by
    # whichever line ran last.
    cleared = _stage_clear(updates, clear, CLEARABLE_PLANNED_FIELDS, blanked)

    warnings: list[str] = []
    if spec is not None:
        workout, errors, spec_warnings = _validate_spec(spec)
        if workout is None:
            raise CoachError(
                "the replacement spec is invalid, so nothing was changed: " + "; ".join(errors)
            )
        updates["spec_json"] = json.dumps(spec, sort_keys=True, ensure_ascii=False)
        updates["warnings_json"] = json.dumps(spec_warnings)
        warnings = spec_warnings

    if not updates:
        raise CoachError(_nothing_given(blanked, "nothing to update — pass at least one field"))

    with open_db() as conn:
        row = conn.execute(
            "SELECT * FROM planned_workouts WHERE id = ? AND athlete_id = ?",
            (planned_workout_id, athlete_id),
        ).fetchone()
        if row is None:
            raise CoachError(f"no planned workout with id {planned_workout_id}")
        if updates.get("linked_activity_id") is not None:
            # Only a link *to* something needs a ride to exist. Clearing the
            # column stages a None, and looking that up would refuse the unlink
            # with "pass either activity_id or garmin_activity_id".
            _find_activity(conn, athlete_id, updates["linked_activity_id"], None)

        # The link's record, as of this call: a status written in this call
        # supersedes it, so there is none to read.
        recorded = None if "status" in updates else row["pre_link_status"]
        if pushed_to is not None and recorded == "planned":
            # A push written after the link means the session is on a
            # platform. Reverting an unlink to `planned` would tell the
            # athlete it was never sent and invite a duplicate push. Only a
            # record saying `planned` is upgraded, so a `pushed_to` that
            # predates the link (and a session with no record) changes nothing.
            recorded = "pushed"
            updates["pre_link_status"] = "pushed"

        # `"linked_activity_id" in cleared` is true even when the column was
        # already NULL, so this also requires a link to have actually
        # existed — otherwise a manually `completed` session with no link
        # (ridden on another app) had its status reverted by an unrelated
        # clear. An explicit `status` in the same call always wins, and so
        # does a NULL record: a recorded status is non-NULL only while "this
        # link auto-completed the session and nothing has written status
        # since" is true, so NULL means there is nothing to revert to.
        # Computed once, so the revert and the kept note below are exact
        # complements.
        unlinking_completed = (
            "linked_activity_id" in cleared
            and row["linked_activity_id"] is not None
            and "status" not in updates
            and row["status"] == "completed"
        )
        status_reverted = unlinking_completed and recorded is not None
        if status_reverted:
            # The status `link_activity` auto-completed FROM (upgraded to
            # `pushed` by a later push), not a guess from `pushed_to`, which
            # cannot tell "never pushed" apart from "pushed, then walked back
            # to planned" (`pushed_to` lingers; it is not clearable).
            reverted_status = recorded
            updates["status"] = reverted_status
        # The record is only ever evidence about the link this call cleared,
        # so it goes stale the moment `linked_activity_id` does — reverted or
        # not. Left behind, a later link-then-unlink cycle could read it back
        # as if it described the wrong link.
        if "linked_activity_id" in cleared:
            updates["pre_link_status"] = None

        assignments = ", ".join(f"{key} = ?" for key in updates)
        conn.execute(
            f"UPDATE planned_workouts SET {assignments}, updated_at = ? WHERE id = ?",
            (*updates.values(), now_utc(), planned_workout_id),
        )
        stored = _dict(
            conn.execute(
                "SELECT * FROM planned_workouts WHERE id = ?", (planned_workout_id,)
            ).fetchone()
        )
        # Projected before the block commits: `_planned_summary` parses stored
        # JSON, and a failure after the UPDATE would report a refusal for a
        # write — or a revert — the database already holds.
        summary = _planned_summary(stored or {})

    result: dict[str, Any] = {
        "updated": True,
        # `pre_link_status` is bookkeeping for the next unlink, and a spec is
        # stored as two columns; none of the three is a name the caller passed.
        "updated_fields": caller_fields(updates, _PLANNED_STORAGE_COLUMNS),
        "planned_workout": summary,
        **_clear_notes(cleared, blanked, CLEARABLE_PLANNED_FIELDS),
    }
    if warnings:
        result["spec_warnings"] = warnings
    if updates.get("status") == "pushed" and not (stored or {}).get("pushed_to"):
        result["note"] = (
            "Status is 'pushed' but pushed_to is unset. Record which platform it went to — "
            "otherwise nothing distinguishes a session on the head unit from one in MyWhoosh."
        )
    if status_reverted:
        result["status_reverted_note"] = (
            f"linked_activity_id was cleared with no explicit status, so status reverted from "
            f"completed to {reverted_status}, the status it held before the link (a push "
            "written after the link counts). "
            "A completed session with no ride at all would otherwise be invisible to both "
            "deviation lists in get_week. Pass status explicitly ('missed', 'skipped') if that "
            "is what actually happened."
        )
    elif unlinking_completed:
        result["status_kept_note"] = (
            "linked_activity_id was cleared and status stays completed: there is no recorded "
            "pre-link status to revert to (set by hand, or linked before that was recorded), "
            "so nothing was reverted. Pass status explicitly ('planned', 'missed', 'skipped') "
            "if that is wrong."
        )
    return result


def get_week(
    start: str,
    end: str,
    today: str | None = None,
    athlete_id: int = DEFAULT_ATHLETE_ID,
) -> dict:
    """The plan and the reality for a date range, and where they diverge.

    Returns the planned sessions (each with the block table `describe_spec`
    produces), every stored activity in the range with its computed load, and
    two kinds of deviation:

    * **planned, not ridden** — a session whose date has passed with no
      activity linked and no status explaining it. This is the list to read
      before writing the next week.
    * **ridden, not planned** — an activity linked to no planned session. A
      race-day ride linked to an event is *not* reported here: it was training
      the plan knew about. It still counts in full toward load and CTL.

    `today` defaults to the server's date and decides which planned sessions
    are late rather than merely upcoming; pass the athlete's date explicitly
    when they might differ.

    A planned session whose spec was written against an FTP that has since
    changed is flagged: the watts in it are stale, and rendering it unedited
    prescribes the old intensity.
    """
    first = parse_date(start, "start")
    last = parse_date(end, "end")
    if last < first:
        raise CoachError(f"end ({end}) is before start ({start})")
    reference = _today(today)

    with open_db() as conn:
        planned_rows = [
            _dict(row)
            for row in conn.execute(
                "SELECT * FROM planned_workouts WHERE athlete_id = ? AND scheduled_date "
                "BETWEEN ? AND ? ORDER BY scheduled_date, id",
                (athlete_id, first.isoformat(), last.isoformat()),
            )
        ]
        activity_rows = [
            _dict(row)
            for row in conn.execute(
                f"SELECT {_ACTIVITY_SELECT} FROM activities WHERE athlete_id = ? "
                f"AND local_date BETWEEN ? AND ? ORDER BY local_date, start_time_utc, id",
                (athlete_id, first.isoformat(), last.isoformat()),
            )
        ]
        event_rows = [
            _dict(row)
            for row in conn.execute(
                "SELECT * FROM events WHERE athlete_id = ? AND event_date BETWEEN ? AND ?",
                (athlete_id, first.isoformat(), last.isoformat()),
            )
        ]
        history = History(conn, athlete_id)
        activities = []
        for row in activity_rows:
            assert row is not None
            entry = _activity_out(row)
            entry["load"] = _activity_load(history, row).as_dict()
            activities.append(entry)

        # The FTP each session should have been written against: the one in
        # effect on its own date. Resolving "the latest entry" instead let a
        # future-dated one — a scheduled test result, or a typo — mark this
        # week's correctly-written plans as stale against a number not yet in
        # force.
        ftp_on_date = {
            row["scheduled_date"]: history.ftp(row["scheduled_date"]) for row in planned_rows if row
        }

        # Links are stored on the planned workout, and link_activity permits a
        # cross-date link — a Sunday session ridden Monday. Looking only at
        # plans scheduled inside the window left that ride reported as
        # unplanned in the following week, with the link sitting in the
        # database the whole time.
        activity_ids = [entry["id"] for entry in activities]
        linked_elsewhere: set[int] = set()
        events_by_activity_any_date: dict[int, dict] = {}
        if activity_ids:
            marks = ", ".join("?" for _ in activity_ids)
            linked_elsewhere = {
                row["linked_activity_id"]
                for row in conn.execute(
                    f"SELECT linked_activity_id FROM planned_workouts WHERE athlete_id = ? "
                    f"AND linked_activity_id IN ({marks})",
                    (athlete_id, *activity_ids),
                )
            }
            events_by_activity_any_date = {
                row["linked_activity_id"]: _dict(row) or {}
                for row in conn.execute(
                    f"SELECT * FROM events WHERE athlete_id = ? "
                    f"AND linked_activity_id IN ({marks})",
                    (athlete_id, *activity_ids),
                )
            }

    linked_to_plan = {
        row["linked_activity_id"] for row in planned_rows if row and row["linked_activity_id"]
    } | linked_elsewhere
    # The any-date lookup above already covers every activity in the window, so
    # a window-scoped overlay could only contribute keys nothing looks up.
    event_by_activity = events_by_activity_any_date

    planned: list[dict] = []
    not_ridden: list[dict] = []
    for row in planned_rows:
        assert row is not None
        entry = _planned_summary(row)
        in_effect = ftp_on_date.get(row["scheduled_date"])
        if (
            in_effect
            and entry.get("spec", {}).get("ftp")
            and entry["spec"]["ftp"] != in_effect["value_watts"]
        ):
            entry["stale_ftp"] = (
                f"written against {entry['spec']['ftp']} W; the FTP in effect on "
                f"{row['scheduled_date']} is {in_effect['value_watts']} W "
                f"({in_effect['effective_date']}). Update the spec before rendering, or it "
                "prescribes the wrong intensity."
            )
        planned.append(entry)
        if (
            row["linked_activity_id"] is None
            and row["status"] in AUTO_COMPLETABLE_STATUSES
            and parse_date(row["scheduled_date"], "scheduled_date") < reference
        ):
            not_ridden.append(
                {
                    "planned_workout_id": row["id"],
                    "scheduled_date": row["scheduled_date"],
                    "summary": entry.get("summary"),
                    "status": row["status"],
                    "sentence": (
                        f"{entry.get('summary', 'a planned session')} was scheduled for "
                        f"{row['scheduled_date']} and no ride is linked to it"
                    ),
                }
            )

    unplanned: list[dict] = []
    for entry in activities:
        if entry["id"] in linked_to_plan:
            continue
        event = event_by_activity.get(entry["id"])
        if event:
            entry["event"] = {"id": event["id"], "name": event["name"]}
            continue
        # `entry` came from `_activity_out` above, which already routes
        # `duration_s` through `_positive` — a placeholder 0 or a bad negative
        # is None here already, so `format_duration_or` prints "unknown"
        # rather than "00:00"/"-1:59:00" without a second guard on this read.
        unplanned.append(
            {
                "activity_id": entry["id"],
                "local_date": entry["local_date"],
                "sport": entry["sport"],
                "name": entry["name"],
                "duration": format_duration_or(entry["duration_s"], "unknown"),
                "tss": (entry.get("load") or {}).get("tss"),
                "sentence": (
                    f"{entry['local_date']}: {entry['name'] or entry['sport']}, "
                    f"{format_duration_or(entry['duration_s'], 'unknown duration')}, was "
                    "ridden with nothing planned for it"
                ),
            }
        )

    aggregate = _aggregate_load(activities)
    # The same scored/unscored accounting the actuals get. A stored spec that no
    # longer validates has no planned_tss, and summing past it folded the
    # session to zero — so a week with one corrupt spec read as over-performed,
    # which is the null-folds-to-zero pattern _aggregate_load exists to stop,
    # surviving on the other side of the same summary.
    planned_scored = [entry for entry in planned if entry.get("planned_tss") is not None]
    planned_unscored = [entry for entry in planned if entry.get("planned_tss") is None]
    planned_tss = sum(entry["planned_tss"] for entry in planned_scored)
    return {
        "start": first.isoformat(),
        "end": last.isoformat(),
        "today": reference.isoformat(),
        "planned_workouts": planned,
        "activities": activities,
        "events": [_event_out(row) for row in event_rows if row],
        "totals": {
            "planned_sessions": len(planned),
            "activities": len(activities),
            "planned_tss": round(planned_tss, 1),
            "planned_sessions_scored": len(planned_scored),
            "planned_sessions_unscored": len(planned_unscored),
            **(
                {
                    "planned_unscored_warning": _unscored_warning(
                        len(planned_unscored),
                        ("planned session", "planned sessions"),
                        "planned_tss",
                        "See spec_errors on those entries.",
                        [entry["id"] for entry in planned_unscored],
                    )
                }
                if planned_unscored
                else {}
            ),
            "actual_tss": aggregate["total_tss"],
            "activities_scored": aggregate["scored"],
            "activities_unscored": aggregate["unscored"],
            "by_method": aggregate["by_method"],
            # planned_tss is always power-based, so a like-for-like reading of
            # the two numbers depends on knowing what actual_tss is made of.
            **{
                key: aggregate[key]
                for key in ("mixed_methods_warning", "unscored_warning")
                if key in aggregate
            },
        },
        "deviations": {
            "planned_not_ridden": not_ridden,
            "ridden_not_planned": unplanned,
        },
    }


# --------------------------------------------------------------------------
# analysis
# --------------------------------------------------------------------------


def _form_seed(value: Any, what: str) -> float:
    number = _real_number(value, what)
    if not (0 <= number <= MAX_FORM_SEED):
        raise CoachError(f"{what} must be between 0 and {MAX_FORM_SEED:g}, got {value!r}")
    return number


def compute_load(
    start: str | None = None,
    end: str | None = None,
    activity_ids: list[int] | None = None,
    sport: str | None = None,
    athlete_id: int = DEFAULT_ATHLETE_ID,
) -> dict:
    """Training load per activity, each scored against the figures of its own date.

    Power first: TSS = duration_h x IF^2 x 100 with IF = NP / FTP, where FTP is
    the entry in effect on the ride's date, not today's. When a ride has no
    normalised power, average power is used and the result is flagged
    `no_normalized_power` — NP is never below average, so that number
    understates a variable ride.

    Without power, the fallback is hrTSS: the same formula with
    (average HR / threshold HR) in place of the power ratio. **The two are not
    comparable.** hrTSS cannot see variability, so thirty sprints and a steady
    tempo ride at the same average HR score identically; cardiac drift inflates
    long rides; and it inherits every error in the threshold HR, which is often
    itself an estimate from max HR. `method` on each row says which was used,
    and `by_method` counts them — a week whose total mixes both is a week whose
    total means less than it looks.

    Rides with neither power nor heart rate return a null TSS and a reason,
    never a zero. A zero would be indistinguishable from a rest day.
    """
    sport = _one_of(sport, SPORTS, "sport")
    if activity_ids is not None and not activity_ids:
        # An empty list is a filter that matched nothing, not an absent filter.
        # Falling through to "no id clause" scored the athlete's entire history
        # and returned it as this selection's total — a plausible wrong number,
        # which is worse than an empty one.
        return {
            "count": 0,
            "activities": [],
            # Through the aggregator, so this shape cannot drift from the one
            # the normal path returns as that function grows keys.
            **_aggregate_load([]),
            "note": "activity_ids was an empty list, so nothing was selected.",
        }
    clauses = ["athlete_id = ?"]
    params: list[Any] = [athlete_id]
    if activity_ids:
        clauses.append(f"id IN ({', '.join('?' for _ in activity_ids)})")
        params.extend(_row_id(value, "activity_ids") for value in activity_ids)
    if start:
        clauses.append("local_date >= ?")
        params.append(parse_date(start, "start").isoformat())
    if end:
        clauses.append("local_date <= ?")
        params.append(parse_date(end, "end").isoformat())
    clauses, params, unfiltered_clauses, unfiltered_params = _scope_by_sport(clauses, params, sport)

    rows_out: list[dict] = []
    with open_db() as conn:
        history = History(conn, athlete_id)
        for row in conn.execute(
            f"SELECT {_ACTIVITY_SELECT} FROM activities WHERE {' AND '.join(clauses)} "
            f"ORDER BY local_date, id",
            params,
        ):
            activity = _dict(row) or {}
            load = _activity_load(history, activity)
            rows_out.append(
                {
                    "activity_id": activity["id"],
                    "garmin_activity_id": activity["garmin_activity_id"],
                    "local_date": activity["local_date"],
                    "name": activity["name"],
                    "sport": activity["sport"],
                    # Through `_positive`, same as every other display surface —
                    # a placeholder 0 or a bad negative datum must not print as
                    # "00:00" or "-1:59:00" next to a null TSS as if it were a
                    # real reading.
                    "duration": format_duration_or(_positive(activity["duration_s"]), "unknown"),
                    "normalized_power": _positive(activity["normalized_power"]),
                    "avg_power": _positive(activity["avg_power"]),
                    "avg_hr": _positive(activity["avg_hr"]),
                    **load.as_dict(),
                }
            )

        unknown_sport = _unknown_sport_count(conn, unfiltered_clauses, unfiltered_params, sport)

    return {
        "count": len(rows_out),
        "activities": rows_out,
        **_aggregate_load(rows_out),
        **_unknown_sport_note(unknown_sport),
    }


def get_form(
    start: str,
    end: str,
    seed_ctl: float = 0.0,
    seed_atl: float = 0.0,
    athlete_id: int = DEFAULT_ATHLETE_ID,
) -> dict:
    """CTL, ATL and TSB across a date range, from the stored activities.

    The standard exponentially weighted model, stepped once per calendar day
    including rest days:

        CTL(d) = CTL(d-1) + (TSS(d) - CTL(d-1)) / 42     "fitness"
        ATL(d) = ATL(d-1) + (TSS(d) - ATL(d-1)) / 7      "fatigue"
        TSB(d) = CTL(d-1) - ATL(d-1)                     "form"

    TSB is **yesterday's** balance — the form carried into a day, before that
    day's session lands on it. Some tools report same-day CTL - ATL instead;
    the two differ by about the size of a session, which is the difference
    between reading a Tuesday as fresh and reading it as buried.

    The walk starts at the earliest stored activity so that CTL entering the
    window is built from real history. Where that run-up is shorter than 42
    days the numbers are still climbing out of their starting value and are
    reported as `warmup_incomplete`: an athlete whose first import is three
    weeks old has a CTL that says more about the import date than about them.
    Pass `seed_ctl`/`seed_atl` if better starting values are known; each is
    refused outside 0..`MAX_FORM_SEED` (300), and a NaN or infinite one by name.

    At most five years (`MAX_FORM_SPAN_DAYS`) in one call: this walks a day at
    a time and returns a point for each, so an unbounded "all history" window
    is a hang rather than an answer. A wider range is refused with the bound
    named.

    A ride that could not be scored contributes nothing, so its day steps as
    though it were a rest day. `compute_activity_load` leaves a TSS null for
    four distinct reasons — no power and no heart rate; power but no FTP in
    effect on that date; heart rate but no threshold HR; no duration — and two
    of them are fixed by logging an earlier figure rather than by importing
    more rides, which is why the count is reported rather than explained away.
    No load is invented for it; instead `unscored` and `unscored_warning` say
    how many there were, because a season with a dozen of them produces a
    declining CTL indistinguishable from detraining.

    **Cross-check this against the Garmin MCP's `get_training_load_trend`.**
    Garmin computes from every activity it holds, this from what has been
    imported, and it uses its own load metric rather than TSS. A disagreement
    is information — usually a gap in what was imported, or rides scored by
    heart rate here — and it is worth finding the cause rather than splitting
    the difference between two numbers, only one of which you can explain.
    """
    seed_ctl = _form_seed(seed_ctl, "seed_ctl")
    seed_atl = _form_seed(seed_atl, "seed_atl")
    first = parse_date(start, "start")
    last = parse_date(end, "end")
    if last < first:
        raise CoachError(f"end ({end}) is before start ({start})")
    # Unlike `get_week`, which is a SQL BETWEEN, this walks one day at a time
    # and materialises a point per day. "All history" spelled as
    # 0001-01-01..9999-12-31 — a plausible guess for a model that has not been
    # told a bound — is 3.65 million of them: not slow, hung. A window nobody
    # would ask for on purpose is a refusal with the bound named in it.
    span = (last - first).days + 1
    if span > MAX_FORM_SPAN_DAYS:
        raise CoachError(
            f"{start}..{end} is {span} days; get_form covers at most {MAX_FORM_SPAN_DAYS} "
            f"({MAX_FORM_SPAN_DAYS // 365} years) in one call, because it steps a day at a "
            "time and returns a point for each. Ask for the range you mean to read."
        )

    # The walk is bounded at both ends: the window by the span cap above, the
    # run-up by this. Together they cap the number of days stepped whatever
    # dates arrive, from the caller or from a stored row.
    #
    # Clamp before subtracting, not after: `first - timedelta(...)` for any
    # `first` within MAX_FORM_RUNUP_DAYS of date.min overflows (`OverflowError`,
    # an ArithmeticError _coach's catch list did not cover) before `max()` ever
    # runs. date - date never overflows, so compare durations instead of
    # computing the out-of-range date at all.
    if (first - PLAUSIBLE_DATE_FLOOR) < timedelta(days=MAX_FORM_RUNUP_DAYS):
        runup_floor = PLAUSIBLE_DATE_FLOOR
    else:
        runup_floor = first - timedelta(days=MAX_FORM_RUNUP_DAYS)

    daily: dict[date, float] = {}
    methods: dict[str, int] = {}
    earliest: date | None = None
    unscored = 0
    implausible: list[str] = []
    capped = 0
    with open_db() as conn:
        history = History(conn, athlete_id)
        for row in conn.execute(
            f"SELECT {_ACTIVITY_SELECT} FROM activities WHERE athlete_id = ? "
            f"AND local_date <= ? ORDER BY local_date",
            (athlete_id, last.isoformat()),
        ):
            activity = _dict(row) or {}
            day = parse_date(activity["local_date"], "local_date")
            if PLAUSIBLE_DATE_FLOOR <= day < runup_floor:
                # Real training, just too far back to feed the walk at all —
                # counted so the response can say the run-up was cut, and
                # skipped before scoring, so a ride the walk will never use
                # cannot still show up in `methods` or `unscored`. Scoring it
                # anyway and filtering the result afterward is exactly what
                # let a stray HR ride outside the window trip
                # mixed_methods_warning for a window it played no part in.
                capped += 1
                continue
            if day < PLAUSIBLE_DATE_FLOOR:
                # Import refuses these now, but a row stored before that rule
                # existed would still drag `earliest` — and with it the walk —
                # back to year 1. Excluded from the walk entirely, same as a
                # capped ride: it is outside every window anyone will ask for.
                implausible.append(activity["local_date"])
                continue
            earliest = day if earliest is None else min(earliest, day)
            load = _activity_load(history, activity)
            methods[load.method] = methods.get(load.method, 0) + 1
            if load.tss is not None:
                daily[day] = daily.get(day, 0.0) + load.tss
            else:
                # Counted, not invented. A ride with no power and no heart rate
                # contributes nothing to the smoothing, so its day steps as a
                # rest day — and a season with fifteen of them produces a CTL
                # that looks like detraining. The number cannot be repaired
                # here; saying it is missing is the whole of the fix.
                unscored += 1

    # Every entry in `daily` is already inside [runup_floor, last] — capped and
    # implausible rows never reached the scoring branch above, so there is
    # nothing left to filter out here.
    points = form_series(daily, first, last, seed_ctl=seed_ctl, seed_atl=seed_atl)
    runup_days = (first - earliest).days if earliest else 0

    result: dict[str, Any] = {
        "start": first.isoformat(),
        "end": last.isoformat(),
        "series": [point.as_dict() for point in points],
        "constants": {"ctl_days": 42, "atl_days": 7, "tsb": "yesterday's CTL minus ATL"},
        "methods": methods,
        "history_days_before_start": max(runup_days, 0),
    }
    if points:
        latest = points[-1]
        result["latest"] = latest.as_dict()
        result["sentence"] = (
            f"On {latest.day.isoformat()}: CTL {latest.ctl:.0f}, ATL {latest.atl:.0f}, "
            f"TSB {latest.tsb:+.0f}."
        )
    if runup_days < 42:
        result["warmup_incomplete"] = (
            f"Only {max(runup_days, 0)} days of history precede {first.isoformat()}, and CTL "
            "needs about 42 to stop being dominated by its starting value. These figures are "
            "an underestimate — import more history, or pass seed_ctl/seed_atl."
        )
    if capped:
        result["runup_capped"] = (
            f"{_plural(capped, 'ride')} {_agree(capped, 'sit')} more than "
            f"{MAX_FORM_RUNUP_DAYS} days before {first.isoformat()} and did not feed the CTL "
            "entering this window. Nothing needs that much run-up — 42 days is where CTL stops "
            "depending on where it started — but it means these figures are not built from the "
            "whole log."
        )
    if implausible:
        result["excluded_implausible_dates"] = sorted(set(implausible))
        result["excluded_implausible_note"] = (
            f"{_plural(len(implausible), 'stored ride')} "
            f"{_agree(len(implausible), 'carry')} a date before "
            f"{PLAUSIBLE_DATE_FLOOR.isoformat()} and {_agree(len(implausible), 'was')} left out "
            "of the run-up: a sentinel date would otherwise start the walk two thousand years "
            "early. Import refuses these now; these rows predate that."
        )
    if unscored:
        result["unscored"] = unscored
        result["unscored_warning"] = _unscored_warning(
            unscored,
            ("activity", "activities"),
            "these figures",
            "An unscored ride's day is stepped as though it were a rest day, so CTL and ATL "
            "read low. Counted over the rides these figures are built from, up to "
            f"{last.isoformat()} — a ride capped out of the run-up (see runup_capped) is not "
            "counted here, because it played no part in the walk. compute_load says why, per "
            "ride.",
            understates="the load behind them",
        )
    if methods.get("hr"):
        result["mixed_methods_warning"] = (
            f"{methods['hr']} activities were scored from heart rate rather than power. "
            "hrTSS is not the same quantity as power TSS; a CTL built from both is an "
            "approximation."
        )
    return result


def _planned_blocks(spec: dict) -> list[dict]:
    """Every executable block of a spec in ride order, with target watts.

    Repeats are expanded, because that is what the laps on a head unit look
    like: three intervals in a repeat are three laps, not one.
    """
    workout = load_spec(spec)
    blocks = []
    for index, block in enumerate(workout.steps(), start=1):
        if block.kind == "free":
            low = high = None
        elif block.kind == "ramp":
            ends = sorted((workout.watts(block.p_from), workout.watts(block.p_to)))
            low, high = ends[0], ends[1]
        else:
            low = workout.watts(block.p_low)
            high = workout.watts(block.p_high)
        blocks.append(
            {
                "index": index,
                "role": block.role,
                "kind": block.kind,
                "duration_s": block.duration_s,
                "low_w": low,
                "high_w": high,
                "hr_note": block.hr_note,
            }
        )
    return blocks


def _compliance_verdict(alignment: str, deviating: list[dict], unverifiable: list[dict]) -> str:
    """One word for the session: what the comparison actually established.

    `unverifiable` is its own answer, and **any** unverifiable block earns it —
    not only a session where every block is one. Requiring all of them meant a
    single clean warmup in front of five no-power intervals returned
    `as_prescribed`, asserting five untestable blocks had been held.

    A deviation still outranks an unverifiable block: something is known to
    have gone differently, which is the more useful thing to say.

    The three lists come from `classify_block`, which partitions every block
    into exactly one of them — so `as_prescribed` is reached only when every
    block was checked and every check passed, rather than by falling through
    the buckets nothing claimed.
    """
    if alignment != "by_lap":
        return "no_block_data"
    if deviating:
        return "deviated"
    if unverifiable:
        return "unverifiable"
    return "as_prescribed"


def compliance_report(
    planned_workout_id: int,
    activity_id: int | None = None,
    athlete_id: int = DEFAULT_ATHLETE_ID,
) -> dict:
    """What was prescribed against what was ridden, block by block where possible.

    Uses the activity linked to the planned session unless `activity_id`
    overrides it. When laps are stored and their count matches the plan's
    executable blocks — repeats expanded, because three intervals are three
    laps — each block is compared against its lap and the finding is written
    out as a sentence: "the second block fell to 228 W against a 250 W target".

    When the counts differ, no pairing is invented. Aligning six laps against
    nine blocks by position produces confident statements about the wrong
    intervals, and a lap count rarely matches a plan exactly — an athlete who
    presses lap at a junction, or a head unit that auto-laps every 5 km, breaks
    it. The laps are returned as they are, with the summary comparison, and the
    mismatch is stated.

    With no laps at all, only durations and average intensity can be compared.
    That distinguishes a session that was shortened from one that was not; it
    cannot distinguish an interval session ridden properly from the same
    average ridden as steady tempo.

    A tolerance of 5% of the target either side counts as on target — a
    trainer holds a watt target far more tightly than a road ever will. Note
    that this is **not** the band `render_garmin` writes to the head unit,
    which is 2% for intervals, 5% at the easy end, and whatever
    `garmin_target_band_pct` says when the spec sets it. The two are measuring
    different things: the rendered band is what the athlete was told to hold,
    this one is how far off a lap average has to be before it is worth
    mentioning. An athlete riding the top edge of a 2% displayed band is inside
    this tolerance and reads as on target, which is the intended answer. A
    recovery, warmup or cooldown block ridden below its target is reported as
    `easier_than_target` and does not count against compliance: that target is
    a ceiling, and spinning easier than prescribed on a recovery is the session
    working, not failing. A block cut short is still a deviation even when the
    watts were right — and it is a deviation whether or not a power meter was
    running, because duration is verifiable without one. Each block carries two
    verdicts for that reason: `verdict` for power, `duration_verdict` for time.

    `off_target_blocks` counts wrong power and `off_duration_blocks` counts
    short or long. Every block then lands in exactly one of
    `deviating_blocks`, `unverifiable_blocks` and `compliant_blocks`: a block
    is unverifiable when its power could not be checked (`no_power`) or its lap
    carried no duration at all, and compliant only when everything asked of it
    was checked and held. The session `verdict` is `deviated` if anything
    deviated, else `unverifiable` if **any** block could not be checked — one
    clean warmup in front of five no-power intervals is not evidence the
    intervals were ridden — else `as_prescribed`.
    """
    planned_workout_id = _row_id(planned_workout_id, "planned_workout_id")
    with open_db() as conn:
        planned = _dict(
            conn.execute(
                "SELECT * FROM planned_workouts WHERE id = ? AND athlete_id = ?",
                (planned_workout_id, athlete_id),
            ).fetchone()
        )
        if planned is None:
            raise CoachError(f"no planned workout with id {planned_workout_id}")

        target_id = activity_id if activity_id is not None else planned["linked_activity_id"]
        if target_id is None:
            raise CoachError(
                f"planned workout {planned_workout_id} has no activity linked to it. Call "
                "link_activity first, or pass activity_id."
            )
        activity = _find_activity(conn, athlete_id, target_id, None)
        laps = [
            _lap_out(row)
            for row in conn.execute(
                "SELECT * FROM activity_laps WHERE activity_id = ? ORDER BY lap_index",
                (activity["id"],),
            )
        ]
        history = History(conn, athlete_id)
        load = _activity_load(history, activity)
        ftp_entry = history.ftp(activity["local_date"])

    spec = _spec_of(planned)
    try:
        workout = load_spec(spec)
    except SpecError as exc:
        raise CoachError(
            "the stored spec no longer validates, so there is nothing to compare against: "
            + "; ".join(exc.errors)
        ) from None
    metrics = compute_metrics(workout)
    blocks = _planned_blocks(spec)

    comparisons: list[dict] = []
    alignment = "none"
    if laps and len(laps) == len(blocks):
        alignment = "by_lap"
        for block, lap in zip(blocks, laps, strict=True):
            comparisons.append(
                compare_block(
                    block["index"],
                    block["role"],
                    block["duration_s"],
                    block["low_w"],
                    block["high_w"],
                    lap,
                ).as_dict()
            )
    elif laps:
        alignment = "mismatch"

    planned_seconds = metrics.total_seconds
    # Through `_positive`, not `activity.get("duration_s")` alone. A ride
    # imported from a thin payload carries no duration — tolerated and
    # flagged `no_duration`, not rejected — and a stored 0 is the same
    # placeholder, not a ride that took no time. Either one, read as a
    # measurement, reported "rode 00:00" and then asserted the ride was the
    # whole planned session shorter than planned. A deviation nobody rode is
    # worse than no answer.
    actual_seconds = _positive(activity.get("duration_s"))
    actual_np = _positive(activity.get("normalized_power")) or _positive(activity.get("avg_power"))
    summary_sentences: list[str] = [
        f"Planned {format_duration(planned_seconds)} at IF "
        f"{metrics.intensity_factor:.2f} (NP {metrics.normalised_power} W, "
        f"TSS {metrics.tss:.0f}); rode {format_duration_or(actual_seconds, 'an unknown time')}"
        + (f" at {round(actual_np)} W" if actual_np else "")
        + (f" for {load.tss:.0f} TSS" if load.tss is not None else "")
        + "."
    ]
    if actual_seconds is None:
        summary_sentences.append(
            "This ride carries no duration, so it could not be checked against the "
            f"{format_duration(planned_seconds)} planned."
        )
    else:
        duration_delta = actual_seconds - planned_seconds
        if abs(duration_delta) >= max(120, planned_seconds * 0.05):
            summary_sentences.append(
                f"The ride was {format_duration(abs(round(duration_delta)))} "
                f"{'longer' if duration_delta > 0 else 'shorter'} than planned."
            )
    if alignment == "mismatch":
        summary_sentences.append(
            f"{len(laps)} laps were recorded against {len(blocks)} planned blocks, so no "
            "block-by-block comparison was made."
        )
    elif not laps:
        summary_sentences.append(
            "No laps are stored for this ride, so only totals could be compared. Import them "
            "with import_activity_laps to see the session block by block."
        )
    summary_sentences.extend(entry["sentence"] for entry in comparisons)

    # "Deviated" has to include a block that was cut short, not only one ridden
    # at the wrong power. A 10-minute interval abandoned after 5 at exactly the
    # right watts was reported as prescribed, which is the opposite of what
    # happened. These two count each axis; `classify_block` is what decides
    # what the block as a whole is evidence of, so a block that is unverifiable
    # on power and short on time is counted once, as a deviation.
    off_target = [entry for entry in comparisons if entry["verdict"] in DEVIATING_VERDICTS]
    off_duration = [
        entry for entry in comparisons if entry["duration_verdict"] in DEVIATING_DURATION_VERDICTS
    ]
    classes: dict[str, list[dict]] = {name: [] for name in BLOCK_CLASSES}
    for entry in comparisons:
        classes[classify_block(entry)].append(entry)
    deviating = classes["deviating"]
    unverifiable = classes["unverifiable"]
    return {
        "planned_workout_id": planned_workout_id,
        "activity_id": activity["id"],
        "scheduled_date": planned["scheduled_date"],
        "ridden_date": activity["local_date"],
        "date_matches": planned["scheduled_date"] == activity["local_date"],
        "alignment": alignment,
        "ftp_used_w": ftp_entry["value_watts"] if ftp_entry else None,
        "spec_ftp_w": spec.get("ftp"),
        "planned": {
            "name": workout.name,
            "duration": format_duration(planned_seconds),
            "duration_s": planned_seconds,
            "normalized_power_w": metrics.normalised_power,
            "intensity_factor": round(metrics.intensity_factor, 3),
            "tss": round(metrics.tss, 1),
            "blocks": blocks,
        },
        "actual": {
            "name": activity["name"],
            "duration": format_duration_or(actual_seconds, "unknown"),
            "duration_s": actual_seconds,
            # Through `_positive`, the same guard `actual_seconds` uses above —
            # a no-meter or no-strap ride stores 0 for these, and read raw that
            # sits next to `reason: "... neither power nor heart rate"` as a
            # fabricated deviation, right where a reader looks first.
            "normalized_power_w": _positive(activity.get("normalized_power")),
            "avg_power_w": _positive(activity.get("avg_power")),
            "avg_hr": _positive(activity.get("avg_hr")),
            "rpe": activity.get("rpe"),
            "feel": activity.get("feel"),
            **load.as_dict(),
        },
        "blocks": comparisons,
        # Laps are returned whenever they exist, including on a count mismatch:
        # that is precisely the case where no comparison could be made and the
        # caller has to look at them.
        "laps": laps,
        "off_target_blocks": len(off_target),
        "off_duration_blocks": len(off_duration),
        "deviating_blocks": len(deviating),
        "unverifiable_blocks": len(unverifiable),
        "compliant_blocks": len(classes["compliant"]),
        "sentences": summary_sentences,
        "verdict": _compliance_verdict(alignment, deviating, unverifiable),
    }


# --------------------------------------------------------------------------
# maintenance
# --------------------------------------------------------------------------

#: Export and restore order: parents first. `events` and `planned_workouts`
#: both carry a `linked_activity_id`, so they must be inserted after the
#: activities they point at or the restore fails on a foreign key. Deletion
#: walks this list in reverse for the same reason.
#: `meal_items` and `food_log` point at ingredients and meals, so those come
#: first; `activity_laps` and `meal_items` carry no athlete of their own and
#: are scoped through their parent below.
_EXPORT_TABLES = (
    "athlete",
    "ftp_history",
    "weight_history",
    "hr_history",
    "activities",
    "activity_laps",
    "events",
    "planned_workouts",
    "nutrition_goals",
    "ingredients",
    "meals",
    "meal_items",
    "food_log",
    "daily_targets",
)

#: Tables with no `athlete_id`, and the query that scopes each to one athlete.
#: Exporting all of their rows for a single athlete would ship another
#: athlete's data; the coach layer's `activity_laps` had this shape first.
_PARENT_SCOPED = {
    "activity_laps": (
        "SELECT * FROM activity_laps WHERE activity_id IN "
        "(SELECT id FROM activities WHERE athlete_id = ?) ORDER BY rowid"
    ),
    "meal_items": (
        "SELECT * FROM meal_items WHERE meal_id IN "
        "(SELECT id FROM meals WHERE athlete_id = ?) ORDER BY rowid"
    ),
}


def export_data(athlete_id: int | None = None) -> dict:
    """The whole database as JSON, with a digest of the content.

    Every row of every table, `raw_json` included, so a restore is lossless.
    `digest` covers the `data` object exactly as returned: pass it back to
    `import_data` as `expected_digest` and a restore that lost or altered a row
    on the way through is refused rather than silently applied. That matters
    here more than anywhere else in this server — a restore overwrites, and
    there is nothing to compare against afterwards.

    Omit `athlete_id` to export everything.
    """
    data: dict[str, list[dict]] = {}
    with open_db() as conn:
        version = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()["v"]
        for table in _EXPORT_TABLES:
            if athlete_id is None:
                rows = conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            elif table in _PARENT_SCOPED:
                rows = conn.execute(_PARENT_SCOPED[table], (athlete_id,)).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT * FROM {table} WHERE athlete_id = ? ORDER BY rowid", (athlete_id,)
                ).fetchall()
            data[table] = [_dict(row) or {} for row in rows]

    payload = {"schema_version": int(version or 0), "athlete_id": athlete_id, "tables": data}
    return {
        "data": payload,
        "digest": payload_digest(payload),
        "counts": {table: len(rows) for table, rows in data.items()},
        "note": (
            "Pass `data` and `digest` to import_data to restore. Keep the digest with the "
            "file; it is the only way to tell a truncated copy from a complete one."
        ),
    }


def _birth_year_limits() -> tuple[float, float]:
    # A call, not a constant: the ceiling is this year, and a server that
    # stays up over New Year must not refuse a birth year the write tool takes.
    return (BIRTH_YEAR_FLOOR, date.today().year)


#: A measured column with no ceiling the write side agrees on: a floor of 0,
#: type and finiteness. A logged ingredient can reach 5000 g x 900 kcal/100 g,
#: and an estimate is capped lower, so no one constant fits `food_log`.
_AT_LEAST_ZERO = (0.0, math.inf)

#: SQLite's INTEGER is signed 64-bit. Past it the driver raises an
#: `OverflowError` that names no cell, after the delete sweep.
_SQLITE_INT = (-(2**63), 2**63 - 1)

#: The numeric cells a restore checks, per table: column -> (kind, limits,
#: nullable). Limits are the ones the write tools enforce, so a restored
#: database cannot hold what the tools would have refused. `limits` is a range,
#: a callable returning one, or None for "type and finiteness only" — which is
#: what `activities` and `activity_laps` use: their measured columns take a
#: legacy zero, negative or fractional heart rate that the read side already
#: treats as absent, so only text, a bool and a non-finite number are refused.
#: `nullable` follows the schema: a NOT NULL column that is null is refused
#: here as well as by the required-column pass, with the same message, and a
#: test pins that the two agree.
#:
#: `events.finish_time_s` has no range beyond SQLite's own on purpose. Every
#: pre-0.3.0 release could store a 0 or negative placeholder there and the read
#: side already treats it as absent, so refusing the restore over one would lose
#: the whole database to protect a value nothing trusts. Text or a list is still
#: refused: that is corruption, not a legacy. A duration in text ("1:02:03") is
#: neither, and is normalised to seconds (`_RESTORE_DURATION_COLUMNS`).
#:
#: `daily_targets` takes `confirm_targets`' own ranges. The per-athlete BMR floor
#: is a runtime check against the profile and is deliberately not applied here.
#: `food_log.grams` and `meal_items.grams` take a floor only: a logged ingredient
#: and a meal saved by portions (`count x default_portion_g`, uncapped) can both
#: pass `GRAMS_LIMITS`, and a batch-cook meal must not make the author's own
#: backup unrestorable.
_RESTORE_NUMERIC_COLUMNS: dict[str, dict[str, tuple[str, Any, bool]]] = {
    "athlete": {
        "height_cm": ("real", HEIGHT_LIMITS_CM, True),
        "birth_year": ("int", _birth_year_limits, True),
    },
    "ftp_history": {"value_watts": ("int", FTP_PLAUSIBLE_W, False)},
    "weight_history": {"value_kg": ("real", WEIGHT_LIMITS_KG, False)},
    "hr_history": {
        "threshold_hr": ("int", HR_LIMITS, True),
        "max_hr": ("int", HR_LIMITS, True),
        "resting_hr": ("int", HR_LIMITS, True),
    },
    # `athlete_id` is checked wherever it is half of a unique key, so two keys
    # that SQLite's affinity would make equal ("1" and 1) are compared as equal.
    "activities": {
        "athlete_id": ("int", _SQLITE_INT, False),
        "duration_s": ("real", None, True),
        "moving_duration_s": ("real", None, True),
        "distance_m": ("real", None, True),
        "elevation_gain_m": ("real", None, True),
        # `real` even for the INTEGER-affinity heart rates: a legacy fractional
        # one stored under REAL affinity must not block a restore.
        "avg_hr": ("real", None, True),
        "max_hr": ("real", None, True),
        "avg_power": ("real", None, True),
        "max_power": ("real", None, True),
        "normalized_power": ("real", None, True),
        "calories": ("real", None, True),
    },
    "activity_laps": {
        "lap_index": ("int", _SQLITE_INT, False),
        "duration_s": ("real", None, True),
        "moving_duration_s": ("real", None, True),
        "distance_m": ("real", None, True),
        "avg_power": ("real", None, True),
        "max_power": ("real", None, True),
        "normalized_power": ("real", None, True),
        "avg_hr": ("real", None, True),
        "max_hr": ("real", None, True),
        "avg_cadence": ("real", None, True),
        "elevation_gain_m": ("real", None, True),
    },
    "events": {
        "finish_time_s": ("int", _SQLITE_INT, True),
        # `add_event`/`update_event` refuse a negative or non-numeric figure.
        "distance_km": ("real", _AT_LEAST_ZERO, True),
        "elevation_m": ("real", _AT_LEAST_ZERO, True),
    },
    "nutrition_goals": {
        "target_weight_kg": ("real", WEIGHT_LIMITS_KG, True),
        "milestone_weight_kg": ("real", WEIGHT_LIMITS_KG, True),
        "rate_kg_per_week": ("real", RATE_KG_PER_WEEK_LIMITS, True),
    },
    "ingredients": {
        "athlete_id": ("int", _SQLITE_INT, False),
        "kcal_100g": ("real", KCAL_100G_LIMITS, False),
        "protein_100g": ("real", MACRO_100G_LIMITS, False),
        "fiber_100g": ("real", MACRO_100G_LIMITS, False),
        "carbs_100g": ("real", MACRO_100G_LIMITS, True),
        "fat_100g": ("real", MACRO_100G_LIMITS, True),
        "sat_fat_100g": ("real", MACRO_100G_LIMITS, True),
        "sugar_100g": ("real", MACRO_100G_LIMITS, True),
        "salt_100g": ("real", MACRO_100G_LIMITS, True),
        "default_portion_g": ("real", GRAMS_LIMITS, True),
        "package_price": ("real", PACKAGE_PRICE_LIMITS, True),
        "package_weight_g": ("real", PACKAGE_WEIGHT_G_LIMITS, True),
    },
    "meals": {"athlete_id": ("int", _SQLITE_INT, False)},
    "meal_items": {
        "position": ("int", _SQLITE_INT, False),
        "grams": ("real", _AT_LEAST_ZERO, False),
    },
    # protein_g / fiber_g are nullable here (migration 5) and NOT NULL in
    # daily_targets: an unstated figure on a free-form estimate is not a zero.
    "food_log": {
        "kcal": ("real", _AT_LEAST_ZERO, False),
        "protein_g": ("real", _AT_LEAST_ZERO, True),
        "fiber_g": ("real", _AT_LEAST_ZERO, True),
        "grams": ("real", _AT_LEAST_ZERO, True),
        "carbs_g": ("real", _AT_LEAST_ZERO, True),
        "fat_g": ("real", _AT_LEAST_ZERO, True),
        "cost": ("real", _AT_LEAST_ZERO, True),
    },
    "daily_targets": {
        "athlete_id": ("int", _SQLITE_INT, False),
        "kcal": ("real", TARGET_KCAL_LIMITS, False),
        "protein_g": ("real", TARGET_PROTEIN_G_LIMITS, False),
        "fiber_g": ("real", TARGET_FIBER_G_LIMITS, False),
    },
}

#: The one text form a numeric restore cell may take: a duration, which the read
#: side already renders (`_event_out`) and `record_race_result` accepts. Every
#: other text in a numeric cell is corruption and stays refused.
_RESTORE_DURATION_COLUMNS = {("events", "finish_time_s")}

#: Every NOT NULL column that is not the primary key, per table, mapped to
#: whether the schema gives it a DEFAULT (an export that predates a defaulted
#: column may omit it; one that omits any other cannot be inserted). Written by
#: hand from the migrations, and pinned against them by
#: `test_restore_required_columns_match_the_schema`, so a migration that adds a
#: NOT NULL column cannot leave this list silently short.
_RESTORE_REQUIRED_COLUMNS: dict[str, dict[str, bool]] = {
    "athlete": {"created_at": False, "updated_at": False},
    "ftp_history": {
        "athlete_id": True,
        "value_watts": False,
        "effective_date": False,
        "recorded_at": False,
    },
    "weight_history": {
        "athlete_id": True,
        "value_kg": False,
        "effective_date": False,
        "recorded_at": False,
    },
    "hr_history": {"athlete_id": True, "effective_date": False, "recorded_at": False},
    "activities": {
        "athlete_id": True,
        "local_date": False,
        "source": True,
        "imported_at": False,
    },
    "activity_laps": {"activity_id": False, "lap_index": False},
    "events": {
        "athlete_id": True,
        "name": False,
        "event_date": False,
        "status": True,
        "created_at": False,
        "updated_at": False,
    },
    "planned_workouts": {
        "athlete_id": True,
        "spec_json": False,
        "scheduled_date": False,
        "status": True,
        "created_at": False,
        "updated_at": False,
    },
    "nutrition_goals": {
        "athlete_id": True,
        "goal_type": False,
        "status": True,
        "effective_date": False,
        "created_at": False,
        "updated_at": False,
    },
    "ingredients": {
        "athlete_id": True,
        "name": False,
        "name_key": False,
        "kcal_100g": False,
        "protein_100g": False,
        "fiber_100g": False,
        "state": True,
        "counts_toward_protein": True,
        "created_at": False,
        "updated_at": False,
    },
    "meals": {
        "athlete_id": True,
        "name": False,
        "name_key": False,
        "created_at": False,
        "updated_at": False,
    },
    "meal_items": {
        "meal_id": False,
        "position": False,
        "ingredient_id": False,
        "grams": False,
    },
    "food_log": {
        "athlete_id": True,
        "log_date": False,
        "slot": False,
        "label": False,
        "kcal": False,
        "counts_toward_protein": True,
        "is_estimate": True,
        "logged_at": False,
        "updated_at": False,
    },
    "daily_targets": {
        "athlete_id": True,
        "target_date": False,
        "kcal": False,
        "protein_g": False,
        "fiber_g": False,
        "day_type": False,
        "source": False,
        "created_at": False,
        "updated_at": False,
    },
}

#: table -> {column: (parent table, nullable)}. Resolved against the payload, not
#: the database, because the delete sweep would empty the parents first.
_RESTORE_FOREIGN_KEYS: dict[str, dict[str, tuple[str, bool]]] = {
    "activity_laps": {"activity_id": ("activities", False)},
    "events": {"linked_activity_id": ("activities", True)},
    "planned_workouts": {"linked_activity_id": ("activities", True)},
    "meal_items": {"meal_id": ("meals", False), "ingredient_id": ("ingredients", False)},
    "food_log": {"ingredient_id": ("ingredients", True), "meal_id": ("meals", True)},
}

#: Unique indexes besides the primary key. A NULL part never collides (SQLite
#: treats NULLs as distinct, and `ux_activities_garmin` is partial on that).
_RESTORE_UNIQUE_KEYS: dict[str, tuple[tuple[str, ...], ...]] = {
    "activities": (("athlete_id", "garmin_activity_id"),),
    "activity_laps": (("activity_id", "lap_index"),),
    "ingredients": (("athlete_id", "name_key"),),
    "meals": (("athlete_id", "name_key"),),
    "meal_items": (("meal_id", "position"),),
    "daily_targets": (("athlete_id", "target_date"),),
}

_RESTORE_PARENT_NOUN = {"activities": "activity", "meals": "meal", "ingredients": "ingredient"}

#: What every restore refusal ends with. An edit to an export changes its digest,
#: so pointing at `expected_digest` without saying it has to go would send the
#: reader into a second refusal.
_RESTORE_REMEDY = (
    "Fix the cell at the source and re-export, or edit the cell in the export and "
    "omit expected_digest (an edit changes the digest)."
)


def _restore_refusal(problem: str) -> CoachError:
    return CoachError(f"{problem} — nothing was restored. {_RESTORE_REMEDY}")


def _restore_primary_key(table: str) -> str:
    return "athlete_id" if table == "athlete" else "id"


def _restore_bound(bound: float) -> str:
    return str(bound) if isinstance(bound, int) else f"{bound:g}"


def _restore_real(value: Any, what: str) -> float:
    try:
        return _training_real_number(value, what)
    except ValueError as exc:
        raise _restore_refusal(str(exc)) from None


def _restore_int(value: Any, what: str) -> int:
    """A whole number inside SQLite's INTEGER, refused by cell. The first call is
    what produces the pinned "must be a number, got 'n/a'" for text in an int
    column; the second, "must be a whole number, got 266.5"."""
    _restore_real(value, what)
    try:
        number = _training_whole_number(value, what)
    except ValueError as exc:
        raise _restore_refusal(str(exc)) from None
    if not _SQLITE_INT[0] <= number <= _SQLITE_INT[1]:
        raise _restore_refusal(f"{what} of {value!r} is outside SQLite's integer range")
    return number


def _restore_duration(value: str, what: str) -> int:
    try:
        return parse_duration(value)
    except (ValueError, OverflowError):
        raise _restore_refusal(
            f"{what} of {value!r} is not a duration (seconds or H:MM:SS)"
        ) from None


def _restore_row(table: str, index: int, source: dict) -> dict:
    """One row's NOT NULL cells, then its numeric cells, refused by name. Returns
    the row with the coerced numbers in it — the source row itself when nothing
    had to be rewritten, so a table with no checked column is not copied."""
    row = source
    primary = _restore_primary_key(table)

    def rewrite(column: str, value: Any) -> None:
        nonlocal row
        if row is source:
            row = dict(source)
        row[column] = value

    # NOT NULL first, per row, so the numeric pass below never has to guess
    # whether an absent cell has a default. The primary key is required
    # everywhere: foreign-key and unique-key resolution key on it.
    for column, has_default in {primary: False, **_RESTORE_REQUIRED_COLUMNS[table]}.items():
        what = f"tables.{table}[{index}].{column}"
        if column not in source:
            if not has_default:
                raise _restore_refusal(f"{what} must not be null or absent")
        elif source[column] is None:
            # An explicit NULL is not the default, even where the column has one.
            raise _restore_refusal(f"{what} must not be null")

    # Keys are rewritten only when they were not already ints ("5", 5.0), so a row
    # whose numeric cells are all absent or already numbers is not copied for them.
    if primary in source:
        key = _restore_int(source[primary], f"tables.{table}[{index}].{primary}")
        if type(source[primary]) is not int:
            rewrite(primary, key)

    for column, (kind, limits, nullable) in _RESTORE_NUMERIC_COLUMNS.get(table, {}).items():
        if column not in source:
            continue  # absent means defaulted: the required pass refused every other case
        what = f"tables.{table}[{index}].{column}"
        value = source[column]
        if value is None:
            if not nullable:
                raise _restore_refusal(f"{what} must not be null")
            continue
        if isinstance(value, str) and (table, column) in _RESTORE_DURATION_COLUMNS:
            # Plain digits first: `int()` is exact, while `parse_duration` goes
            # through `float()` and would round a digit string above 2**53 — and
            # a refusal would then name a number the cell never held. A digit
            # cell is range-checked as given; an H:MM:SS one as its seconds.
            try:
                _training_whole_number(value, what)
            except ValueError:
                value = _restore_duration(value, what)
        number = _restore_int(value, what) if kind == "int" else _restore_real(value, what)
        if callable(limits):
            limits = limits()
        if limits is not None:  # `activities` and `activity_laps` pass None: finiteness only
            low, high = limits
            if high == math.inf:
                if number < low:
                    raise _restore_refusal(
                        f"{what} must be at least {_restore_bound(low)}, got {value!r}"
                    )
            elif not (low <= number <= high):
                raise _restore_refusal(
                    f"{what} of {value!r} is outside {_restore_bound(low)}-{_restore_bound(high)}"
                )
        rewrite(column, number)

    for column in _RESTORE_FOREIGN_KEYS.get(table, {}):
        if row.get(column) is not None:
            reference = _restore_int(row[column], f"tables.{table}[{index}].{column}")
            if type(row[column]) is not int:
                rewrite(column, reference)

    # After the numeric pass, so a list in a numeric column keeps its own "must be a
    # number" message. What is left is text columns: SQLite cannot bind a list or an
    # object, and would say so as "the database could not be used", naming no cell.
    # Every key is checked, unknown ones too: JSON yields no other unbindable type, and
    # a scalar of any kind (a number in a TEXT column, "") is stored as-is by SQLite.
    for column, value in row.items():
        if isinstance(value, (list, dict)):
            raise _restore_refusal(
                f"tables.{table}[{index}].{column} is a {type(value).__name__}, "
                "not text, a number or null (this is not export_data output)"
            )
    return row


def _restore_relations(checked: dict[str, list[dict]]) -> None:
    """Foreign and unique keys, resolved against the payload. Each would
    otherwise fire as an `IntegrityError` inside the transaction and come back as
    "the coaching database could not be used", naming no cell."""
    ids = {
        table: {row[_restore_primary_key(table)] for row in rows} for table, rows in checked.items()
    }
    for table, rows in checked.items():
        for column, (parent, _nullable) in _RESTORE_FOREIGN_KEYS.get(table, {}).items():
            noun = _RESTORE_PARENT_NOUN[parent]
            for index, row in enumerate(rows):
                value = row.get(column)
                if value is not None and value not in ids[parent]:
                    raise _restore_refusal(
                        f"tables.{table}[{index}].{column} points at {noun} id {value}, "
                        f"which is not in tables.{parent}"
                    )
        keys = [(_restore_primary_key(table),), *_RESTORE_UNIQUE_KEYS.get(table, ())]
        for key in keys:
            first_seen: dict[tuple, int] = {}
            for index, row in enumerate(rows):
                # A column absent from a row is its default, which is 1 for the athlete.
                parts = tuple(
                    row.get(column, DEFAULT_ATHLETE_ID if column == "athlete_id" else None)
                    for column in key
                )
                if any(part is None for part in parts):
                    continue
                # Text so that 5001 and "5001" — one value once SQLite's affinity has
                # seen them — are one key here too.
                identity = tuple(str(part) for part in parts)
                if identity in first_seen:
                    raise _restore_refusal(
                        f"tables.{table}[{index}].{key[-1]} duplicates "
                        f"tables.{table}[{first_seen[identity]}] "
                        f"({', '.join(key)} must be unique)"
                    )
                first_seen[identity] = index


def _validate_restore(tables: dict) -> dict[str, list[dict]]:
    """Refuse a payload that could not have come from `export_data` plus the
    write tools, and return the rows to insert. Runs on the payload alone,
    before the database is opened, so a refusal has deleted nothing by
    construction.

    Checked, every one by table, row and column: that each table is a list of
    row objects (an absent key is an older export that predates the table; a
    present one that is not a list is refused, not read as empty); every NOT NULL
    cell, null or absent, except where the schema supplies a default; every
    numeric cell for type, finiteness and, where the write tool has one, its
    range; every foreign key against the ids in the payload; every unique key.
    `_restore_relations` and `_restore_row` hold the detail.

    The measured columns carry no CHECK constraint, so anything a hand edit put
    there would otherwise restore cleanly and fail later, far from the cause: a
    bare `TypeError` out of `macros_for` past `_coach`'s catch, a negative
    calorie count frozen into the food log, a text FTP that takes down every
    zone read, an infinite duration that took every range holding the ride down.

    The returned rows carry the coerced numbers, not the cells they were read
    from: `float()` and `int()` accept full-width digits and underscores that
    SQLite's column affinity leaves as TEXT, so inserting the checked cell
    would store exactly the text this function exists to keep out.
    """
    for table in _EXPORT_TABLES:
        if table in tables and not isinstance(tables[table], list):
            raise _restore_refusal(f"tables.{table} must be a list of rows")
        for index, row in enumerate(tables.get(table, [])):
            if not isinstance(row, dict):
                raise _restore_refusal(
                    f"tables.{table}[{index}] is a {type(row).__name__}, not a row object "
                    "(this is not export_data output)"
                )
    checked = {
        table: [_restore_row(table, index, row) for index, row in enumerate(tables.get(table, []))]
        for table in _EXPORT_TABLES
    }
    _restore_relations(checked)
    return checked


def import_data(data: dict, force: bool = False, expected_digest: str | None = None) -> dict:
    """Restore a database from `export_data` output. Refuses to overwrite by default.

    A non-empty database is left untouched unless `force` is set, and `force`
    **deletes every existing row** before inserting — this is a restore, not a
    merge. Merging two training logs is not something to do implicitly: the
    same ride imported under two Garmin ids, or two conflicting FTP entries for
    one date, would silently change every number computed afterwards.

    Pass `expected_digest` from the export. A mismatch refuses the restore
    rather than applying a payload that was truncated or edited in transit.

    An export from a newer schema than this build understands is refused
    outright — the missing columns would be dropped silently on insert.

    An export from before schema v9 (or with no `schema_version`) gets migration
    9's `pre_result_status` backfill applied after the insert, as an in-place
    upgrade would have; a v9 export's NULLs are left exactly as exported.

    The payload is checked before anything is deleted, and a bad cell is
    refused by table, row and column (`tables.events[0].distance_km`). Checked:
    that every table is a list of row objects (an absent key is an older export
    that predates the table; a present non-list is refused, never read as empty);
    every NOT NULL cell, null or absent, except where the schema supplies a
    default; a list or an object in any cell (SQLite cannot bind one; JSON
    yields no other unbindable type); every numeric cell for type and finiteness — `athlete`,
    `ftp_history`, `weight_history`, `hr_history`, `activities`, `activity_laps`,
    `events`, `nutrition_goals`, `ingredients`, `meal_items`, `food_log` and
    `daily_targets`; every foreign key against the ids in the payload; and every
    unique key. Beyond type and finiteness, the range the write tool enforces
    applies where there is one (FTP, weight, HR, height, birth year, an event's
    distance and elevation, the ingredient figures, a goal's weights and rate, a
    daily target's kcal, protein and fibre); the food log and a meal's grams take
    a floor of 0; activities and laps take no range, so a legacy zero or negative
    restores and reads as absent. The number that was checked is what gets
    inserted, so text SQLite's affinity would leave as TEXT never reaches a table.
    `events.finish_time_s` is the exception: a legacy 0 or negative placeholder
    restores as it always did and reads as absent, only SQLite's own 64-bit range
    bounds it, and a text duration ("1:02:03") is normalised to seconds.

    Every refusal is raised as a `CoachError` and ends by naming both remedies:
    fix the cell at the source and re-export, or edit it and omit
    `expected_digest`, since an edit changes the digest. The database is left as
    it was. The `sqlite3.IntegrityError` handler in the tool layer is a backstop
    for a constraint this validation does not know about.
    """
    if not isinstance(data, dict) or not isinstance(data.get("tables"), dict):
        raise CoachError("data must be the object returned by export_data (with a 'tables' key)")

    if expected_digest is not None:
        actual = payload_digest(data)
        if actual != expected_digest.strip():
            raise CoachError(
                f"this payload digests to {actual} but {expected_digest.strip()} was "
                "expected — it is not the export it claims to be. Nothing was changed."
            )

    raw_version = data.get("schema_version")
    exported_version = 0 if raw_version is None else _whole_number(raw_version, "schema_version")
    if exported_version > CURRENT_SCHEMA_VERSION:
        raise CoachError(
            f"the export is from schema v{exported_version} and this build understands "
            f"v{CURRENT_SCHEMA_VERSION}. Restoring it would drop the columns this build "
            "does not know about. Upgrade first."
        )

    tables = _validate_restore(data["tables"])
    with open_db() as conn:
        existing = {
            table: conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
            for table in _EXPORT_TABLES
        }
        occupied = {table: count for table, count in existing.items() if count}
        if occupied and not force:
            raise CoachError(
                "the database already holds data "
                f"({', '.join(f'{table}: {count}' for table, count in occupied.items())}). "
                "Restoring replaces all of it. Pass force=true if that is the intent — "
                "and export the current contents first."
            )

        # Children before parents, so foreign keys hold at every step.
        for table in reversed(_EXPORT_TABLES):
            conn.execute(f"DELETE FROM {table}")

        counts: dict[str, int] = {}
        for table in _EXPORT_TABLES:
            rows = tables[table]
            columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            for row in rows:
                # Never empty: the primary key is required of every row.
                usable = {key: value for key, value in row.items() if key in columns}
                names = ", ".join(usable)
                placeholders = ", ".join("?" for _ in usable)
                conn.execute(
                    f"INSERT INTO {table} ({names}) VALUES ({placeholders})",
                    list(usable.values()),
                )
            counts[table] = len(rows)

        # A pre-v9 export's NULL `pre_result_status` predates migration 9's backfill, and the
        # rows above bypass the migration (open_db() already ran it), so apply it here or a
        # restore disagrees with an in-place upgrade. A v9 export's NULLs are already
        # meaningful (completed by hand or by the past-date default) and must not be
        # re-attributed. Version 0 is an export with no schema_version: as old as it gets.
        if exported_version < 9:
            conn.execute(PRE_RESULT_BACKFILL_SQL)

    return {
        "restored": True,
        "forced": bool(occupied) if force else False,
        "counts": counts,
        "schema_version": exported_version,
    }
