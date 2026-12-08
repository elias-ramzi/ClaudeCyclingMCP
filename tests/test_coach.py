"""The coach layer end to end: store, resolve, compare, refuse.

Each test drives the same functions the tools wrap, against a database in a
temporary directory. The cases are the ones that would be wrong in a way nobody
would notice — a ride scored against the wrong FTP, a re-import that duplicates
a week, a plan stored that cannot be rendered on the morning it is due.
"""

from __future__ import annotations

import inspect
import json
import math
from datetime import date, timedelta

import pytest

from cycling_mcp import coach, nutrition, store, training
from cycling_mcp.garmin_import import GarminPayloadError

#: A date that stays in the future no matter when the suite runs, for tests
#: whose subject is the auto-complete/refusal behavior of an `upcoming` event
#: rather than `add_event`'s own today-relative default. A hardcoded date
#: (e.g. "2026-09-04") rots the moment wall-clock "today" passes it — the
#: event is then born `completed` and every assertion of "upcoming" fails for
#: a reason that has nothing to do with the code under test.
FUTURE_EVENT_DATE = (date.today() + timedelta(days=30)).isoformat()

RIDE = {
    "activityId": 5001,
    "activityName": "Sweet spot 3x10",
    "activityType": {"typeKey": "virtual_ride"},
    "startTimeLocal": "2026-07-05 07:00:00",
    "startTimeGMT": "2026-07-05 05:00:00",
    "duration": 4200.0,
    "movingDuration": 4180.0,
    "distance": 42000.0,
    "elevationGain": 120.0,
    "averageHR": 150,
    "maxHR": 172,
    "avgPower": 190.0,
    "normPower": 198.0,
}

SPEC = {
    "name": "Sweet Spot 3x10",
    "ftp": 266,
    "blocks": [
        {"type": "steady", "duration": 600, "power_pct": 55, "role": "warmup"},
        {
            "type": "repeat",
            "count": 3,
            "blocks": [
                {"type": "steady", "duration": 600, "power_pct": 90, "role": "interval"},
                {"type": "steady", "duration": 300, "power_pct": 50, "role": "recovery"},
            ],
        },
        {"type": "steady", "duration": 300, "power_pct": 50, "role": "cooldown"},
    ],
}


@pytest.fixture(autouse=True)
def database(tmp_path, monkeypatch):
    monkeypatch.setenv(store.ENV_DB_PATH, str(tmp_path / "coach.db"))
    return tmp_path / "coach.db"


# --------------------------------------------------------------------------
# profile and dated history
# --------------------------------------------------------------------------


def test_an_empty_profile_is_an_interview_not_an_error():
    profile = coach.get_profile()
    fields = {gap["field"] for gap in profile["gaps"]}
    assert {"ftp", "availability", "equipment", "objective"} <= fields
    assert all(gap["matters_for"] for gap in profile["gaps"])


def test_a_gap_closes_when_the_answer_is_stored():
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    fields = {gap["field"] for gap in coach.get_profile()["gaps"]}
    assert "ftp" not in fields


def test_a_twenty_minute_test_records_the_convention_and_the_arithmetic():
    result = coach.log_ftp(twenty_min_watts=280, effective_date="2026-06-01")
    assert result["stored"]["value_watts"] == 266
    assert result["stored"]["method"] == "20min_test"
    assert "280 W for 20 min x 0.95 = 266 W" in result["stored"]["note"]


def test_giving_both_ftp_forms_is_refused():
    with pytest.raises(coach.CoachError, match="exactly one"):
        coach.log_ftp(value_watts=266, twenty_min_watts=280)


def test_an_ftp_in_the_wrong_units_is_refused_rather_than_stored():
    with pytest.raises(coach.CoachError, match="Check the units"):
        coach.log_ftp(value_watts=3.9)


def test_an_impossible_weight_is_refused():
    with pytest.raises(coach.CoachError, match="Check the units"):
        coach.log_weight(725.0)


def test_a_heavy_weight_is_stored_but_queried_as_possibly_pounds():
    """The range cannot catch this: 160 lb is a plausible weight in kg.

    So the check is a question, not a refusal — 160 kg is real for some people
    and every W/kg from a pounds figure would be wrong by 2.2.
    """
    result = coach.log_weight(160.0)
    assert result["stored"]["value_kg"] == 160.0
    assert "pounds" in result["warning"]


def test_a_threshold_above_max_hr_is_refused():
    with pytest.raises(coach.CoachError, match="one of the two is wrong"):
        coach.log_hr(threshold_hr=195, max_hr=190)


def test_changing_the_ftp_warns_that_stored_targets_moved():
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    result = coach.log_ftp(value_watts=290, effective_date="2026-08-01")
    assert result["change"] == "266 W (2026-06-01) -> 290 W (2026-08-01), +24 W"
    assert "re-render" in result["note"]


# --------------------------------------------------------------------------
# the reason FTP is dated
# --------------------------------------------------------------------------


def test_a_ride_is_scored_against_the_ftp_in_effect_on_its_own_date():
    """The single most consequential rule in this layer.

    Scoring a June ride against an August FTP shrinks it: the same watts over a
    bigger number is a smaller IF, so a block of training silently disappears
    the moment the athlete tests better.
    """
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.log_ftp(value_watts=290, effective_date="2026-08-01")
    coach.import_activities([RIDE])  # 2026-07-05, NP 198

    entry = coach.compute_load(start="2026-01-01")["activities"][0]
    assert entry["ftp_used_w"] == 266, "the August FTP did not exist on 5 July"
    assert entry["tss"] == pytest.approx(64.6, abs=0.05)


def test_a_ride_after_the_change_uses_the_new_ftp():
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.log_ftp(value_watts=290, effective_date="2026-08-01")
    coach.import_activities([{**RIDE, "startTimeLocal": "2026-08-05 07:00:00"}])
    assert coach.compute_load(start="2026-01-01")["activities"][0]["ftp_used_w"] == 290


def test_a_ride_on_the_day_of_a_change_uses_the_new_ftp():
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.log_ftp(value_watts=290, effective_date="2026-08-01")
    coach.import_activities([{**RIDE, "startTimeLocal": "2026-08-01 07:00:00"}])
    assert coach.compute_load(start="2026-01-01")["activities"][0]["ftp_used_w"] == 290


def test_a_ride_before_any_recorded_ftp_is_scored_and_flagged():
    """Refusing would make it vanish from CTL, which reads as a rest week."""
    coach.log_ftp(value_watts=266, effective_date="2026-08-01")
    coach.import_activities([RIDE])  # July, before the only entry
    entry = coach.compute_load(start="2026-01-01")["activities"][0]
    assert entry["ftp_used_w"] == 266
    assert "ftp_extrapolated_backwards" in entry["flags"]


def test_zones_can_be_asked_for_as_of_a_past_date():
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.log_ftp(value_watts=290, effective_date="2026-08-01")
    assert coach.get_zones("2026-07-01")["ftp"]["value_watts"] == 266
    assert coach.get_zones("2026-08-15")["ftp"]["value_watts"] == 290


def test_zones_without_an_ftp_say_what_is_missing():
    result = coach.get_zones()
    assert result["power_zones"] == []
    assert "no FTP on file" in result["problem"]


# --------------------------------------------------------------------------
# import idempotence
# --------------------------------------------------------------------------


def test_importing_the_same_payload_twice_reports_unchanged():
    first = coach.import_activities([RIDE])
    second = coach.import_activities([RIDE])
    assert (first["inserted"], first["updated"], first["unchanged"]) == (1, 0, 0)
    assert (second["inserted"], second["updated"], second["unchanged"]) == (0, 0, 1)
    assert coach.list_activities()["count"] == 1


def test_a_changed_field_is_an_update_and_names_what_moved():
    coach.import_activities([RIDE])
    result = coach.import_activities([{**RIDE, "activityName": "Renamed on Garmin"}])
    assert result["updated"] == 1
    assert result["activities"]["updated"][0]["changed_fields"] == ["name"]


def test_a_thinner_re_import_never_blanks_a_stored_value():
    """`get_activities` returns less than `get_activity`.

    Without this rule, re-syncing the weekly list after fetching one ride in
    detail would erase its normalised power while leaving the training load
    that was computed from it.
    """
    coach.import_activities([RIDE])
    summary = {k: v for k, v in RIDE.items() if k not in ("normPower", "averageHR")}
    result = coach.import_activities([summary])
    assert result["unchanged"] == 1
    stored = coach.list_activities()["activities"][0]
    assert stored["normalized_power"] == 198.0
    assert stored["avg_hr"] == 150


def test_a_rejected_item_says_why_and_does_not_stop_the_others():
    result = coach.import_activities([RIDE, {"activityName": "no id here"}])
    assert result["inserted"] == 1 and result["rejected"] == 1
    assert "no activityId" in result["rejections"][0]["reason"]


def test_an_unreadable_payload_is_refused_by_raising():
    """The tool layer renders every refusal in one place.

    Returning {"ok": False} from here worked only because `_coach` spread the
    result after its own "ok" — reorder that one line and a failure is reported
    as a success. The tool-level behaviour is pinned over stdio instead.
    """
    with pytest.raises(GarminPayloadError, match="not JSON"):
        coach.import_activities("last Tuesday's ride")


def test_an_indoor_ride_is_filterable_as_cycling():
    coach.import_activities([RIDE])  # virtual_ride
    assert coach.list_activities(sport="cycling")["count"] == 1
    assert coach.list_activities()["activities"][0]["sub_sport"] == "virtual_ride"


def test_annotations_survive_a_re_import():
    """The subjective layer belongs to this server, not to Garmin."""
    coach.import_activities([RIDE])
    coach.annotate_activity(garmin_activity_id="5001", rpe=8, feel="cooked by the third")
    coach.import_activities([RIDE])
    stored = coach.list_activities()["activities"][0]
    assert stored["rpe"] == 8 and stored["feel"] == "cooked by the third"


def test_an_rpe_outside_the_scale_is_refused():
    coach.import_activities([RIDE])
    with pytest.raises(coach.CoachError, match="1-10"):
        coach.annotate_activity(garmin_activity_id="5001", rpe=12)


# --- round-9 rework: annotate_activity's rpe had the unfixed triplet of
# list_activities' limit defect, one function over in the same file ---


def test_annotate_activity_rpe_of_true_is_refused_not_silently_stored_as_one():
    coach.import_activities([RIDE])
    with pytest.raises(coach.CoachError, match="rpe"):
        coach.annotate_activity(garmin_activity_id="5001", rpe=True)


def test_annotate_activity_rpe_of_a_non_integral_float_is_refused_with_its_own_value():
    coach.import_activities([RIDE])
    with pytest.raises(coach.CoachError) as exc:
        coach.annotate_activity(garmin_activity_id="5001", rpe=9.7)
    assert "got 9.7" in str(exc.value)


def test_annotate_activity_rpe_of_a_list_is_a_coach_error_not_a_bare_type_error():
    coach.import_activities([RIDE])
    with pytest.raises(coach.CoachError, match="rpe"):
        coach.annotate_activity(garmin_activity_id="5001", rpe=[1])


def test_annotate_activity_rpe_of_infinity_is_a_coach_error_not_a_bare_overflow_error():
    coach.import_activities([RIDE])
    with pytest.raises(coach.CoachError, match="rpe"):
        coach.annotate_activity(garmin_activity_id="5001", rpe=float("inf"))


def test_annotate_activity_rpe_boundaries_one_and_ten_are_still_accepted():
    """Just outside the new whole-number guard: the ends of the 1-10 scale,
    still accepted after routing rpe through the shared coercer."""
    coach.import_activities([RIDE])
    result = coach.annotate_activity(garmin_activity_id="5001", rpe=1)
    assert result["stored"]["rpe"] == 1
    result = coach.annotate_activity(garmin_activity_id="5001", rpe=10)
    assert result["stored"]["rpe"] == 10


# --- round-9 rework: the same bare-coercion class in float() form. TypeError
# is not in _coach's catch tuple, so every tool that called float() on its own
# argument crashed across the MCP boundary on a list instead of refusing ---


@pytest.mark.parametrize(
    ("call", "field"),
    [
        (lambda: coach.update_profile(height_cm=[1]), "height_cm"),
        (lambda: coach.log_ftp(twenty_min_watts=[1]), "twenty_min_watts"),
        (lambda: coach.log_ftp(value_watts=[1]), "value_watts"),
        (lambda: coach.log_hr(threshold_hr=[1]), "threshold_hr"),
        (lambda: coach.log_weight([1]), "value_kg"),
        (lambda: coach.add_event("Race", FUTURE_EVENT_DATE, distance_km=[1]), "distance_km"),
        (lambda: coach.add_event("Race", FUTURE_EVENT_DATE, elevation_m=[1]), "elevation_m"),
    ],
)
def test_a_list_in_a_float_field_is_a_coach_error_naming_the_field(call, field):
    with pytest.raises(coach.CoachError, match=field):
        call()


def test_update_event_float_fields_refuse_a_list_the_same_way():
    event = coach.add_event("Race", FUTURE_EVENT_DATE)["stored"]
    with pytest.raises(coach.CoachError, match="distance_km"):
        coach.update_event(event["id"], distance_km=[1])
    with pytest.raises(coach.CoachError, match="elevation_m"):
        coach.update_event(event["id"], elevation_m=[1])


def test_a_bool_distance_is_refused_not_stored_as_one_kilometre():
    """`float(True)` is 1.0, and distance has no range check to catch it — a
    bool used to become a silent 1 km ride profile."""
    with pytest.raises(coach.CoachError, match="distance_km"):
        coach.add_event("Race", FUTURE_EVENT_DATE, distance_km=True)


def test_a_negative_event_distance_or_elevation_is_refused():
    """Distance and elevation have no range check at all otherwise — a typo'd
    minus sign used to store a negative course profile without comment."""
    with pytest.raises(coach.CoachError, match="distance_km"):
        coach.add_event("Race", FUTURE_EVENT_DATE, distance_km=-1)
    event = coach.add_event("Race", FUTURE_EVENT_DATE)["stored"]
    with pytest.raises(coach.CoachError, match="elevation_m"):
        coach.update_event(event["id"], elevation_m=-1)


def test_a_negative_distance_refusal_names_the_value_as_given():
    """The refusal quotes what the caller sent, not the float it coerced to —
    `'-1'` rather than `-1.0`, so the caller can find it in their own call."""
    with pytest.raises(coach.CoachError, match=r"got '-1'"):
        coach.add_event("Race", FUTURE_EVENT_DATE, distance_km="-1")


def test_compute_load_refuses_a_malformed_activity_id():
    """A list inside `activity_ids` used to raise a bare `TypeError` out of
    `int()` — outside `_coach`'s catch tuple — and `7.9` silently selected
    activity 7."""
    with pytest.raises(coach.CoachError, match="activity_ids"):
        coach.compute_load(activity_ids=[[7]])
    with pytest.raises(coach.CoachError, match="activity_ids"):
        coach.compute_load(activity_ids=[7.9])


_ROW_ID_CALLS = [
    ("activity_ids", lambda value, planned: coach.compute_load(activity_ids=[value])),
    (
        "linked_activity_id",
        lambda value, planned: coach.update_planned_workout(planned, linked_activity_id=value),
    ),
    ("activity_id", lambda value, planned: coach.link_activity(planned, activity_id=value)),
    ("event_id", lambda value, planned: coach.update_event(value, note="x")),
    ("event_id", lambda value, planned: coach.record_race_result(value, activity_id=1)),
    ("planned_workout_id", lambda value, planned: coach.link_activity(value, activity_id=1)),
    ("planned_workout_id", lambda value, planned: coach.update_planned_workout(value, note="x")),
    ("planned_workout_id", lambda value, planned: coach.compliance_report(value)),
]


def _a_planned_workout_id() -> int:
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    return saved["planned_workouts"][0]["id"]


@pytest.mark.parametrize(("name", "call"), _ROW_ID_CALLS)
def test_a_row_id_past_sqlites_range_is_refused_naming_the_field(name, call):
    """SQLite's INTEGER is signed 64-bit; past it the driver raised its own
    OverflowError, which names no field."""
    with pytest.raises(coach.CoachError, match=name) as raised:
        call(2**63, _a_planned_workout_id())
    assert str(2**63) in str(raised.value)


@pytest.mark.parametrize(("name", "call"), _ROW_ID_CALLS)
@pytest.mark.parametrize("value", [0, -1])
def test_a_non_positive_row_id_is_refused_naming_the_field(name, call, value):
    with pytest.raises(coach.CoachError, match=name):
        call(value, _a_planned_workout_id())


def test_the_largest_row_id_reaches_the_query():
    """Just outside the guard: 2**63 - 1 is storable, so it gets the ordinary
    "no stored activity" refusal rather than a range one."""
    planned = _a_planned_workout_id()
    with pytest.raises(coach.CoachError, match=f"no stored activity with id {2**63 - 1}"):
        coach.link_activity(planned, activity_id=2**63 - 1)
    with pytest.raises(coach.CoachError, match=f"no stored activity with id {2**63 - 1}"):
        coach.update_planned_workout(planned, linked_activity_id=2**63 - 1)
    assert coach.compute_load(activity_ids=[2**63 - 1])["activities"] == []


def test_the_largest_row_id_reaches_the_lookup_of_every_id_parameter():
    """Just outside the guard for the ids that name a row of their own."""
    big = 2**63 - 1
    with pytest.raises(coach.CoachError, match=f"no event with id {big}"):
        coach.update_event(big, note="x")
    with pytest.raises(coach.CoachError, match=f"no event with id {big}"):
        coach.record_race_result(big, activity_id=1)
    with pytest.raises(coach.CoachError, match=f"no planned workout with id {big}"):
        coach.link_activity(big, activity_id=1)
    with pytest.raises(coach.CoachError, match=f"no planned workout with id {big}"):
        coach.update_planned_workout(big, note="x")
    with pytest.raises(coach.CoachError, match=f"no planned workout with id {big}"):
        coach.compliance_report(big)


@pytest.mark.parametrize("value", [[1], "abc", None, True])
def test_a_non_numeric_event_id_is_a_refusal_naming_the_field_not_a_database_error(value):
    """A list bound into SQL raised the driver's own binding error, which the
    tool layer reported as the database being unusable."""
    with pytest.raises(coach.CoachError, match="event_id"):
        coach.update_event(value, note="x")
    with pytest.raises(coach.CoachError, match="event_id"):
        coach.record_race_result(value, debrief="x")
    with pytest.raises(coach.CoachError, match="planned_workout_id"):
        coach.update_planned_workout(value, note="x")
    with pytest.raises(coach.CoachError, match="planned_workout_id"):
        coach.compliance_report(value)


def test_compute_load_accepts_a_whole_float_activity_id():
    """Just outside the guard: `7.0` is the id 7, not a refusal."""
    assert coach.compute_load(activity_ids=[7.0])["activities"] == []


def test_zero_event_distance_or_elevation_still_stores():
    """Just outside the non-negativity guard: 0 is a genuine (if odd) value,
    not a refusal."""
    event = coach.add_event("Race", FUTURE_EVENT_DATE, distance_km=0, elevation_m=0)["stored"]
    assert event["distance_km"] == 0.0
    assert event["elevation_m"] == 0.0


def test_a_nan_event_distance_is_refused_not_stored_as_a_null():
    """SQLite binds a NaN as NULL — distance_km is not in
    CLEARABLE_EVENT_FIELDS, so update_event must never turn a stored 148.0
    into a silent null through this field."""
    event = coach.add_event("La Bisou", FUTURE_EVENT_DATE, distance_km=148.0)["stored"]
    with pytest.raises(coach.CoachError, match="distance_km"):
        coach.update_event(event["id"], distance_km=float("nan"))
    stored = coach.list_events(when="all")["events"]
    assert next(e for e in stored if e["id"] == event["id"])["distance_km"] == 148.0


def test_a_nan_ftp_is_refused_naming_value_watts_not_a_round_crash():
    """log_ftp used to crash inside round() with 'cannot convert float NaN to
    integer', reaching _coach's ValueError backstop with no field named."""
    with pytest.raises(coach.CoachError, match="value_watts"):
        coach.log_ftp(value_watts=float("nan"))


def test_ordinary_floats_still_store_through_the_shared_coercer():
    """Just outside the guard: real numbers in every routed field still land."""
    assert coach.update_profile(height_cm=178.5)["athlete"]["height_cm"] == 178.5
    assert coach.log_ftp(twenty_min_watts=280.0)["stored"]["value_watts"] == 266
    assert coach.log_hr(threshold_hr=165.4)["stored"]["threshold_hr"] == 165
    event = coach.add_event("La Bisou", FUTURE_EVENT_DATE, distance_km=148.0, elevation_m=2412.5)[
        "stored"
    ]
    assert event["distance_km"] == 148.0
    assert event["elevation_m"] == 2412.5


# --------------------------------------------------------------------------
# planning
# --------------------------------------------------------------------------


def test_a_valid_spec_is_stored_with_its_session_read_back_out():
    result = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    stored = result["planned_workouts"][0]
    assert result["saved"] == 1
    assert stored["name"] == "Sweet Spot 3x10"
    assert stored["planned_seconds"] == 3600
    assert "Sweet Spot 3x10" in stored["table"]
    assert stored["spec"] == SPEC, "the spec must be stored verbatim and stay renderable"


def test_an_invalid_spec_is_refused_rather_than_stored():
    """A plan that cannot be rendered would fail on the morning it is due."""
    result = coach.save_planned_workouts(
        [{"spec": {"name": "No FTP", "blocks": []}, "scheduled_date": "2026-07-06"}]
    )
    assert result["saved"] == 0 and result["refused"] == 1
    assert any("ftp" in error for error in result["refusals"][0]["errors"])


def test_one_bad_session_does_not_lose_the_rest_of_the_week():
    result = coach.save_planned_workouts(
        [
            {"spec": SPEC, "scheduled_date": "2026-07-05"},
            {"spec": {"name": "broken"}, "scheduled_date": "2026-07-07"},
            {"spec": SPEC, "scheduled_date": "2026-07-09"},
        ]
    )
    assert result["saved"] == 2 and result["refused"] == 1


def test_a_spec_with_a_typo_key_is_stored_with_the_warning_attached():
    spec = {**SPEC, "blocks": [{"type": "steady", "duration": 600, "power_pct": 60, "powr": 1}]}
    result = coach.save_planned_workouts([{"spec": spec, "scheduled_date": "2026-07-05"}])
    assert result["saved"] == 1
    assert any("powr" in warning for warning in result["planned_workouts"][0]["warnings"])


def test_a_second_session_on_one_day_is_flagged_not_blocked():
    coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    result = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    assert result["saved"] == 1
    assert "already planned" in result["planned_workouts"][0]["warning"]


def test_replacing_a_spec_with_an_invalid_one_changes_nothing():
    """Raised, not returned. A returned {"updated": False} came back inside the
    tool layer's {"ok": True, ...} envelope — a failure reported as success."""
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    with pytest.raises(coach.CoachError, match="nothing was changed"):
        coach.update_planned_workout(planned_id, spec={"name": "broken"})
    assert coach.get_week("2026-07-01", "2026-07-10")["planned_workouts"][0]["spec"] == SPEC


def test_replacing_a_spec_reports_spec_not_its_storage_columns():
    """`updated_fields` names what the caller passed. `spec_json` and
    `warnings_json` are the columns a spec is stored in — neither is a name a
    caller can pass back, so a response naming them names nothing usable."""
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    result = coach.update_planned_workout(planned_id, spec=SPEC)
    assert result["updated_fields"] == ["spec"]


def test_a_status_only_update_does_not_report_a_spec():
    """Value just outside the mapping: no spec given, no spec reported."""
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    result = coach.update_planned_workout(planned_id, status="skipped")
    assert result["updated_fields"] == ["status"]


def test_marking_pushed_without_a_platform_is_called_out():
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    result = coach.update_planned_workout(saved["planned_workouts"][0]["id"], status="pushed")
    assert "pushed_to is unset" in result["note"]


# --------------------------------------------------------------------------
# the week
# --------------------------------------------------------------------------


def _week_with_a_plan_and_a_ride():
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    saved = coach.save_planned_workouts(
        [
            {"spec": SPEC, "scheduled_date": "2026-07-05"},
            {"spec": SPEC, "scheduled_date": "2026-07-07"},
        ]
    )
    coach.import_activities([RIDE])
    return saved["planned_workouts"][0]["id"]


def test_a_session_whose_day_has_passed_with_no_ride_is_a_deviation():
    _week_with_a_plan_and_a_ride()
    week = coach.get_week("2026-07-01", "2026-07-12", today="2026-07-20")
    missed = week["deviations"]["planned_not_ridden"]
    assert [entry["scheduled_date"] for entry in missed] == ["2026-07-05", "2026-07-07"]
    assert "no ride is linked" in missed[0]["sentence"]


def test_a_future_session_is_not_yet_a_deviation():
    _week_with_a_plan_and_a_ride()
    week = coach.get_week("2026-07-01", "2026-07-12", today="2026-07-06")
    assert [e["scheduled_date"] for e in week["deviations"]["planned_not_ridden"]] == ["2026-07-05"]


def test_an_unlinked_ride_is_reported_as_unplanned():
    _week_with_a_plan_and_a_ride()
    week = coach.get_week("2026-07-01", "2026-07-12", today="2026-07-20")
    assert len(week["deviations"]["ridden_not_planned"]) == 1
    assert "nothing planned for it" in week["deviations"]["ridden_not_planned"][0]["sentence"]


def test_linking_the_ride_clears_both_deviations_for_that_day():
    planned_id = _week_with_a_plan_and_a_ride()
    coach.link_activity(planned_id, auto=True)
    week = coach.get_week("2026-07-01", "2026-07-12", today="2026-07-20")
    assert week["deviations"]["ridden_not_planned"] == []
    assert [e["scheduled_date"] for e in week["deviations"]["planned_not_ridden"]] == ["2026-07-07"]


def test_a_race_day_ride_linked_to_an_event_is_not_an_unplanned_deviation():
    """It was training the plan knew about. It still counts toward load."""
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities([RIDE])
    event = coach.add_event("Club 100", "2026-07-05", priority="B")["stored"]
    coach.record_race_result(event["id"], garmin_activity_id="5001", finish_time="1:10:00")
    week = coach.get_week("2026-07-01", "2026-07-12", today="2026-07-20")
    assert week["deviations"]["ridden_not_planned"] == []
    assert week["totals"]["actual_tss"] == pytest.approx(64.6, abs=0.05)


def test_a_stale_ftp_on_a_stored_session_is_flagged():
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-08-05"}])
    coach.log_ftp(value_watts=290, effective_date="2026-08-01")
    week = coach.get_week("2026-08-01", "2026-08-10", today="2026-08-02")
    assert "written against 266 W" in week["planned_workouts"][0]["stale_ftp"]


def test_a_backwards_date_range_is_refused():
    with pytest.raises(coach.CoachError, match="is before start"):
        coach.get_week("2026-07-10", "2026-07-01")


# --------------------------------------------------------------------------
# linking
# --------------------------------------------------------------------------


def test_auto_link_refuses_to_choose_between_two_rides_on_one_day():
    """Picking the wrong one produces a report that is confidently about the
    wrong session, and nothing downstream would ever reveal it."""
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities(
        [RIDE, {**RIDE, "activityId": 5002, "activityName": "Commute", "duration": 1800.0}]
    )
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    result = coach.link_activity(saved["planned_workouts"][0]["id"], auto=True)
    assert result["linked"] is False
    assert len(result["candidates"]) == 2
    assert "ambiguous" in result["reason"]


def test_auto_link_with_no_ride_that_day_says_so():
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-09"}])
    result = coach.link_activity(saved["planned_workouts"][0]["id"], auto=True)
    assert result["linked"] is False
    assert "no cycling activity" in result["reason"]


def test_linking_marks_the_session_completed():
    planned_id = _week_with_a_plan_and_a_ride()
    result = coach.link_activity(planned_id, auto=True)
    assert result["linked"] is True
    assert result["planned_workout"]["status"] == "completed"


def test_linking_a_ride_from_another_day_warns():
    coach.import_activities([RIDE])
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-08"}])
    result = coach.link_activity(saved["planned_workouts"][0]["id"], garmin_activity_id="5001")
    assert result["linked"] is True
    assert "planned for 2026-07-08" in result["warning"]


# --------------------------------------------------------------------------
# events
# --------------------------------------------------------------------------


def test_the_next_a_event_is_the_anchor_and_the_bs_are_not():
    """Dates are offsets from today, not hardcoded — a fixed date rots the
    moment wall-clock 'today' passes it, and the event under test is then
    born `completed` instead of `upcoming` (see `FUTURE_EVENT_DATE`,
    above), which breaks these assertions for a reason that has nothing to
    do with the code under test."""
    today = date.today()
    b_days = 10
    a_days = 36
    later_a_days = 400
    coach.add_event("Local crit", (today + timedelta(days=b_days)).isoformat(), priority="B")
    coach.add_event(
        "La Grande",
        (today + timedelta(days=a_days)).isoformat(),
        priority="A",
        distance_km=148,
        elevation_m=2412,
    )
    coach.add_event("Next year", (today + timedelta(days=later_a_days)).isoformat(), priority="A")
    listing = coach.list_events(today=today.isoformat())
    assert listing["next_a_event"]["name"] == "La Grande"
    assert listing["weeks_to_next_a_event"] == pytest.approx(a_days / 7, abs=0.05)


def test_past_and_upcoming_can_be_asked_for_separately():
    today = date.today()
    coach.add_event("Last year", "2025-09-27", priority="A", status="completed")
    coach.add_event("This year", FUTURE_EVENT_DATE, priority="A")
    assert coach.list_events("past", today=today.isoformat())["count"] == 1
    assert coach.list_events("upcoming", today=today.isoformat())["count"] == 1


def test_a_result_refuses_a_ride_from_the_wrong_day():
    """The realistic slip is the Sunday spin after a Saturday race."""
    coach.import_activities([RIDE])  # 2026-07-05
    event = coach.add_event("Club 100", "2026-07-04", priority="B")["stored"]
    with pytest.raises(coach.CoachError, match="is dated 2026-07-05"):
        coach.record_race_result(event["id"], garmin_activity_id="5001")


def test_a_result_with_force_links_anyway():
    coach.import_activities([RIDE])
    event = coach.add_event("Club 100", "2026-07-04", priority="B")["stored"]
    result = coach.record_race_result(event["id"], garmin_activity_id="5001", force=True)
    assert result["stored"]["linked_activity_id"] is not None


def test_a_finish_time_takes_the_clock_form_and_reads_back_the_same():
    event = coach.add_event("Club 100", "2026-07-04", priority="B")["stored"]
    result = coach.record_race_result(event["id"], finish_time="4:32:10", debrief="held on")
    assert result["stored"]["finish_time_s"] == 16330
    assert result["stored"]["finish_time"] == "4:32:10"
    assert result["stored"]["status"] == "completed"


def test_a_result_without_a_debrief_asks_for_one():
    event = coach.add_event("Club 100", "2026-07-04", priority="B")["stored"]
    result = coach.record_race_result(event["id"], finish_time=16330)
    assert "No debrief stored" in result["missing"]


def test_a_debrief_comes_back_when_the_event_is_listed_again():
    event = coach.add_event("La Grande", "2025-09-27", priority="A", status="completed")["stored"]
    coach.record_race_result(event["id"], debrief="cracked at 120 km, ate nothing after hour three")
    past = coach.list_events("past", today="2026-08-22")["events"][0]
    assert "cracked at 120 km" in past["debrief"]


# --------------------------------------------------------------------------
# form and compliance
# --------------------------------------------------------------------------


def test_form_is_computed_from_the_stored_rides():
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities([RIDE])
    result = coach.get_form("2026-07-05", "2026-07-06")
    assert result["series"][0]["tss"] == pytest.approx(64.6, abs=0.05)
    # 64.642 / 42 = 1.539 and 64.642 / 7 = 9.235, reported to one decimal.
    assert result["series"][0]["ctl"] == 1.5
    assert result["series"][1]["tsb"] == -7.7


def test_a_short_history_is_reported_as_not_yet_converged():
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities([RIDE])
    assert "warmup_incomplete" in coach.get_form("2026-07-06", "2026-07-10")


def test_form_says_when_heart_rate_rides_are_in_the_mix():
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.log_hr(threshold_hr=170, effective_date="2026-06-01")
    coach.import_activities([{k: v for k, v in RIDE.items() if k not in ("avgPower", "normPower")}])
    assert "mixed_methods_warning" in coach.get_form("2026-07-05", "2026-07-06")


# Eight laps for eight blocks, summing to the ride's 4200 s. Against a 266 W
# FTP the plan asks for 146 / 239 / 133 W, so: the intervals go 240, 228, 205 —
# the third one falling away — the recoveries are ridden easier than the
# ceiling, and the cooldown runs 15 minutes instead of 5.
LAPS = {
    "lapDTOs": [
        {"duration": 600.0, "averagePower": 145.0, "averageHR": 120},
        {"duration": 600.0, "averagePower": 240.0, "averageHR": 158},
        {"duration": 300.0, "averagePower": 110.0, "averageHR": 130},
        {"duration": 600.0, "averagePower": 228.0, "averageHR": 160},
        {"duration": 300.0, "averagePower": 110.0, "averageHR": 128},
        {"duration": 600.0, "averagePower": 205.0, "averageHR": 162},
        {"duration": 300.0, "averagePower": 110.0, "averageHR": 125},
        {"duration": 900.0, "averagePower": 120.0, "averageHR": 115},
    ]
}


def _linked_session_with_laps():
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities([RIDE])
    coach.import_activity_laps(LAPS, garmin_activity_id="5001")
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.link_activity(planned_id, auto=True)
    return planned_id


def test_compliance_reads_block_by_block_when_the_laps_line_up():
    """Eight laps against eight blocks — the repeat expanded, as a head unit does."""
    report = coach.compliance_report(_linked_session_with_laps())
    assert report["alignment"] == "by_lap"
    assert len(report["blocks"]) == 8
    assert report["blocks"][5]["verdict"] == "under"
    assert report["blocks"][5]["sentence"] == "the sixth block fell to 205 W against a 239 W target"


def test_compliance_does_not_count_an_easy_recovery_against_the_athlete():
    report = coach.compliance_report(_linked_session_with_laps())
    recoveries = [block for block in report["blocks"] if block["role"] == "recovery"]
    assert [block["verdict"] for block in recoveries] == ["easier_than_target"] * 3
    assert report["off_target_blocks"] == 1


def test_compliance_notices_a_block_ridden_far_longer_than_planned():
    report = coach.compliance_report(_linked_session_with_laps())
    assert report["blocks"][7]["duration_verdict"] == "long"
    assert "15:00 ridden against 05:00 planned" in report["blocks"][7]["sentence"]


def test_compliance_refuses_to_pair_laps_that_do_not_match_the_plan():
    """Six laps against eight blocks aligned by position is a confident lie."""
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities([RIDE])
    coach.import_activity_laps({"lapDTOs": LAPS["lapDTOs"][:6]}, garmin_activity_id="5001")
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.link_activity(planned_id, auto=True)

    report = coach.compliance_report(planned_id)
    assert report["alignment"] == "mismatch"
    assert report["blocks"] == []
    assert any("6 laps were recorded against 8" in s for s in report["sentences"])


def test_compliance_without_laps_compares_the_totals_and_says_so():
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities([RIDE])
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.link_activity(planned_id, auto=True)

    report = coach.compliance_report(planned_id)
    assert report["alignment"] == "none"
    assert any("No laps are stored" in s for s in report["sentences"])
    assert report["planned"]["duration"] == "1:00:00"


def test_compliance_needs_something_to_compare_against():
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    with pytest.raises(coach.CoachError, match="no activity linked"):
        coach.compliance_report(saved["planned_workouts"][0]["id"])


def test_split_summaries_are_refused_by_the_lap_import():
    coach.import_activities([RIDE])
    with pytest.raises(GarminPayloadError, match="get_activity_splits"):
        coach.import_activity_laps(
            {"splitSummaries": [{"splitType": "CLIMB"}]}, garmin_activity_id="5001"
        )


def test_laps_that_do_not_add_up_to_the_ride_are_flagged():
    coach.import_activities([RIDE])
    result = coach.import_activity_laps(
        {"lapDTOs": [{"duration": 600.0}]}, garmin_activity_id="5001"
    )
    assert "belong to a different" in result["warning"]


def test_re_importing_laps_replaces_rather_than_doubles_them():
    coach.import_activities([RIDE])
    coach.import_activity_laps(LAPS, garmin_activity_id="5001")
    result = coach.import_activity_laps(LAPS, garmin_activity_id="5001")
    assert result["stored_laps"] == 8


# --------------------------------------------------------------------------
# backup and restore
# --------------------------------------------------------------------------


def _populate():
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.log_weight(72.5, "2026-06-01")
    coach.import_activities([RIDE])
    coach.import_activity_laps(LAPS, garmin_activity_id="5001")
    coach.add_event("La Grande", "2026-09-27", priority="A")
    coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])


def test_a_restore_round_trips_every_table():
    _populate()
    export = coach.export_data()
    restored = coach.import_data(export["data"], force=True, expected_digest=export["digest"])
    assert restored["restored"] is True
    assert coach.export_data()["digest"] == export["digest"], "the restore must be lossless"


def test_a_restore_refuses_a_non_empty_database_by_default():
    _populate()
    export = coach.export_data()
    with pytest.raises(coach.CoachError, match="already holds data") as raised:
        coach.import_data(export["data"])
    # The per-table counts ride in the message: a refusal is raised, so there
    # is no sibling key to carry them.
    assert "activities: 1" in str(raised.value)
    assert coach.export_data()["digest"] == export["digest"], "nothing may have been touched"


def test_a_restore_refuses_a_payload_that_does_not_match_its_digest():
    _populate()
    export = coach.export_data()
    with pytest.raises(coach.CoachError, match="not the export it claims to be"):
        coach.import_data(export["data"], force=True, expected_digest="0123456789abcdef")
    assert coach.list_activities()["count"] == 1, "nothing may have been touched"


def test_a_restore_from_a_newer_schema_is_refused():
    _populate()
    export = coach.export_data()
    export["data"]["schema_version"] = store.CURRENT_SCHEMA_VERSION + 5
    with pytest.raises(coach.CoachError, match="Upgrade first"):
        coach.import_data(export["data"], force=True)
    assert coach.list_activities()["count"] == 1, "nothing may have been touched"


def test_import_data_refusals_reach_the_tool_layer_as_ok_false():
    """A refusal is raised so `_coach` renders it in one place; a returned
    `restored: False` arrived as `ok: true`."""
    from cycling_mcp import server

    _populate()
    export = coach.export_data()
    reply = json.loads(server.import_data(data=export["data"], force=True, expected_digest="0123"))
    assert reply["ok"] is False
    assert "not the export it claims to be" in reply["error"]
    assert "restored" not in reply
    assert coach.list_activities()["count"] == 1


def _populate_every_table():
    """`_populate` plus a row in each table the restore validates."""
    _populate()
    coach.log_hr(threshold_hr=170, max_hr=190, resting_hr=50, effective_date="2026-06-01")
    coach.update_profile(height_cm=180, birth_year=1990, gender="male")
    event = coach.add_event("Past race", "2026-06-20", priority="B")["stored"]
    coach.record_race_result(event["id"], finish_time="1:10:00", debrief="fine")
    nutrition.add_ingredients(
        [
            {
                "name": "Skyr nature 0%",
                "kcal_100g": 63,
                "protein_100g": 11,
                "fiber_100g": 0,
                "carbs_100g": 4,
                "default_portion_g": 200,
                "package_price": 2.40,
                "package_weight_g": 400,
            }
        ]
    )
    nutrition.save_meal("Petit-dej", [{"ingredient": "Skyr nature 0%", "grams": 200}])
    nutrition.log_food(
        [{"ingredient": "Skyr nature 0%", "grams": 150}, {"label": "Canteen plate", "kcal": 600}],
        log_date="2026-06-10",
        slot="lunch",
    )
    nutrition.set_goal(
        "lose",
        target_weight_kg=68,
        milestone_weight_kg=70,
        rate_kg_per_week=-0.5,
        effective_date="2026-06-01",
    )
    # One day only: a confirm recomputes the suggestion over its training window.
    nutrition.confirm_targets(date_str="2026-06-10")


_MISSING = object()


def _restore_with(table, index, column, value):
    export = coach.export_data()
    export["data"]["tables"][table][index][column] = value
    return coach.import_data(export["data"], force=True)


@pytest.mark.parametrize(
    ("table", "column", "bad", "fragment"),
    [
        ("ingredients", "kcal_100g", "n/a", "must be a number"),
        # A NOT NULL column absent from the row would otherwise fail inside the
        # transaction, after the delete sweep, as "the database could not be used".
        ("ftp_history", "value_watts", _MISSING, "must not be null"),
        ("weight_history", "value_kg", _MISSING, "must not be null"),
        ("ingredients", "kcal_100g", _MISSING, "must not be null"),
        ("ingredients", "protein_100g", _MISSING, "must not be null"),
        ("ingredients", "fiber_100g", _MISSING, "must not be null"),
        ("food_log", "kcal", _MISSING, "must not be null"),
        ("daily_targets", "protein_g", _MISSING, "must not be null"),
        ("meal_items", "grams", _MISSING, "must not be null"),
        ("food_log", "kcal", "n/a", "must be a number"),
        ("food_log", "kcal", -60, "at least 0"),
        ("food_log", "protein_g", "n/a", "must be a number"),
        ("food_log", "fiber_g", float("inf"), "finite"),
        ("food_log", "cost", -1, "at least 0"),
        ("food_log", "grams", [150], "must be a number"),
        ("daily_targets", "kcal", "n/a", "must be a number"),
        # The write tool's own ranges (`confirm_targets`), not just a floor.
        ("daily_targets", "kcal", 499.5, "outside"),
        ("daily_targets", "kcal", 12000.5, "outside"),
        ("daily_targets", "protein_g", -1, "outside"),
        ("daily_targets", "protein_g", 500.5, "outside"),
        ("daily_targets", "fiber_g", -1, "outside"),
        ("daily_targets", "fiber_g", 200.5, "outside"),
        ("meal_items", "grams", "n/a", "must be a number"),
        # Floor only: `save_meal` by portions multiplies past GRAMS_LIMITS.
        ("meal_items", "grams", -1, "at least 0"),
        ("events", "distance_km", "148 km", "must be a number"),
        ("events", "elevation_m", -2412, "at least 0"),
        ("events", "finish_time_s", "abc", "not a duration"),
        ("activities", "avg_hr", "n/a", "must be a number"),
        ("activities", "duration_s", float("inf"), "finite"),
        ("activity_laps", "lap_index", 1.5, "whole number"),
        ("activity_laps", "lap_index", _MISSING, "must not be null"),
        ("activity_laps", "avg_power", float("nan"), "finite"),
        ("nutrition_goals", "target_weight_kg", "n/a", "must be a number"),
        ("nutrition_goals", "milestone_weight_kg", 10, "outside"),
        ("nutrition_goals", "rate_kg_per_week", 3, "outside"),
        ("events", "finish_time_s", 2**63, "outside"),
        ("events", "finish_time_s", -(2**63) - 1, "outside"),
        ("ingredients", "kcal_100g", -60, "outside"),
        ("ingredients", "kcal_100g", True, "must be a number"),
        ("ingredients", "kcal_100g", None, "must not be null"),
        ("ingredients", "package_price", "3,50", "must be a number"),
        ("ingredients", "package_weight_g", 100000.5, "outside"),
        ("ingredients", "default_portion_g", [200], "must be a number"),
        ("ftp_history", "value_watts", "n/a", "must be a number"),
        ("ftp_history", "value_watts", -60, "outside"),
        ("ftp_history", "value_watts", 266.5, "whole number"),
        ("weight_history", "value_kg", "n/a", "must be a number"),
        ("weight_history", "value_kg", float("nan"), "finite"),
        ("hr_history", "threshold_hr", 300, "outside"),
        ("athlete", "birth_year", "nineteen-ninety", "must be a number"),
        ("athlete", "height_cm", "n/a", "must be a number"),
        ("athlete", "height_cm", 99, "outside"),
    ],
)
def test_a_restore_refuses_a_corrupt_numeric_cell_by_name(table, column, bad, fragment):
    """Round 10 hardened the readers; a hand-edited export restored through
    `import_data` still put anything into the other tables. `kcal_100g = "n/a"`
    was a bare TypeError out of `macros_for` (past `_coach`'s catch), `-60`
    froze a negative calorie count into the food log, and a text FTP took down
    `get_zones`. The refusal names the cell, and — because it runs on the payload
    alone, before the database is opened — nothing was deleted."""
    _populate_every_table()
    export = coach.export_data()
    before_count = coach.list_activities()["count"]
    if bad is _MISSING:
        del export["data"]["tables"][table][0][column]
    else:
        export["data"]["tables"][table][0][column] = bad

    with pytest.raises(coach.CoachError) as raised:
        coach.import_data(export["data"], force=True)

    assert f"tables.{table}[0].{column}" in str(raised.value)
    assert fragment in str(raised.value)
    assert coach.export_data()["digest"] == export["digest"], "the database must be untouched"
    assert coach.list_activities()["count"] == before_count


def test_a_restore_names_the_row_index_of_the_offending_cell():
    _populate_every_table()
    export = coach.export_data()
    export["data"]["tables"]["ftp_history"].append(
        {**export["data"]["tables"]["ftp_history"][0], "value_watts": "n/a"}
    )
    with pytest.raises(coach.CoachError, match=r"tables\.ftp_history\[1\]\.value_watts"):
        coach.import_data(export["data"], force=True)


def test_a_restore_shape_refusal_deletes_nothing():
    """The row-shape checks used to sit inside the open transaction, after the
    delete sweep; they now precede the database entirely."""
    _populate_every_table()
    before = coach.export_data()["digest"]
    export = coach.export_data()
    export["data"]["tables"]["ingredients"] = "oops"
    with pytest.raises(coach.CoachError, match="must be a list of rows"):
        coach.import_data(export["data"], force=True)
    assert coach.export_data()["digest"] == before


@pytest.mark.parametrize(
    ("table", "column", "value"),
    [
        ("ingredients", "kcal_100g", 900.0),
        ("ingredients", "kcal_100g", 0),
        ("ingredients", "package_price", None),
        ("ftp_history", "value_watts", 40),
        ("ftp_history", "value_watts", 700),
        ("weight_history", "value_kg", 25.0),
        ("weight_history", "value_kg", 300.0),
        ("hr_history", "threshold_hr", 240),
        ("hr_history", "threshold_hr", 25),
        ("athlete", "birth_year", date.today().year),
        ("athlete", "birth_year", 1900),
        ("athlete", "birth_year", None),
        ("athlete", "height_cm", None),
        ("athlete", "height_cm", 250.0),
        # Every pre-0.3.0 release could store a zero or negative finish time
        # and the read side already treats it as absent. Type and finiteness
        # only: refusing the restore over a legacy placeholder loses the
        # whole database.
        ("events", "finish_time_s", 0),
        ("events", "finish_time_s", -60),
        ("events", "finish_time_s", None),
        # SQLite's INTEGER is signed 64-bit: the only bound a legacy placeholder
        # is held to, because past it the driver raises without naming a cell.
        ("events", "finish_time_s", 2**63 - 1),
        ("events", "finish_time_s", -(2**63)),
        ("food_log", "kcal", 0),
        ("food_log", "kcal", 45000.0),
        ("food_log", "protein_g", None),
        ("food_log", "cost", None),
        ("daily_targets", "kcal", 500.0),
        ("daily_targets", "kcal", 12000.0),
        ("daily_targets", "protein_g", 0),
        ("daily_targets", "protein_g", 500.0),
        ("daily_targets", "fiber_g", 200.0),
        ("meal_items", "grams", 5000.0),
        # Above GRAMS_LIMITS and at the floor: a meal saved by portions is
        # legitimately past 5000 g, and a stored 0 restores like a food-log 0.
        ("meal_items", "grams", 6000.0),
        ("meal_items", "grams", 0),
        ("events", "distance_km", 0),
        ("events", "elevation_m", None),
        # Type and finiteness only: legacy zeros, negatives and fractional heart
        # rates read as absent already and must not block a restore.
        ("activities", "duration_s", 0),
        ("activities", "avg_power", -50),
        ("activities", "calories", None),
        ("activities", "distance_m", 0),
        ("activity_laps", "avg_hr", 150.5),
        ("nutrition_goals", "target_weight_kg", None),
        ("nutrition_goals", "rate_kg_per_week", -2.0),
        ("nutrition_goals", "rate_kg_per_week", 2.0),
    ],
)
def test_a_restore_takes_a_value_just_inside_every_guard(table, column, value):
    _populate_every_table()
    restored = _restore_with(table, 0, column, value)
    assert restored["restored"] is True
    # Reads over the restored rows do not crash, whatever the legacy cell holds.
    coach.list_events()
    coach.get_profile()
    coach.get_zones()
    nutrition.day_summary("2026-06-10")
    nutrition.list_meals()
    nutrition.get_goal()


@pytest.mark.parametrize(
    ("table", "column", "spelled", "stored"),
    [
        ("ftp_history", "value_watts", "\uff12\uff15\uff10", 250),
        ("ftp_history", "value_watts", "2_50", 250),
        ("weight_history", "value_kg", "7_2.5", 72.5),
        ("ingredients", "kcal_100g", "1_0", 10.0),
        ("food_log", "kcal", "\uff16\uff10\uff10", 600.0),
        ("meal_items", "grams", "2_00", 200.0),
        ("activities", "duration_s", "4_200", 4200.0),
        ("activity_laps", "avg_power", "1_45", 145.0),
    ],
)
def test_a_restore_binds_the_checked_number_not_the_text_it_was_read_from(
    table, column, spelled, stored
):
    """`float()`/`int()` accept full-width digits and underscores that SQLite's
    column affinity does not convert, so binding the raw cell stored TEXT and
    every later read raised a bare `TypeError`. The validated number is what is
    inserted."""
    _populate_every_table()
    _restore_with(table, 0, column, spelled)

    cell = coach.export_data()["data"]["tables"][table][0][column]
    assert cell == stored
    assert type(cell) is type(stored)
    coach.get_zones()
    coach.get_profile()
    nutrition.day_summary("2026-06-10")
    nutrition.list_meals()
    nutrition.log_food([{"ingredient": "Skyr nature 0%", "grams": 100}], log_date="2026-06-11")


@pytest.mark.parametrize(
    ("table", "column", "value"),
    [
        ("hr_history", "threshold_hr", 241),
        ("athlete", "birth_year", date.today().year + 1),
        ("athlete", "birth_year", 1899),
    ],
)
def test_a_restore_refuses_a_value_just_outside_every_guard(table, column, value):
    _populate_every_table()
    with pytest.raises(coach.CoachError, match=rf"tables\.{table}\[0\]\.{column}"):
        _restore_with(table, 0, column, value)


def test_a_restore_still_round_trips_every_table_with_every_table_populated():
    _populate_every_table()
    export = coach.export_data()
    assert all(export["counts"][t] for t in ("athlete", "ftp_history", "weight_history"))
    assert all(export["counts"][t] for t in ("hr_history", "events", "ingredients"))
    restored = coach.import_data(export["data"], force=True, expected_digest=export["digest"])
    assert restored["restored"] is True
    assert coach.export_data()["digest"] == export["digest"]


@pytest.mark.parametrize("bad_version", [[7], True, 7.9])
def test_import_data_refuses_a_malformed_schema_version_by_name(bad_version):
    """`int([7])` is a bare TypeError past _coach; `int(True)` reads as v1
    silently; `int(7.9)` truncates silently. All three must refuse by name
    instead."""
    _populate()
    export = coach.export_data()
    export["data"]["schema_version"] = bad_version
    with pytest.raises(coach.CoachError, match="schema_version"):
        coach.import_data(export["data"], force=True)


@pytest.mark.parametrize("version", [7.0, "7"])
def test_import_data_accepts_equivalent_schema_version_spellings(version):
    """Just outside the guard: an integral float and a numeral string are
    genuine whole numbers, not malformed ones."""
    _populate()
    export = coach.export_data()
    export["data"]["schema_version"] = version
    result = coach.import_data(export["data"], force=True)
    assert result["restored"] is True


def test_import_data_treats_a_missing_schema_version_as_zero():
    _populate()
    export = coach.export_data()
    del export["data"]["schema_version"]
    result = coach.import_data(export["data"], force=True)
    assert result["restored"] is True


def test_a_restore_into_an_empty_database_needs_no_force():
    _populate()
    export = coach.export_data()
    coach.import_data(export["data"], force=True)  # clears and refills
    assert coach.list_activities()["count"] == 1


def test_a_text_value_stored_in_a_measured_column_lists_as_none_not_a_crash():
    """A database written by an older build (or edited by hand) can leave text
    sitting in a measured column. A bare `value > 0` there is a raw `TypeError`
    that takes the whole listing down; `_positive` must read it as no
    measurement instead. Text can no longer arrive through `import_data`
    (activities are validated on restore), so the cell is written directly."""
    import sqlite3

    coach.import_activities([RIDE])
    planned_id = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])[
        "planned_workouts"
    ][0]["id"]
    coach.link_activity(planned_id, garmin_activity_id="5001")

    conn = sqlite3.connect(store.db_path())
    conn.execute("UPDATE activities SET max_power = 'n/a'")
    conn.commit()
    conn.close()

    listed = coach.list_activities()["activities"][0]
    assert listed["max_power"] is None
    # Neither read surface raises on the corrupted row.
    coach.compute_load()
    coach.compliance_report(planned_id)


# --------------------------------------------------------------------------
# review round 12, restore validation: what a restore checks on the payload alone
# --------------------------------------------------------------------------


def _tables_of(export):
    return export["data"]["tables"]


def _refused_restore(mutate, *fragments):
    """Populate every table, mutate the exported tables, and require the restore
    to be refused by a `CoachError` that carries every fragment — with the
    database byte-identical afterwards (the checks run before it is opened).
    Populates once per test: a refusal changes nothing, so a second call in the
    same test would otherwise stack a second set of rows and shift every index."""
    if not coach.export_data()["counts"]["ftp_history"]:
        _populate_every_table()
    export = coach.export_data()
    mutate(_tables_of(export))
    with pytest.raises(coach.CoachError) as raised:
        coach.import_data(export["data"], force=True)
    message = str(raised.value)
    for fragment in fragments:
        assert fragment in message, (fragment, message)
    assert coach.export_data()["digest"] == export["digest"], "the database must be untouched"
    return message


def test_a_meal_saved_by_portions_above_the_grams_cap_still_restores():
    """`save_meal` by portions stores `count x default_portion_g` with no cap, so a
    batch-cook meal can be 6000 g. The restore used to hold `meal_items.grams` to
    GRAMS_LIMITS and refused this build's own export, with no way to re-export out
    of it."""
    _populate()
    nutrition.add_ingredients(
        [
            {
                "name": "Soup base",
                "kcal_100g": 50,
                "protein_100g": 2,
                "fiber_100g": 1,
                "default_portion_g": 3000,
            }
        ]
    )
    nutrition.save_meal("Soup party", [{"ingredient": "Soup base", "portions": 2}])

    def soup_grams():
        meal = next(m for m in nutrition.list_meals()["meals"] if m["name"] == "Soup party")
        return [item["grams"] for item in meal["items"]]

    assert soup_grams() == [6000.0]
    export = coach.export_data()
    restored = coach.import_data(export["data"], force=True, expected_digest=export["digest"])
    assert restored["restored"] is True
    assert coach.export_data()["digest"] == export["digest"]
    assert soup_grams() == [6000.0]


def test_an_infinite_activity_or_lap_cell_is_refused_by_name_and_finite():
    """`json.loads('1e400')` is `inf`, which passed `_positive` and then took every
    range containing the ride down at `round()`."""
    message = _refused_restore(
        lambda t: t["activities"][0].__setitem__("duration_s", float("inf")),
        "tables.activities[0].duration_s",
        "finite",
    )
    assert "nothing was restored" in message
    _refused_restore(
        lambda t: t["activity_laps"][0].__setitem__("avg_power", float("nan")),
        "tables.activity_laps[0].avg_power",
        "finite",
    )


def test_an_infinite_stored_duration_lists_as_none_and_every_range_still_answers():
    """A row that already holds `inf` (restored by an older build) is "this row
    does not say", not a crash and not invalid JSON on the wire."""
    import sqlite3

    from cycling_mcp import server

    coach.import_activities([RIDE])
    conn = sqlite3.connect(store.db_path())
    conn.execute(
        "UPDATE activities SET duration_s = ?, avg_power = ?, calories = ?",
        (float("inf"), float("inf"), float("inf")),
    )
    conn.commit()
    conn.close()

    listed = coach.list_activities()["activities"][0]
    assert listed["duration_s"] is None
    assert listed["avg_power"] is None
    coach.compute_load()
    week = coach.get_week("2026-07-01", "2026-07-10")
    assert week["activities"][0]["duration_s"] is None
    training = nutrition.day_summary("2026-07-05")["training"]
    assert training["measured_exercise_kcal"] is None
    assert training["activity_seconds"] == 0
    assert training["day_type"] != "big_session"
    text = server.list_activities()
    assert "Infinity" not in text and "NaN" not in text
    assert json.loads(text)["activities"][0]["duration_s"] is None


def _raw_update(sql: str, params: tuple = ()) -> None:
    import sqlite3

    conn = sqlite3.connect(store.db_path())
    conn.execute(sql, params)
    conn.commit()
    conn.close()


def test_an_infinite_raw_activity_column_lists_as_none_not_infinity():
    """`distance_m`/`elevation_gain_m` stay raw on purpose, but raw is not
    "anything": a non-finite value serialised as `Infinity`, which is not JSON."""
    from cycling_mcp import server

    coach.import_activities([RIDE])
    _raw_update(
        "UPDATE activities SET distance_m = ?, elevation_gain_m = ?", (float("inf"), float("-inf"))
    )
    listed = coach.list_activities()["activities"][0]
    assert listed["distance_m"] is None
    assert listed["elevation_gain_m"] is None
    assert "Infinity" not in server.list_activities()


def test_a_zero_raw_activity_distance_still_lists_as_zero():
    """Just inside: a trainer ride's 0 distance is a real datum and stays raw."""
    coach.import_activities([RIDE])
    _raw_update("UPDATE activities SET distance_m = 0, elevation_gain_m = 0")
    listed = coach.list_activities()["activities"][0]
    assert listed["distance_m"] == 0
    assert listed["elevation_gain_m"] == 0


def test_an_infinite_raw_lap_column_does_not_reach_the_compliance_report():
    planned = _linked_session_with_laps()
    _raw_update(
        "UPDATE activity_laps SET distance_m = ?, avg_cadence = ?, elevation_gain_m = ?",
        (float("inf"), float("inf"), float("nan")),
    )
    report = coach.compliance_report(planned)
    assert "Infinity" not in json.dumps(report) and "NaN" not in json.dumps(report)


def test_an_infinite_event_distance_or_finish_time_lists_as_none():
    from cycling_mcp import server

    event_id = _raw_event(
        distance_km=float("inf"), elevation_m=float("nan"), finish_time_s=float("inf")
    )
    entry = next(e for e in coach.list_events()["events"] if e["id"] == event_id)
    assert entry["distance_km"] is None
    assert entry["elevation_m"] is None
    assert entry["finish_time_s"] is None
    text = server.list_events()
    assert "Infinity" not in text and "NaN" not in text


def test_a_zero_event_distance_is_still_reported_as_zero():
    event_id = _raw_event(distance_km=0, elevation_m=0)
    entry = next(e for e in coach.list_events()["events"] if e["id"] == event_id)
    assert entry["distance_km"] == 0
    assert entry["elevation_m"] == 0


# --- NOT NULL cells, foreign keys, unique keys and table shape (round 12) ---


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("ingredients", "name"),
        ("events", "name"),
        ("activities", "local_date"),
        ("daily_targets", "target_date"),
        ("planned_workouts", "spec_json"),
        ("meals", "name_key"),
    ],
)
def test_a_restore_refuses_a_null_not_null_text_cell_by_name(table, column):
    """An unchecked NULL fired the constraint mid-transaction and came back as "the
    coaching database could not be used", blaming a database that was fine."""
    _refused_restore(
        lambda t: t[table][0].__setitem__(column, None),
        f"tables.{table}[0].{column}",
        "must not be null",
    )


@pytest.mark.parametrize(
    ("table", "column", "value"),
    [
        ("ingredients", "name", ["Skyr"]),
        ("activities", "raw_json", {"a": 1}),
        ("events", "note", [1]),
        ("activities", "garmin_activity_id", [5001]),
    ],
)
def test_a_restore_refuses_a_list_or_object_in_a_text_cell_by_name(table, column, value):
    """SQLite cannot bind a list or an object; unchecked, it surfaced as "the coaching
    database could not be used: Error binding parameter ..." with no cell named."""
    _refused_restore(
        lambda t: t[table][0].__setitem__(column, value),
        f"tables.{table}[0].{column}",
        "not text, a number or null",
    )


@pytest.mark.parametrize(
    ("table", "column", "value"),
    [("events", "name", ""), ("ingredients", "name", 5), ("events", "note", None)],
)
def test_a_restore_still_takes_a_scalar_of_any_kind_in_a_text_cell(table, column, value):
    """Just outside the list/object guard: SQLite's TEXT affinity stores an empty
    string or a number as-is, and no export refuses them."""
    _populate_every_table()
    export = coach.export_data()
    _tables_of(export)[table][0][column] = value
    assert coach.import_data(export["data"], force=True)["restored"] is True


def test_a_restore_refuses_an_absent_required_column_but_takes_an_absent_defaulted_one():
    _refused_restore(
        lambda t: t["events"][0].pop("created_at"),
        "tables.events[0].created_at",
        "must not be null",
    )
    # Just outside: `state` is NOT NULL DEFAULT 'as_sold' and `athlete_id` DEFAULT 1, so an
    # export that predates either column still restores.
    _populate_every_table()
    export = coach.export_data()
    del _tables_of(export)["ingredients"][0]["state"]
    del _tables_of(export)["ftp_history"][0]["athlete_id"]
    assert coach.import_data(export["data"], force=True)["restored"] is True
    after = coach.export_data()["data"]["tables"]
    assert after["ingredients"][0]["state"] == "as_sold"
    assert after["ftp_history"][0]["athlete_id"] == 1


def test_a_restore_refuses_a_missing_or_non_numeric_primary_key():
    _refused_restore(
        lambda t: t["ftp_history"][0].pop("id"),
        "tables.ftp_history[0].id",
        "must not be null",
    )
    _refused_restore(
        lambda t: t["ftp_history"][0].__setitem__("id", "one"),
        "tables.ftp_history[0].id",
        "must be a number",
    )


def test_a_text_key_restores_as_the_int_it_names_and_still_resolves():
    """SQLite's affinity makes "1" and 1 one key, so the restore must compare them
    as one — and bind the int."""
    _populate_every_table()
    export = coach.export_data()
    _tables_of(export)["activities"][0]["id"] = "1"
    _tables_of(export)["activity_laps"][0]["activity_id"] = "1"
    assert coach.import_data(export["data"], force=True)["restored"] is True
    tables = coach.export_data()["data"]["tables"]
    assert tables["activities"][0]["id"] == 1
    assert tables["activity_laps"][0]["activity_id"] == 1


@pytest.mark.parametrize(
    ("table", "column", "parent"),
    [
        ("activity_laps", "activity_id", "activities"),
        ("meal_items", "ingredient_id", "ingredients"),
        ("meal_items", "meal_id", "meals"),
        ("events", "linked_activity_id", "activities"),
        ("food_log", "ingredient_id", "ingredients"),
        ("food_log", "meal_id", "meals"),
        ("planned_workouts", "linked_activity_id", "activities"),
    ],
)
def test_a_restore_refuses_a_foreign_key_that_points_outside_the_payload(table, column, parent):
    message = _refused_restore(
        lambda t: t[table][0].__setitem__(column, 999),
        f"tables.{table}[0].{column}",
        "999",
        f"tables.{parent}",
        "nothing was restored",
    )
    assert "not in" in message


def test_a_nullable_foreign_key_may_be_null_and_a_present_one_restores():
    _populate_every_table()
    export = coach.export_data()
    _tables_of(export)["events"][0]["linked_activity_id"] = None
    _tables_of(export)["food_log"][1]["ingredient_id"] = None  # the free-form estimate
    assert coach.import_data(export["data"], force=True)["restored"] is True


def test_a_restore_refuses_a_duplicate_unique_key_naming_both_rows():
    def duplicate(table, **changes):
        return lambda t: t[table].append({**t[table][0], "id": 99, **changes})

    message = _refused_restore(
        duplicate("ingredients"),
        "tables.ingredients[1].name_key",
        "tables.ingredients[0]",
        "duplicates",
    )
    assert "nothing was restored" in message
    _refused_restore(
        duplicate("activities"),
        "tables.activities[1].garmin_activity_id",
        "tables.activities[0]",
    )
    _refused_restore(duplicate("daily_targets"), "tables.daily_targets[1].target_date")
    _refused_restore(duplicate("meals"), "tables.meals[1].name_key")
    _refused_restore(
        lambda t: t["activity_laps"].append({**t["activity_laps"][0], "id": 99}),
        "tables.activity_laps[",
        "lap_index",
    )
    _refused_restore(
        lambda t: t["meal_items"].append({**t["meal_items"][0], "id": 99}),
        "tables.meal_items[1].position",
    )
    _refused_restore(
        lambda t: t["ftp_history"].append(dict(t["ftp_history"][0])),
        "tables.ftp_history[1].id duplicates tables.ftp_history[0]",
    )


def test_a_row_that_differs_in_its_unique_key_restores_and_counts_both():
    _populate_every_table()
    export = coach.export_data()
    ftp = _tables_of(export)["ftp_history"]
    ftp_before = len(ftp)
    ftp.append({**ftp[0], "id": 99, "effective_date": "2026-01-02"})
    # A manual ride has no Garmin id: several of them are not duplicates of one another.
    acts = _tables_of(export)["activities"]
    acts.append({**acts[0], "id": 98, "garmin_activity_id": None})
    acts.append({**acts[0], "id": 99, "garmin_activity_id": None})
    restored = coach.import_data(export["data"], force=True)
    assert restored["counts"]["ftp_history"] == ftp_before + 1
    assert restored["counts"]["activities"] == 3


@pytest.mark.parametrize("bad", [None, 0, "", {}, "oops"])
def test_a_restore_refuses_a_table_that_is_present_but_not_a_list(bad):
    """`tables.get(t) or []` read every one of these as an empty table, and a
    forced restore wiped the table with no refusal."""
    _refused_restore(
        lambda t: t.__setitem__("food_log", bad),
        "tables.food_log must be a list of rows",
    )


def test_a_restore_refuses_an_empty_row_by_column_and_takes_an_absent_table():
    _refused_restore(
        lambda t: t.__setitem__("food_log", [{}]),
        "tables.food_log[0].",
        "must not be null",
    )
    # Just outside: an absent key is an export that predates the table, not a corrupt one.
    _populate_every_table()
    export = coach.export_data()
    del _tables_of(export)["food_log"]
    restored = coach.import_data(export["data"], force=True)
    assert restored["counts"]["food_log"] == 0
    assert coach.export_data()["data"]["tables"]["food_log"] == []


def test_a_restore_refusal_reaches_the_tool_layer_named_and_not_as_a_database_fault():
    from cycling_mcp import server

    _populate_every_table()
    export = coach.export_data()
    _tables_of(export)["ingredients"][0]["name"] = None
    reply = json.loads(server.import_data(data=export["data"], force=True))
    assert reply["ok"] is False
    assert "tables.ingredients[0].name" in reply["error"]
    assert "could not be used" not in reply["error"]
    # A list-valued text cell is the same fault by another road (a binding error).
    _tables_of(export)["ingredients"][0]["name"] = ["Skyr"]
    reply = json.loads(server.import_data(data=export["data"], force=True))
    assert reply["ok"] is False
    assert "tables.ingredients[0].name" in reply["error"]
    assert "could not be used" not in reply["error"]


def test_every_restore_refusal_names_both_remedies():
    """A hand edit changes the digest, so a refusal must not send the reader to
    `expected_digest` without saying it has to be dropped."""
    message = _refused_restore(
        lambda t: t["ftp_history"][0].__setitem__("value_watts", "n/a"), "must be a number"
    )
    assert "re-export" in message
    assert "omit expected_digest" in message


def test_restore_required_columns_match_the_schema():
    """The hand-written maps are what stops the constraint firing mid-transaction;
    deriving them from the migrations here is what keeps a new column (or a new
    index) from silently making them wrong."""
    import sqlite3

    conn = sqlite3.connect(":memory:")
    for _version, statements in store.MIGRATIONS:
        for statement in statements():
            conn.execute(statement)
    for table in coach._EXPORT_TABLES:
        info = conn.execute(f"PRAGMA table_info({table})").fetchall()
        required = {row[1]: row[4] is not None for row in info if row[3] == 1 and row[5] == 0}
        assert required == coach._RESTORE_REQUIRED_COLUMNS[table], table
        primary = [row[1] for row in info if row[5] == 1]
        assert primary == [coach._restore_primary_key(table)], table

        foreign = {
            row[3]: row[2] for row in conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()
        }
        declared = {
            c: parent for c, (parent, _n) in coach._RESTORE_FOREIGN_KEYS.get(table, {}).items()
        }
        assert declared == foreign, table
        for column, (_parent, nullable) in coach._RESTORE_FOREIGN_KEYS.get(table, {}).items():
            assert nullable == (column not in required), (table, column)

        unique = set()
        for index in conn.execute(f"PRAGMA index_list({table})").fetchall():
            if index[2] and index[3] == "c":
                columns = tuple(r[2] for r in conn.execute(f"PRAGMA index_info({index[1]})"))
                unique.add(columns)
        assert unique == set(coach._RESTORE_UNIQUE_KEYS.get(table, ())), table

        # A numeric cell that may not be null must be a required column, or the
        # two checks would disagree about the same cell.
        for column, (_kind, _limits, nullable) in coach._RESTORE_NUMERIC_COLUMNS.get(
            table, {}
        ).items():
            assert nullable == (column not in required), (table, column)


# --- restore validation against the write tools (round 12) ---


def test_a_digit_text_finish_time_restores_exactly_even_past_float_precision():
    """`parse_duration` goes through `float()`, which rounds a digit string above
    2**53: SQLite's own largest integer was refused as one past it."""
    _populate_every_table()
    export = coach.export_data()
    _tables_of(export)["events"][0]["finish_time_s"] = str(2**63 - 1)
    assert coach.import_data(export["data"], force=True)["restored"] is True
    stored = coach.export_data()["data"]["tables"]["events"][0]["finish_time_s"]
    assert stored == 2**63 - 1


def test_a_digit_text_finish_time_past_sqlites_range_is_refused_as_given():
    """Just outside: the refusal names the cell's own text, not a rounded float."""

    def mutate(tables):
        tables["events"][0]["finish_time_s"] = str(2**63)

    _refused_restore(mutate, "tables.events[0].finish_time_s", repr(str(2**63)))


def test_a_restored_row_id_past_sqlites_range_is_refused():
    def mutate(tables):
        tables["ftp_history"][0]["id"] = 2**63

    _refused_restore(mutate, "tables.ftp_history[0].id", "outside SQLite's integer range")


def test_an_explicit_null_in_a_defaulted_not_null_column_is_refused():
    """An absent defaulted cell takes its default; an explicit null is not the
    default and would fail the NOT NULL at INSERT, after the DELETE."""

    def mutate(tables):
        tables["ingredients"][0]["state"] = None

    _refused_restore(mutate, "tables.ingredients[0].state", "must not be null")


def test_a_text_athlete_id_duplicating_a_numeric_one_is_refused_as_a_duplicate():
    """`"1"` and `1` are the same athlete once SQLite stores them."""

    def mutate(tables):
        target = tables["daily_targets"][0]
        tables["daily_targets"].append({**target, "id": 99, "athlete_id": "1"})

    _refused_restore(mutate, "tables.daily_targets")


def test_a_text_finish_time_restores_as_the_seconds_it_names():
    """The read side tolerates `"1:02:03"`; a restore used to refuse the whole
    database over it."""
    _populate_every_table()
    export = coach.export_data()
    _tables_of(export)["events"][0]["finish_time_s"] = "1:02:03"
    assert coach.import_data(export["data"], force=True)["restored"] is True
    stored = coach.export_data()["data"]["tables"]["events"][0]["finish_time_s"]
    assert stored == 3723 and type(stored) is int
    named = {event["name"]: event for event in coach.list_events()["events"]}
    assert named["La Grande"]["finish_time"] == "1:02:03"


def test_a_fractional_second_finish_time_is_refused_naming_the_cell_and_both_remedies():
    message = _refused_restore(
        lambda t: t["events"][0].__setitem__("finish_time_s", "1:02:03.5"),
        "tables.events[0].finish_time_s",
        "not a duration",
    )
    assert "re-export" in message and "omit expected_digest" in message
    # A non-numeric, non-text cell is still a plain type refusal.
    _refused_restore(
        lambda t: t["events"][0].__setitem__("finish_time_s", [3723]),
        "tables.events[0].finish_time_s",
        "must be a number",
    )
    _refused_restore(
        lambda t: t["events"][0].__setitem__("finish_time_s", "1e400"),
        "tables.events[0].finish_time_s",
        "not a duration",
    )


def test_the_restore_ranges_are_the_write_tools_own_objects():
    numeric = coach._RESTORE_NUMERIC_COLUMNS
    assert numeric["daily_targets"]["kcal"][1] is nutrition.TARGET_KCAL_LIMITS
    assert numeric["daily_targets"]["protein_g"][1] is nutrition.TARGET_PROTEIN_G_LIMITS
    assert numeric["daily_targets"]["fiber_g"][1] is nutrition.TARGET_FIBER_G_LIMITS
    assert numeric["weight_history"]["value_kg"][1] is training.WEIGHT_LIMITS_KG
    assert coach.WEIGHT_LIMITS_KG is training.WEIGHT_LIMITS_KG
    assert nutrition.TARGET_KCAL_LIMITS == (500.0, 12000.0)
    assert nutrition.TARGET_PROTEIN_G_LIMITS == (0.0, 500.0)
    assert nutrition.TARGET_FIBER_G_LIMITS == (0.0, 200.0)
    assert training.WEIGHT_LIMITS_KG == (25.0, 300.0)


# --------------------------------------------------------------------------
# defects found in review, each pinned so it cannot come back
# --------------------------------------------------------------------------


def test_a_partial_hr_entry_does_not_shadow_the_thresholds_on_file():
    """log_hr takes any subset, so logging a resting HR alone is normal.

    Resolving the latest *row* rather than the latest value per field let that
    entry erase a threshold recorded months earlier — and every no-power ride
    then stopped being scored, with the reason "no threshold HR is on file".
    """
    coach.log_hr(threshold_hr=170, max_hr=190, effective_date="2026-01-01")
    coach.log_hr(resting_hr=45, effective_date="2026-06-01")

    zones = coach.get_zones("2026-07-01")
    assert zones["threshold_hr"] == 170
    assert zones["hr_zones"], "the zones must survive a later partial entry"
    assert not [gap for gap in coach.get_profile()["gaps"] if gap["field"] == "threshold_hr"]


def test_each_hr_figure_keeps_the_date_it_came_from():
    coach.log_hr(threshold_hr=170, max_hr=190, effective_date="2026-01-01")
    coach.log_hr(resting_hr=45, effective_date="2026-06-01")
    dates = coach.get_profile()["hr"]["effective_dates"]
    assert dates == {
        "threshold_hr": "2026-01-01",
        "max_hr": "2026-01-01",
        "resting_hr": "2026-06-01",
    }


def test_a_newer_threshold_still_wins_and_an_older_date_is_unaffected():
    coach.log_hr(threshold_hr=170, effective_date="2026-01-01")
    coach.log_hr(threshold_hr=175, effective_date="2026-07-01")
    assert coach.get_zones("2026-08-01")["threshold_hr"] == 175
    assert coach.get_zones("2026-02-01")["threshold_hr"] == 170


def test_a_backdated_entry_returns_the_row_it_actually_wrote():
    """Re-reading by date returns a different row than the one just inserted.

    The write then reported someone else's numbers as what it stored — with, in
    the same response, zones computed from the value that was passed in. The
    two halves contradicted each other.
    """
    coach.log_ftp(value_watts=260, effective_date="2026-08-01")
    result = coach.log_ftp(value_watts=200, effective_date="2026-01-01")
    assert result["stored"]["value_watts"] == 200
    assert result["stored"]["effective_date"] == "2026-01-01"
    assert result["is_current"] is False
    assert "still applies from that date onward" in result["note"]


def test_a_backdated_weight_and_hr_also_return_their_own_row():
    coach.log_weight(72.0, "2026-08-01")
    assert coach.log_weight(80.0, "2026-01-01")["stored"]["value_kg"] == 80.0
    coach.log_hr(threshold_hr=170, effective_date="2026-08-01")
    assert (
        coach.log_hr(threshold_hr=160, effective_date="2026-01-01")["stored"]["threshold_hr"] == 160
    )


def test_the_change_line_compares_against_what_this_entry_replaces():
    """Not against the globally latest entry, which may be in the future."""
    coach.log_ftp(value_watts=250, effective_date="2026-01-01")
    coach.log_ftp(value_watts=300, effective_date="2026-09-01")
    result = coach.log_ftp(value_watts=270, effective_date="2026-05-01")
    assert result["change"] == "250 W (2026-01-01) -> 270 W (2026-05-01), +20 W"
    assert result["is_current"] is False


def test_a_block_cut_short_makes_the_session_a_deviation():
    """The watts were right and the interval was abandoned half-way.

    Counting only under/over reported that as prescribed, which is the opposite
    of what happened.
    """
    coach.log_ftp(value_watts=280, effective_date="2026-06-01")
    coach.import_activities([{**RIDE, "activityId": 8001, "duration": 1200.0}])
    spec = {
        "name": "2x10",
        "ftp": 280,
        "blocks": [
            {"type": "steady", "duration": 600, "power_pct": 95, "role": "interval"},
            {"type": "steady", "duration": 600, "power_pct": 95, "role": "interval"},
        ],
    }
    coach.import_activity_laps(
        {
            "lapDTOs": [
                {"duration": 300.0, "averagePower": 266.0},
                {"duration": 600.0, "averagePower": 266.0},
            ]
        },
        garmin_activity_id="8001",
    )
    saved = coach.save_planned_workouts([{"spec": spec, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.link_activity(planned_id, garmin_activity_id="8001")

    report = coach.compliance_report(planned_id)
    assert [block["duration_verdict"] for block in report["blocks"]] == ["short", "on_time"]
    assert [block["verdict"] for block in report["blocks"]] == ["on_target", "on_target"]
    assert report["off_target_blocks"] == 0, "the power was right"
    assert report["off_duration_blocks"] == 1
    assert report["deviating_blocks"] == 1
    assert report["verdict"] == "deviated"


def test_the_laps_come_back_even_when_they_could_not_be_paired():
    """The docstring promises them, and a mismatch is exactly when they matter."""
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities([RIDE])
    coach.import_activity_laps({"lapDTOs": LAPS["lapDTOs"][:6]}, garmin_activity_id="5001")
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.link_activity(planned_id, auto=True)

    report = coach.compliance_report(planned_id)
    assert report["alignment"] == "mismatch"
    assert len(report["laps"]) == 6
    assert report["laps"][0]["avg_power"] == 145.0


def test_a_thinner_re_import_cannot_reclassify_a_ride_as_unknown():
    """`sport` is derived, so it is never null — the null-guard did not cover it.

    A re-import without a type key rewrote a virtual_ride to sport "other",
    and the ride then vanished from every cycling filter and from auto-linking
    while still showing `sub_sport: virtual_ride`.
    """
    coach.import_activities([RIDE])
    result = coach.import_activities([{k: v for k, v in RIDE.items() if k != "activityType"}])
    assert result["unchanged"] == 1
    stored = coach.list_activities()["activities"][0]
    assert (stored["sport"], stored["sub_sport"]) == ("cycling", "virtual_ride")
    assert coach.list_activities(sport="cycling")["count"] == 1


def test_an_activity_with_no_type_at_all_is_stored_with_no_sport():
    """Null, not "other" — the difference is what protects the re-import."""
    result = coach.import_activities([{k: v for k, v in RIDE.items() if k != "activityType"}])
    assert result["inserted"] == 1
    assert "no_sport_type" in result["flags"][0]["flags"]
    assert coach.list_activities()["activities"][0]["sport"] is None


def test_a_restore_of_something_that_is_not_an_export_refuses_rather_than_crashing():
    _populate()
    with pytest.raises(coach.CoachError, match="not a row object"):
        coach.import_data({"tables": {"athlete": ["oops"]}}, force=True)
    assert coach.list_activities()["count"] == 1, "the delete sweep must be rolled back"


# --------------------------------------------------------------------------
# defects found in code review of the pull request, each pinned
# --------------------------------------------------------------------------


def test_totals_do_not_count_an_unscored_ride_as_zero():
    """A null TSS means the ride could not be scored, not that it was easy.

    Folding it to zero made a week with unscored rides read as a light week —
    the same mistake as treating a rest day and an unmeasured ride alike.
    """
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities(
        [
            RIDE,
            {
                "activityId": 5002,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-06 08:00:00",
                "duration": 7200.0,
            },
        ]
    )
    listing = coach.list_activities()
    assert listing["scored"] == 1
    assert listing["unscored"] == 1
    assert "is understated by an unknown amount" in listing["unscored_warning"]
    assert listing["total_tss"] == pytest.approx(64.6, abs=0.05)


def test_a_week_total_says_what_it_is_made_of():
    """planned_tss is always power-based, so actual_tss has to declare itself."""
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.log_hr(threshold_hr=170, effective_date="2026-06-01")
    coach.import_activities(
        [
            RIDE,
            {
                "activityId": 5003,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-06 08:00:00",
                "duration": 3600.0,
                "averageHR": 150,
            },
        ]
    )
    totals = coach.get_week("2026-07-01", "2026-07-12", today="2026-07-20")["totals"]
    assert totals["by_method"] == {"power": 1, "hr": 1}
    assert (
        "not comparable" in totals["mixed_methods_warning"]
        or "different quantities" in (totals["mixed_methods_warning"])
    )
    assert totals["activities_scored"] == 2


def test_a_ride_with_no_power_in_any_lap_is_unverifiable_not_deviated():
    """`no_power` says nothing about whether the target was held.

    Counting it as a deviation made an HR-only ride, ridden for exactly the
    right durations, come back as a failed session.
    """
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities(
        [{**RIDE, "activityId": 6001, "avgPower": None, "normPower": None, "duration": 1200.0}]
    )
    spec = {
        "name": "2x10",
        "ftp": 266,
        "blocks": [
            {"type": "steady", "duration": 600, "power_pct": 90, "role": "interval"},
            {"type": "steady", "duration": 600, "power_pct": 90, "role": "interval"},
        ],
    }
    coach.import_activity_laps(
        {"lapDTOs": [{"duration": 600.0, "averageHR": 150}, {"duration": 600.0, "averageHR": 152}]},
        garmin_activity_id="6001",
    )
    saved = coach.save_planned_workouts([{"spec": spec, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.link_activity(planned_id, garmin_activity_id="6001")

    report = coach.compliance_report(planned_id)
    assert report["unverifiable_blocks"] == 2
    assert report["deviating_blocks"] == 0
    assert report["verdict"] == "unverifiable"


def test_a_ride_linked_to_a_plan_outside_the_window_is_not_unplanned():
    """A Sunday session ridden Monday, linked, then read in the Monday week.

    The link lives on the planned workout, so looking only at plans scheduled
    inside the window reported the ride as unplanned with the link sitting in
    the database the whole time.
    """
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities([RIDE])  # 2026-07-05
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-04"}])
    coach.link_activity(saved["planned_workouts"][0]["id"], garmin_activity_id="5001")

    week = coach.get_week("2026-07-05", "2026-07-11", today="2026-07-20")
    assert week["deviations"]["ridden_not_planned"] == []


def test_a_race_linked_to_an_event_outside_the_window_is_not_unplanned():
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities([RIDE])
    event = coach.add_event("Club 100", "2026-07-04", priority="B")["stored"]
    coach.record_race_result(event["id"], garmin_activity_id="5001", force=True)

    week = coach.get_week("2026-07-05", "2026-07-11", today="2026-07-20")
    assert week["deviations"]["ridden_not_planned"] == []


def test_a_ride_with_an_unknown_sport_can_still_be_auto_linked():
    """NULL sport means Garmin sent no type, not that it was not a bike.

    Excluding it reported "no cycling activity stored on that date" for a ride
    sitting in the log on exactly that date.
    """
    coach.import_activities([{k: v for k, v in RIDE.items() if k != "activityType"}])
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    result = coach.link_activity(saved["planned_workouts"][0]["id"], auto=True)
    assert result["linked"] is True
    assert result["activity"]["sport"] is None


def test_a_sport_filter_reports_the_unknown_rides_it_hid():
    coach.import_activities([{k: v for k, v in RIDE.items() if k != "activityType"}])
    listing = coach.list_activities(sport="cycling")
    assert listing["count"] == 0
    assert listing["excluded_unknown_sport"] == 1
    assert "carries no sport" in listing["excluded_unknown_sport_note"]


def test_a_debrief_added_later_does_not_resurrect_an_abandoned_race():
    """Filing a debrief months on must not rewrite a DNF into a finish."""
    event = coach.add_event("Club 100", "2026-07-04", priority="B")["stored"]
    coach.update_event(event["id"], status="abandoned")
    result = coach.record_race_result(event["id"], debrief="cracked at km 90")
    assert result["stored"]["status"] == "abandoned"
    assert result["stored"]["debrief"] == "cracked at km 90"
    assert "stays abandoned" in result["status_unchanged"]


def test_a_result_on_an_upcoming_event_still_completes_it():
    event = coach.add_event("Club 100", "2026-07-04", priority="B")["stored"]
    result = coach.record_race_result(event["id"], finish_time="3:00:00")
    assert result["stored"]["status"] == "completed"


def test_an_explicit_status_still_wins():
    event = coach.add_event("Club 100", "2026-07-04", priority="B")["stored"]
    coach.update_event(event["id"], status="abandoned")
    result = coach.record_race_result(event["id"], status="completed")
    assert result["stored"]["status"] == "completed"


def test_a_future_dated_ftp_does_not_make_this_week_stale():
    """log_ftp has no future-date guard, and a scheduled test result or a typo
    made every correctly-written session this week report stale_ftp against a
    number not yet in force."""
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.log_ftp(value_watts=300, effective_date="2026-12-01")
    coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-08-05"}])
    week = coach.get_week("2026-08-01", "2026-08-10", today="2026-08-02")
    assert "stale_ftp" not in week["planned_workouts"][0]


def test_a_genuinely_stale_spec_is_still_flagged():
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-08-05"}])
    coach.log_ftp(value_watts=290, effective_date="2026-08-01")
    week = coach.get_week("2026-08-01", "2026-08-10", today="2026-08-02")
    assert "written against 266 W" in week["planned_workouts"][0]["stale_ftp"]


def test_an_empty_activity_id_filter_selects_nothing():
    """Falsy-checking the list dropped the clause and scored the whole history —
    a plausible wrong number, which is worse than an empty one."""
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities([RIDE])
    result = coach.compute_load(activity_ids=[])
    assert result["count"] == 0
    assert result["total_tss"] == 0.0
    assert "empty list" in result["note"]


def test_a_populated_activity_id_filter_still_works():
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities([RIDE])
    stored = coach.list_activities()["activities"][0]
    assert coach.compute_load(activity_ids=[stored["id"]])["count"] == 1


def test_an_estimated_threshold_hr_stays_an_open_gap():
    """resolve_hr substitutes 92% of max HR, so testing the resolved dict closed
    the gap the moment a max HR existed — the athlete was never asked for a
    measured LTHR, and every hrTSS stayed pinned to the estimate."""
    coach.log_hr(max_hr=190, effective_date="2026-06-01")
    gaps = {gap["field"]: gap for gap in coach.get_profile()["gaps"]}
    assert "threshold_hr" in gaps
    assert "estimated at 175 bpm" in gaps["threshold_hr"]["matters_for"]


def test_a_measured_threshold_closes_the_gap():
    coach.log_hr(threshold_hr=170, max_hr=190, effective_date="2026-06-01")
    assert "threshold_hr" not in {gap["field"] for gap in coach.get_profile()["gaps"]}


def test_the_truncated_flag_is_not_true_for_an_exact_fit():
    coach.import_activities([RIDE])
    assert coach.list_activities(limit=1)["truncated"] is False
    coach.import_activities([{**RIDE, "activityId": 5009, "startTimeLocal": "2026-07-06 08:00:00"}])
    assert coach.list_activities(limit=1)["truncated"] is True


# --------------------------------------------------------------------------
# the shared machinery, pinned so a future split re-introduces the drift
# --------------------------------------------------------------------------


def test_a_plan_and_a_ride_are_scored_by_the_same_formula():
    """compliance_report sets these two numbers side by side.

    Two copies of the TSS formula would make that comparison a report on the
    arithmetic rather than on the session, and the drift would be invisible.
    """
    from cycling_mcp.metrics import compute_metrics
    from cycling_mcp.spec import load_spec
    from cycling_mcp.training import power_tss

    spec = {
        "name": "One hour at threshold",
        "ftp": 250,
        "blocks": [{"type": "steady", "duration": 3600, "power_pct": 100}],
    }
    planned = compute_metrics(load_spec(spec)).tss
    ridden = power_tss(3600, 250, 250)
    assert planned == pytest.approx(ridden)
    assert planned == pytest.approx(100.0)


def test_the_ftp_plausibility_band_is_one_set_of_numbers():
    """It was 50-600 in the validator and 40-700/80-500 in the store, so a
    550 W FTP was queried when stored and accepted when rendered.

    Asserted on behaviour rather than on a constant, so aliasing the numbers
    under a second name does not make this pass again.
    """
    from cycling_mcp.spec import FTP_PLAUSIBLE_W, FTP_USUAL_W, validate_spec

    just_inside = FTP_USUAL_W[1]
    just_outside = FTP_USUAL_W[1] + 50
    for value, expect_warning in ((just_inside, False), (just_outside, True)):
        _, errors, warnings = validate_spec(
            {
                "name": "x",
                "ftp": value,
                "blocks": [{"type": "steady", "duration": 600, "power_pct": 60}],
            }
        )
        assert errors == []
        assert bool([w for w in warnings if "unusual" in w]) is expect_warning
        stored = coach.log_ftp(value_watts=value, effective_date="2026-01-01")
        assert bool(stored["warnings"]) is expect_warning

    with pytest.raises(coach.CoachError, match="Check the units"):
        coach.log_ftp(value_watts=FTP_PLAUSIBLE_W[1] + 100)


def test_the_store_refuses_what_the_renderer_merely_warns_about():
    """The two layers act differently on the same band, on purpose."""
    from cycling_mcp.spec import validate_spec

    _, errors, warnings = validate_spec(
        {"name": "x", "ftp": 550, "blocks": [{"type": "steady", "duration": 600, "power_pct": 60}]}
    )
    assert errors == []
    assert any("unusual" in warning for warning in warnings)

    result = coach.log_ftp(value_watts=550)
    assert result["stored"]["value_watts"] == 550
    assert any("unusual" in warning for warning in result["warnings"])
    with pytest.raises(coach.CoachError, match="Check the units"):
        coach.log_ftp(value_watts=900)


def test_history_is_read_once_and_resolved_in_memory():
    """Scoring a season used to issue up to eight lookups per ride, for the
    same handful of rows every time."""
    import sqlite3

    coach.log_ftp(value_watts=266, effective_date="2026-01-01")
    coach.log_hr(threshold_hr=170, max_hr=190, effective_date="2026-01-01")
    coach.import_activities(
        [
            {
                "activityId": 20000 + index,
                "activityType": {"typeKey": "virtual_ride"},
                "startTimeLocal": f"2026-03-{1 + index:02d} 08:00:00",
                "duration": 3600.0,
                "normPower": 200.0,
            }
            for index in range(20)
        ]
    )

    counted = {"n": 0}

    class Counting(sqlite3.Connection):
        def execute(self, *args, **kwargs):
            counted["n"] += 1
            return super().execute(*args, **kwargs)

    real = sqlite3.connect
    try:
        sqlite3.connect = lambda *a, **k: real(
            *a, factory=Counting, **{key: value for key, value in k.items() if key != "factory"}
        )
        coach.get_form("2026-03-01", "2026-03-31")
        queries = counted["n"]
    finally:
        sqlite3.connect = real

    # A fixed handful: the migration check, the three history tables, and one
    # pass over the activities. It must not scale with the number of rides.
    assert queries < 20, f"{queries} queries for 20 activities — the history is not being reused"


def test_a_backdated_weight_says_it_is_not_current():
    """Only log_ftp used to say so; the same defect wore different units in the
    other two loggers."""
    coach.log_ftp(value_watts=266, effective_date="2026-01-01")
    coach.log_weight(72.0, "2026-08-01")
    result = coach.log_weight(80.0, "2026-01-01")
    assert result["is_current"] is False
    assert "72 kg (2026-08-01) still applies" in result["note"]
    assert result["watts_per_kg_as_of"] == "2026-01-01"


def test_a_backdated_threshold_hr_says_which_field_was_superseded():
    coach.log_hr(threshold_hr=175, effective_date="2026-08-01")
    result = coach.log_hr(threshold_hr=160, effective_date="2026-01-01")
    assert result["is_current"] is False
    assert "threshold_hr" in result["note"]


def test_a_backdated_resting_hr_supersedes_nothing_about_the_threshold():
    """Per field, because a later threshold entry says nothing about resting HR."""
    coach.log_hr(threshold_hr=175, effective_date="2026-08-01")
    result = coach.log_hr(resting_hr=45, effective_date="2026-01-01")
    assert result["is_current"] is True


def test_import_flags_are_stored_not_only_reported():
    """A caveat that exists only in the response to the import call is a caveat
    nobody has by the time the week is read."""
    coach.import_activities([{k: v for k, v in RIDE.items() if k != "startTimeLocal"}])
    stored = coach.list_activities()["activities"][0]
    assert "local_date_from_utc" in stored["flags"]


def test_a_clean_import_stores_an_empty_flag_list():
    coach.import_activities([RIDE])
    assert coach.list_activities()["activities"][0]["flags"] == []


def test_flags_survive_a_re_import():
    coach.import_activities([{k: v for k, v in RIDE.items() if k != "startTimeLocal"}])
    coach.import_activities([{k: v for k, v in RIDE.items() if k != "startTimeLocal"}])
    assert "local_date_from_utc" in coach.list_activities()["activities"][0]["flags"]


def test_a_thinner_re_import_does_not_stamp_a_no_power_flag_on_a_powered_ride():
    """Flags describe the stored row, not the payload that arrived.

    Deriving them from the payload would stamp `no_normalized_power` on a ride
    whose NP is sitting in the database from an earlier detailed fetch — the
    same mistake the null-preserving merge exists to prevent, one column over.
    """
    coach.import_activities([RIDE])
    summary = {k: v for k, v in RIDE.items() if k not in ("normPower", "avgPower")}
    result = coach.import_activities([summary])
    assert result["unchanged"] == 1
    stored = coach.list_activities()["activities"][0]
    assert stored["flags"] == []
    assert stored["normalized_power"] == 198.0


def test_a_flag_clears_when_the_detail_fetch_fills_the_gap():
    """The reverse: import the summary first, then the detailed ride."""
    coach.import_activities([{k: v for k, v in RIDE.items() if k != "normPower"}])
    assert "no_normalized_power" in coach.list_activities()["activities"][0]["flags"]
    coach.import_activities([RIDE])
    assert coach.list_activities()["activities"][0]["flags"] == []


# --------------------------------------------------------------------------
# a re-sync carrying Garmin's placeholder zeros must not overwrite a real
# measurement — the write-time fold, not only the display-time guard
# --------------------------------------------------------------------------

_ZERO_SYNC_ID = "7301"


def _rich_ride(**overrides):
    return {
        "activityId": _ZERO_SYNC_ID,
        "activityType": {"typeKey": "road_biking"},
        "startTimeLocal": "2026-07-05 08:00:00",
        "startTimeGMT": "2026-07-05 06:00:00",
        "duration": 3600,
        "normPower": 230,
        "avgPower": 210,
        "averageHR": 150,
        **overrides,
    }


def test_a_zero_filled_re_sync_does_not_erase_a_rides_measurements():
    """Garmin's thin summaries and manual entries carry `duration: 0` for a
    channel they did not record — not a real reading of zero. Without the
    write-time fold, the null-preserving merge treats that 0 as a value and a
    re-sync with a thinner payload overwrites a richer one Garmin already
    sent."""
    coach.log_ftp(value_watts=250, effective_date="2026-06-01")
    coach.import_activities([_rich_ride()])
    before = coach.compute_load()["activities"][0]
    assert before["tss"] == pytest.approx(84.6, abs=0.05)
    assert before["method"] == "power"

    result = coach.import_activities([_rich_ride(duration=0, normPower=0, avgPower=0, averageHR=0)])
    assert result["unchanged"] == 1
    assert result["updated"] == 0

    after = coach.compute_load()["activities"][0]
    assert after["tss"] == before["tss"]
    assert after["method"] == "power"

    stored = coach.list_activities()["activities"][0]
    assert stored["normalized_power"] == 230.0
    assert stored["avg_hr"] == 150


def test_a_zero_calories_re_sync_keeps_the_measured_figure():
    """`calories` is in the placeholder fold: its only computing reader already
    reads a stored 0 as "no figure", so a 0 re-sync could only erase a real
    measurement."""
    coach.import_activities([_rich_ride(calories=820)])
    result = coach.import_activities([_rich_ride(calories=0)])
    assert result["unchanged"] == 1
    assert result["updated"] == 0
    assert coach.list_activities()["activities"][0]["calories"] == 820.0


def test_a_calories_of_one_still_overwrites():
    """Just outside the guard: 1 is a measurement, not a placeholder."""
    coach.import_activities([_rich_ride(calories=820)])
    result = coach.import_activities([_rich_ride(calories=1)])
    assert result["updated"] == 1
    assert result["activities"]["updated"][0]["changed_fields"] == ["calories"]
    assert coach.list_activities()["activities"][0]["calories"] == 1.0


def test_guarded_field_sets_agree():
    """The write-time fold and both read-side guards come from one list."""
    from cycling_mcp import garmin_import

    assert set(coach._ACTIVITY_GUARDED_FIELDS) == set(garmin_import.PLACEHOLDER_ZERO_FIELDS)
    assert set(coach._LAP_GUARDED_FIELDS) == set(training.PLACEHOLDER_ZERO_FIELDS) - {"calories"}


def test_annotate_activity_can_clear_a_bogus_normalized_power():
    """The fold and the null-preserving merge mean a spurious stored NP can
    only be replaced by a later positive payload; `clear` is the deliberate
    exception, so TSS falls back to average power."""
    coach.log_ftp(value_watts=250, effective_date="2026-06-01")
    coach.import_activities([_rich_ride(normPower=450)])
    result = coach.annotate_activity(garmin_activity_id=_ZERO_SYNC_ID, clear=["normalized_power"])
    assert result["cleared_fields"] == ["normalized_power"]
    assert result["stored"]["normalized_power"] is None

    row = coach.compute_load()["activities"][0]
    assert row["method"] == "power_avg"
    assert row["tss"] == pytest.approx(1.0 * (210 / 250) ** 2 * 100, abs=0.1)
    assert "no_normalized_power" in coach.list_activities()["activities"][0]["flags"]


@pytest.mark.parametrize("field", ["avg_power", "max_power", "avg_hr", "max_hr", "calories"])
def test_annotate_activity_clears_each_measured_channel(field):
    coach.import_activities(
        [_rich_ride(maxPower=700, maxHR=180, avgPower=210, averageHR=150, calories=820)]
    )
    assert coach.list_activities()["activities"][0][field] is not None
    result = coach.annotate_activity(garmin_activity_id=_ZERO_SYNC_ID, clear=[field])
    assert result["stored"][field] is None


@pytest.mark.parametrize("field", ["duration_s", "local_date"])
def test_annotate_activity_refuses_to_clear_a_field_it_does_not_own(field):
    """The identity fields are not the athlete's to erase; `calories` left this
    list when it became a clearable measured channel."""
    coach.import_activities([_rich_ride(calories=820)])
    with pytest.raises(coach.CoachError, match=f"cannot clear '{field}'"):
        coach.annotate_activity(garmin_activity_id=_ZERO_SYNC_ID, clear=[field])


def test_a_cleared_measurement_is_restored_by_a_later_positive_re_sync():
    """A clear holds until the platform next sends a *different* positive value
    for that channel — the same value is remembered and ignored (see the durable
    clear tests below); a new measurement replaces it as usual."""
    coach.import_activities([_rich_ride(normPower=450)])
    coach.annotate_activity(garmin_activity_id=_ZERO_SYNC_ID, clear=["normalized_power"])
    coach.import_activities([_rich_ride(normPower=240)])
    assert coach.list_activities()["activities"][0]["normalized_power"] == 240.0


def _raw_cleared_cell():
    import sqlite3

    conn = sqlite3.connect(store.db_path())
    try:
        return conn.execute("SELECT cleared_channels_json FROM activities").fetchone()[0]
    finally:
        conn.close()


def _listed_activity():
    return coach.list_activities()["activities"][0]


def test_a_cleared_channel_survives_a_re_sync_of_the_same_value():
    """Garmin keeps the bogus figure and the coaching skill re-imports the last
    week every session, so a clear that the identical payload undoes is not a
    clear at all."""
    coach.import_activities([_rich_ride(normPower=198)])
    cleared = coach.annotate_activity(garmin_activity_id=_ZERO_SYNC_ID, clear=["normalized_power"])
    assert cleared["stored"]["normalized_power"] is None
    assert cleared["cleared_measurements"] == {"normalized_power": 198.0}
    note = cleared["durable_clear_note"]
    assert "same value is ignored" in note
    assert "different positive value replaces" in note

    responses = [cleared]
    for _ in range(2):
        again = coach.import_activities([_rich_ride(normPower=198)])
        responses.append(again)
        assert again["unchanged"] == 1
        assert again["updated"] == 0
        assert _listed_activity()["normalized_power"] is None
    listing = coach.list_activities()
    responses.append(listing)
    assert all("cleared_channels_json" not in json.dumps(r) for r in responses)


def test_a_different_positive_value_replaces_a_cleared_channel_and_forgets_the_clear():
    """Just outside the record: 240 is not the value that was cleared."""
    coach.import_activities([_rich_ride(normPower=198)])
    coach.annotate_activity(garmin_activity_id=_ZERO_SYNC_ID, clear=["normalized_power"])
    result = coach.import_activities([_rich_ride(normPower=240)])
    assert result["updated"] == 1
    assert result["activities"]["updated"][0]["changed_fields"] == ["normalized_power"]
    assert "cleared_channels_json" not in json.dumps(result)
    assert _listed_activity()["normalized_power"] == 240.0
    assert _raw_cleared_cell() is None
    # The record is gone, so the old value is a fresh measurement again.
    coach.import_activities([_rich_ride(normPower=198)])
    assert _listed_activity()["normalized_power"] == 198.0


def test_a_zero_re_sync_never_lowers_a_cleared_or_stored_channel():
    coach.import_activities([_rich_ride(normPower=198)])
    coach.annotate_activity(garmin_activity_id=_ZERO_SYNC_ID, clear=["normalized_power"])
    result = coach.import_activities([_rich_ride(normPower=0)])
    assert result["unchanged"] == 1
    assert _listed_activity()["normalized_power"] is None
    # What the annotate_activity description claims, and no more: a positive
    # re-sync DOES lower a stored measurement.
    coach.import_activities([_rich_ride(normPower=240)])
    assert _listed_activity()["normalized_power"] == 240.0
    coach.import_activities([_rich_ride(normPower=0)])
    assert _listed_activity()["normalized_power"] == 240.0
    coach.import_activities([_rich_ride(normPower=150)])
    assert _listed_activity()["normalized_power"] == 150.0


def test_clearing_an_already_null_channel_records_nothing():
    coach.import_activities([_rich_ride(normPower=0)])
    result = coach.annotate_activity(garmin_activity_id=_ZERO_SYNC_ID, clear=["normalized_power"])
    assert result["cleared_fields"] == ["normalized_power"]
    assert "cleared_measurements" not in result
    assert "durable_clear_note" not in result
    assert _raw_cleared_cell() is None
    coach.import_activities([_rich_ride(normPower=198)])
    assert _listed_activity()["normalized_power"] == 198.0


def test_clearing_a_text_field_records_no_channel():
    coach.import_activities([_rich_ride()])
    coach.annotate_activity(garmin_activity_id=_ZERO_SYNC_ID, note="legs")
    result = coach.annotate_activity(garmin_activity_id=_ZERO_SYNC_ID, clear=["note"])
    assert "cleared_measurements" not in result
    assert _raw_cleared_cell() is None


def test_two_cleared_channels_are_remembered_independently():
    coach.import_activities([_rich_ride(normPower=198, averageHR=150)])
    coach.annotate_activity(garmin_activity_id=_ZERO_SYNC_ID, clear=["normalized_power"])
    second = coach.annotate_activity(garmin_activity_id=_ZERO_SYNC_ID, clear=["avg_hr"])
    assert second["cleared_measurements"] == {"avg_hr": 150.0}
    assert json.loads(_raw_cleared_cell()) == {"avg_hr": 150.0, "normalized_power": 198.0}

    result = coach.import_activities([_rich_ride(normPower=198, averageHR=141)])
    assert result["updated"] == 1
    assert result["activities"]["updated"][0]["changed_fields"] == ["avg_hr"]
    stored = _listed_activity()
    assert stored["avg_hr"] == 141
    assert stored["normalized_power"] is None
    assert json.loads(_raw_cleared_cell()) == {"normalized_power": 198.0}


def test_a_durable_clear_survives_export_and_restore():
    coach.import_activities([_rich_ride(normPower=198)])
    coach.annotate_activity(garmin_activity_id=_ZERO_SYNC_ID, clear=["normalized_power"])
    export = coach.export_data()
    restored = coach.import_data(export["data"], force=True, expected_digest=export["digest"])
    assert restored["restored"] is True
    assert coach.export_data()["digest"] == export["digest"]
    result = coach.import_activities([_rich_ride(normPower=198)])
    assert result["unchanged"] == 1
    assert _listed_activity()["normalized_power"] is None


def test_a_malformed_cleared_channels_cell_is_tolerated_as_no_record():
    """One unreadable bookkeeping cell must not refuse a whole weekly sync."""
    import sqlite3

    coach.import_activities([_rich_ride(normPower=198)])
    coach.annotate_activity(garmin_activity_id=_ZERO_SYNC_ID, clear=["normalized_power"])
    conn = sqlite3.connect(store.db_path())
    conn.execute("UPDATE activities SET cleared_channels_json = '[bad'")
    conn.commit()
    conn.close()

    annotated = coach.annotate_activity(garmin_activity_id=_ZERO_SYNC_ID, rpe=5)
    assert annotated["stored"]["rpe"] == 5

    result = coach.import_activities([_rich_ride(normPower=198)])
    assert result["updated"] == 1
    assert _listed_activity()["normalized_power"] == 198.0
    entry = result["activities"]["updated"][0]
    assert "unreadable" in entry["cleared_channels_note"]
    assert result["unreadable_cleared_records"][0]["garmin_activity_id"] == _ZERO_SYNC_ID
    assert "cleared_channels_json" not in json.dumps(result)


def test_an_unreadable_cleared_record_on_an_unchanged_ride_is_still_reported():
    import sqlite3

    coach.import_activities([_rich_ride(normPower=198)])
    conn = sqlite3.connect(store.db_path())
    conn.execute("UPDATE activities SET cleared_channels_json = '[bad'")
    conn.commit()
    conn.close()
    result = coach.import_activities([_rich_ride(normPower=198)])
    assert result["unchanged"] == 1
    assert result["unreadable_cleared_records"][0]["garmin_activity_id"] == _ZERO_SYNC_ID


@pytest.mark.parametrize("cell", ["[1]", '"x"', '{"normalized_power": "a"}', "null"])
def test_a_cleared_record_of_the_wrong_shape_is_tolerated_too(cell):
    import sqlite3

    coach.import_activities([_rich_ride(normPower=198)])
    conn = sqlite3.connect(store.db_path())
    conn.execute(
        "UPDATE activities SET normalized_power = NULL, cleared_channels_json = ?", (cell,)
    )
    conn.commit()
    conn.close()
    result = coach.import_activities([_rich_ride(normPower=198)])
    assert result["seen"] == 1
    assert _listed_activity()["normalized_power"] == 198.0


def test_a_first_import_of_zeros_stores_null_and_flags_it():
    result = coach.import_activities([_rich_ride(duration=0, normPower=0, avgPower=0)])
    entry = result["activities"]["inserted"][0]
    assert entry["duration_s"] is None
    assert entry["avg_power"] is None
    assert entry["normalized_power"] is None
    assert "no_duration" in entry["flags"]
    assert "no_power" in entry["flags"]


# --------------------------------------------------------------------------
# review round 2 — several of these are regressions from the round 1 fixes
# --------------------------------------------------------------------------


def test_a_bare_race_result_on_a_settled_event_changes_nothing_and_says_so():
    """Reachable only after status stopped defaulting to "completed".

    With nothing to update, the UPDATE built as "SET , updated_at = ?" and
    SQLite refused it — which `_coach` then reported as database corruption.
    """
    event = coach.add_event("Club 100", "2026-07-04", priority="B")["stored"]
    coach.update_event(event["id"], status="abandoned")
    result = coach.record_race_result(event["id"])
    assert result["updated_fields"] == []
    assert result["stored"]["status"] == "abandoned"
    assert "stays abandoned" in result["status_unchanged"]


def test_a_thin_re_import_cannot_move_a_ride_to_the_utc_day():
    """A 22:00 UTC-5 ride is the next day in UTC.

    `local_date` was merged as an ordinary field, so a payload with no
    `startTimeLocal` brought a UTC-derived date that overrode the stored one —
    while `start_time_local` still said otherwise and no flag was raised,
    because the flag reads the start times. The week then showed a missed
    session and an unplanned ride on consecutive days.
    """
    evening = {
        "activityId": 900,
        "activityType": {"typeKey": "virtual_ride"},
        "startTimeLocal": "2026-07-07 22:00:00",
        "startTimeGMT": "2026-07-08 03:00:00",
        "duration": 3600.0,
        "normPower": 200.0,
    }
    coach.import_activities([evening])
    result = coach.import_activities([{k: v for k, v in evening.items() if k != "startTimeLocal"}])
    assert result["unchanged"] == 1, "nothing about the ride actually changed"
    stored = coach.list_activities()["activities"][0]
    assert stored["local_date"] == "2026-07-07"
    assert stored["start_time_local"] == "2026-07-07T22:00:00"
    assert stored["flags"] == []


def test_a_corrected_start_time_does_move_the_date():
    """The date is derived, so a genuinely corrected start time still moves it."""
    coach.import_activities([{**RIDE, "startTimeLocal": "2026-07-05 07:00:00"}])
    coach.import_activities([{**RIDE, "startTimeLocal": "2026-07-06 07:00:00"}])
    assert coach.list_activities()["activities"][0]["local_date"] == "2026-07-06"


def _hr_only_session(activity_id, laps, blocks, date="2026-07-01"):
    coach.log_ftp(value_watts=266, effective_date="2026-01-01")
    coach.import_activities(
        [
            {
                "activityId": activity_id,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": f"{date} 08:00:00",
                "duration": float(sum(lap["duration"] for lap in laps)),
                "averageHR": 150,
            }
        ]
    )
    coach.import_activity_laps({"lapDTOs": laps}, garmin_activity_id=str(activity_id))
    spec = {"name": "S", "ftp": 266, "blocks": blocks}
    planned_id = coach.save_planned_workouts([{"spec": spec, "scheduled_date": date}])[
        "planned_workouts"
    ][0]["id"]
    coach.link_activity(planned_id, garmin_activity_id=str(activity_id))
    return coach.compliance_report(planned_id)


INTERVALS = [{"type": "steady", "duration": 600, "power_pct": 90, "role": "interval"}] * 3


def test_one_clean_block_does_not_certify_the_untestable_ones():
    """A warmup with power in front of three no-power intervals used to return
    `as_prescribed`, asserting the intervals had been held."""
    report = _hr_only_session(
        6100,
        [{"duration": 600.0, "averagePower": 146.0}] + [{"duration": 600.0, "averageHR": 150}] * 3,
        [{"type": "steady", "duration": 600, "power_pct": 55, "role": "warmup"}, *INTERVALS],
    )
    assert report["unverifiable_blocks"] == 3
    assert report["verdict"] == "unverifiable"


def test_a_free_block_does_not_make_unverifiable_unreachable():
    """`no_target` used to count as evidence of compliance, so any plan with a
    free block could never report `unverifiable`."""
    report = _hr_only_session(
        6101,
        [{"duration": 600.0, "averageHR": 140}] + [{"duration": 600.0, "averageHR": 150}] * 3,
        [{"type": "free", "duration": 600, "role": "warmup"}, *INTERVALS],
        date="2026-07-02",
    )
    assert report["verdict"] == "unverifiable"


def test_a_no_power_block_cut_in_half_is_still_a_deviation():
    """Duration is verifiable without a power meter, and the promotion used to
    apply only over an already-clean verdict — so an HR-only ride abandoned
    block by block reported nothing wrong at all."""
    report = _hr_only_session(
        6102,
        [{"duration": 300.0, "averageHR": 150}] * 3,
        list(INTERVALS),
        date="2026-07-03",
    )
    assert report["off_target_blocks"] == 0, "no power was recorded, so none was wrong"
    assert report["off_duration_blocks"] == 3
    assert report["deviating_blocks"] == 3
    assert report["verdict"] == "deviated"


def test_linking_does_not_resurrect_a_skipped_session():
    """The coach withdrew it; a matching ride is evidence about the ride, not a
    reversal of that decision."""
    coach.import_activities([RIDE])
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.update_planned_workout(planned_id, status="skipped")

    result = coach.link_activity(planned_id, garmin_activity_id="5001")
    assert result["linked"] is True
    assert result["planned_workout"]["status"] == "skipped"
    assert result["planned_workout"]["linked_activity_id"] is not None
    assert "stays skipped" in result["status_unchanged"]


def test_linking_a_planned_session_still_completes_it():
    coach.import_activities([RIDE])
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    result = coach.link_activity(saved["planned_workouts"][0]["id"], auto=True)
    assert result["planned_workout"]["status"] == "completed"
    assert "status_unchanged" not in result


def test_compute_load_reports_the_unknown_sport_rides_a_filter_hid():
    """The NULL-sport fix landed in two of the three queries."""
    coach.log_ftp(value_watts=266, effective_date="2026-01-01")
    coach.import_activities(
        [RIDE, {k: v for k, v in RIDE.items() if k != "activityType"} | {"activityId": 5100}]
    )
    filtered = coach.compute_load(sport="cycling")
    assert filtered["count"] == 1
    assert filtered["excluded_unknown_sport"] == 1
    assert "drop the sport filter" in filtered["excluded_unknown_sport_note"]


def test_a_planned_session_that_cannot_be_scored_is_counted_not_ignored():
    """One corrupt spec used to fold to zero, so the week read as over-performed."""
    import sqlite3

    coach.log_ftp(value_watts=266, effective_date="2026-01-01")
    saved = coach.save_planned_workouts(
        [
            {"spec": SPEC, "scheduled_date": "2026-07-05"},
            {"spec": SPEC, "scheduled_date": "2026-07-06"},
        ]
    )
    broken_id = saved["planned_workouts"][1]["id"]
    conn = sqlite3.connect(store.db_path())
    conn.execute(
        "UPDATE planned_workouts SET spec_json = ? WHERE id = ?", ('{"name": "corrupt"}', broken_id)
    )
    conn.commit()
    conn.close()

    totals = coach.get_week("2026-07-01", "2026-07-10", today="2026-07-20")["totals"]
    assert totals["planned_sessions"] == 2
    assert totals["planned_sessions_scored"] == 1
    assert totals["planned_sessions_unscored"] == 1
    assert str(broken_id) in totals["planned_unscored_warning"]


def test_a_backdated_hr_entry_keeps_both_notes():
    """The estimation note used to overwrite the backdating one, so zones came
    back with no statement that they are not the ones in force."""
    coach.log_hr(max_hr=190, effective_date="2026-08-01")
    result = coach.log_hr(max_hr=192, effective_date="2026-01-01")
    assert result["is_current"] is False
    assert "backdated" in result["note"]
    assert "92%" in result["estimation_note"]


def test_the_empty_selection_has_the_same_shape_as_a_real_one():
    coach.log_ftp(value_watts=266, effective_date="2026-01-01")
    coach.import_activities([RIDE])
    full = coach.compute_load()
    empty = coach.compute_load(activity_ids=[])
    assert set(full) - set(empty) == set(), (
        f"missing from the empty result: {set(full) - set(empty)}"
    )
    assert empty["scored"] == 0 and empty["total_tss"] == 0.0


def test_a_candidate_with_no_duration_does_not_rank_as_a_perfect_match():
    """`abs(None or 0)` sorted an unknown duration ahead of a near-exact one."""
    coach.import_activities(
        [
            {
                "activityId": 5200,
                "activityType": {"typeKey": "virtual_ride"},
                "startTimeLocal": "2026-07-05 08:00:00",
                "duration": 3700.0,
            },
            {
                "activityId": 5201,
                "activityType": {"typeKey": "virtual_ride"},
                "startTimeLocal": "2026-07-05 09:00:00",
            },
        ]
    )
    spec = {
        "name": "S",
        "ftp": 266,
        "blocks": [{"type": "steady", "duration": 3600, "power_pct": 65}],
    }
    saved = coach.save_planned_workouts([{"spec": spec, "scheduled_date": "2026-07-05"}])
    result = coach.link_activity(saved["planned_workouts"][0]["id"], auto=True)
    assert result["linked"] is False, "two candidates is ambiguous"
    assert [c["garmin_activity_id"] for c in result["candidates"]] == ["5200", "5201"]


# --------------------------------------------------------------------------
# review round 3 — mostly siblings of the round 2 fixes, in the functions the
# fix did not reach
# --------------------------------------------------------------------------


def test_the_activity_select_covers_everything_an_import_writes():
    """The re-import lookup merges the payload over this row *and* projects it
    through `_ACTIVITY_OUT_FIELDS`, and `_project` fills a column it cannot see
    with None. A narrower select is a null wearing the shape of a real value."""
    assert set(coach._IMPORT_FIELDS) <= set(coach._ACTIVITY_OUT_FIELDS)


THIN_RIDE = {
    "activityId": 7001,
    "activityName": "Zwift with the club",
    "activityType": {"typeKey": "virtual_ride"},
    "startTimeLocal": "2026-07-05 07:00:00",
    "startTimeGMT": "2026-07-05 05:00:00",
    "duration": 3600.0,
    "averageHR": 148,
}


def test_an_unchanged_re_import_names_the_ride_it_left_alone():
    """The named-column lookup dropped `garmin_activity_id`, so an idempotent
    weekly re-sync answered `unchanged: [null]` and anchored every data-quality
    flag to no identifiable activity."""
    coach.import_activities([THIN_RIDE])
    again = coach.import_activities([THIN_RIDE])

    assert again["unchanged"] == 1
    assert again["activities"]["unchanged"] == ["7001"]
    assert again["flags"] == [{"garmin_activity_id": "7001", "flags": ["no_power"]}]


def test_an_unchanged_re_import_does_not_blank_the_subjective_layer():
    """`rpe`, `feel` and `note` are outside the import fields, so the narrowed
    lookup reported them as null on the ride it had just left alone."""
    coach.import_activities([THIN_RIDE])
    coach.annotate_activity(garmin_activity_id="7001", rpe=7, feel="ok", note="with the club")
    again = coach.import_activities([THIN_RIDE])
    assert again["unchanged"] == 1
    stored = coach.list_activities()["activities"][0]
    assert (stored["rpe"], stored["feel"], stored["note"]) == (7, "ok", "with the club")


def test_an_empty_debrief_does_not_erase_the_stored_one():
    """`debrief=""` passed the `is not None` guard, `_text` turned it into None,
    and the UPDATE wrote NULL over the one field still useful a year later."""
    event = coach.add_event("Club 100", "2026-07-04", priority="B")["stored"]
    coach.record_race_result(event["id"], debrief="cracked at km 90, ate nothing after hour two")

    result = coach.record_race_result(event["id"], debrief="")
    assert result["updated_fields"] == []
    assert result["stored"]["debrief"] == "cracked at km 90, ate nothing after hour two"
    assert result["ignored_blank_fields"] == ["debrief"]
    assert "not an instruction to erase" in result["ignored_blank_note"]


def test_an_empty_event_note_does_not_erase_the_stored_one():
    event = coach.add_event("Club 100", "2026-07-04", priority="B", note="start at the church")[
        "stored"
    ]
    result = coach.update_event(event["id"], note="  ", priority="A")
    assert result["updated_fields"] == ["priority"]
    assert result["stored"]["note"] == "start at the church"
    assert result["ignored_blank_fields"] == ["note"]


def test_an_update_that_is_only_blank_text_refuses_and_says_why():
    """Otherwise the refusal reads "pass at least one field" to a caller who
    passed one."""
    event = coach.add_event("Club 100", "2026-07-04", priority="B", note="church")["stored"]
    with pytest.raises(coach.CoachError, match="given empty"):
        coach.update_event(event["id"], note="")
    assert coach.list_events()["events"][0]["note"] == "church"


def test_an_empty_annotation_does_not_erase_the_stored_one():
    coach.import_activities([RIDE])
    coach.annotate_activity(garmin_activity_id="5001", note="legs felt flat all morning")
    result = coach.annotate_activity(garmin_activity_id="5001", rpe=6, note="")
    assert result["updated_fields"] == ["rpe"]
    assert result["stored"]["note"] == "legs felt flat all morning"
    assert result["ignored_blank_fields"] == ["note"]


def test_an_empty_profile_field_does_not_erase_the_stored_one():
    coach.update_profile(availability="Tue, Thu, Sat", equipment="Kickr, power meter")
    result = coach.update_profile(availability="", equipment="Kickr, power meter, Edge 840")
    assert result["updated_fields"] == ["equipment"]
    assert result["athlete"]["availability"] == "Tue, Thu, Sat"
    assert result["ignored_blank_fields"] == ["availability"]


# --- round-9 rework: update_profile's birth_year had the same unfixed
# whole-number defect as annotate_activity's rpe ---


def test_update_profile_birth_year_of_a_list_is_a_coach_error_not_a_bare_type_error():
    with pytest.raises(coach.CoachError, match="birth_year"):
        coach.update_profile(birth_year=[1990])


def test_update_profile_birth_year_just_inside_the_range_is_still_accepted():
    """Just outside the new whole-number guard: an ordinary year keeps
    working after birth_year is routed through the shared coercer."""
    result = coach.update_profile(birth_year=1990)
    assert result["athlete"]["birth_year"] == 1990


def test_logging_a_max_hr_does_not_hide_a_measured_threshold():
    """The zones keyed off what *this* entry carried, so an athlete with a
    measured 165 on file who logged a max HR was handed zones estimated from
    92% of it — beside an `in_effect_today` in the same response saying the
    threshold is measured and 165."""
    from cycling_mcp.training import hr_zones

    coach.log_hr(threshold_hr=165, effective_date="2026-06-01")
    result = coach.log_hr(max_hr=190, effective_date="2026-07-01")

    assert result["in_effect_today"]["threshold_hr"] == 165
    assert result["in_effect_today"]["threshold_hr_estimated"] is False
    assert result["hr_zones"] == hr_zones(165)
    assert "estimation_note" not in result
    assert "threshold_hr_estimated" not in result


def test_a_max_hr_alone_still_says_the_zones_are_an_estimate():
    result = coach.log_hr(max_hr=190, effective_date="2026-07-01")
    assert result["threshold_hr_estimated"] == 175
    assert "92%" in result["estimation_note"]


def test_a_bare_race_result_does_not_complete_an_upcoming_event():
    """The auto-complete ran before the empty-updates guard, so an existence
    probe or a partial retry closed the race with no time, no ride, no debrief."""
    event = coach.add_event("Club 100", FUTURE_EVENT_DATE, priority="A")["stored"]
    result = coach.record_race_result(event["id"])

    assert result["updated_fields"] == []
    assert result["stored"]["status"] == "upcoming"
    assert result["stored"]["linked_activity_id"] is None
    assert "nothing else was given" in result["status_unchanged"]
    assert "No debrief stored" in result["missing"]


def test_a_result_that_carries_something_still_completes_an_upcoming_event():
    event = coach.add_event("Club 100", FUTURE_EVENT_DATE, priority="A")["stored"]
    result = coach.record_race_result(event["id"], debrief="rode it steady, no cramps")
    assert result["stored"]["status"] == "completed"
    assert result["updated_fields"] == ["debrief", "status"]


def test_a_blank_debrief_does_not_complete_an_upcoming_event_either():
    """Blank text writes nothing, so it is not a result to complete the race on."""
    event = coach.add_event("Club 100", FUTURE_EVENT_DATE, priority="A")["stored"]
    result = coach.record_race_result(event["id"], debrief="   ")
    assert result["updated_fields"] == []
    assert result["stored"]["status"] == "upcoming"


def _lap(**fields):
    return {"duration": None, **fields}


def test_a_session_whose_laps_carry_no_duration_is_not_as_prescribed():
    """`no_target` over `unknown` landed in no bucket at all, so a session with
    nothing verifiable about it returned `as_prescribed`."""
    coach.log_ftp(value_watts=266, effective_date="2026-01-01")
    coach.import_activities(
        [
            {
                "activityId": 7100,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-01 08:00:00",
                "duration": 1200.0,
            }
        ]
    )
    coach.import_activity_laps(
        {"lapDTOs": [{"lapIndex": 1}, {"lapIndex": 2}]}, garmin_activity_id="7100"
    )
    spec = {
        "name": "Free ride",
        "ftp": 266,
        "blocks": [
            {"type": "free", "duration": 600, "role": "warmup"},
            {"type": "free", "duration": 600, "role": "recovery"},
        ],
    }
    planned_id = coach.save_planned_workouts([{"spec": spec, "scheduled_date": "2026-07-01"}])[
        "planned_workouts"
    ][0]["id"]
    coach.link_activity(planned_id, garmin_activity_id="7100")
    report = coach.compliance_report(planned_id)

    assert [block["duration_verdict"] for block in report["blocks"]] == ["unknown", "unknown"]
    assert report["unverifiable_blocks"] == 2
    assert report["compliant_blocks"] == 0
    assert report["verdict"] == "unverifiable"


def test_every_block_lands_in_exactly_one_class():
    """The counts have to partition the blocks, or the session verdict is read
    off buckets that between them do not cover the report."""
    report = _hr_only_session(
        7101,
        [{"duration": 600.0, "averagePower": 146.0}, {"duration": 200.0, "averageHR": 150}],
        [
            {"type": "steady", "duration": 600, "power_pct": 55, "role": "warmup"},
            {"type": "steady", "duration": 600, "power_pct": 90, "role": "interval"},
        ],
    )
    assert report["deviating_blocks"] + report["unverifiable_blocks"] + report[
        "compliant_blocks"
    ] == len(report["blocks"])
    assert (report["deviating_blocks"], report["compliant_blocks"]) == (1, 1)


def _ride_with_no_duration(activity_id=7200, date="2026-07-05"):
    coach.log_ftp(value_watts=266, effective_date="2026-01-01")
    coach.import_activities(
        [
            {
                "activityId": activity_id,
                "activityName": "Long one with friends",
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": f"{date} 08:00:00",
                "averageHR": 150,
            }
        ]
    )


def test_a_ride_with_no_duration_is_not_reported_as_a_zero_length_one():
    """`duration_s or 0` printed "rode 0:00" and then asserted the ride was the
    whole planned session shorter than planned."""
    _ride_with_no_duration()
    spec = {
        "name": "Endurance hour",
        "ftp": 266,
        "blocks": [{"type": "steady", "duration": 3600, "power_pct": 65}],
    }
    planned_id = coach.save_planned_workouts([{"spec": spec, "scheduled_date": "2026-07-05"}])[
        "planned_workouts"
    ][0]["id"]
    coach.link_activity(planned_id, garmin_activity_id="7200")
    report = coach.compliance_report(planned_id)

    assert report["actual"]["duration"] == "unknown"
    assert report["actual"]["duration_s"] is None
    assert "rode an unknown time" in report["sentences"][0]
    assert not any("rode 0:00" in sentence for sentence in report["sentences"])
    assert not any("shorter than planned" in sentence for sentence in report["sentences"])
    assert any("carries no duration" in sentence for sentence in report["sentences"])


def test_a_ride_with_no_duration_reads_as_unknown_in_the_week_and_the_load():
    _ride_with_no_duration()
    week = coach.get_week("2026-07-05", "2026-07-11", today="2026-07-20")
    unplanned = week["deviations"]["ridden_not_planned"]
    assert [entry["duration"] for entry in unplanned] == ["unknown"]
    assert "unknown duration, was ridden with nothing planned" in unplanned[0]["sentence"]
    assert "0:00" not in unplanned[0]["sentence"]
    assert coach.compute_load()["activities"][0]["duration"] == "unknown"


# --------------------------------------------------------------------------
# a stored duration outside the placeholder-zero fold (a row imported before
# it existed, or restored by import_data) reads as unknown everywhere, not
# just where it happens to be re-guarded
# --------------------------------------------------------------------------


def _set_stored_duration(activity_id: int, duration_s) -> None:
    import sqlite3

    conn = sqlite3.connect(store.db_path())
    conn.execute("UPDATE activities SET duration_s = ? WHERE id = ?", (duration_s, activity_id))
    conn.commit()
    conn.close()


def test_a_negative_stored_duration_reads_as_unknown_everywhere():
    coach.import_activities([RIDE])
    activity_id = coach.list_activities()["activities"][0]["id"]
    _set_stored_duration(activity_id, -60)

    load_row = coach.compute_load()["activities"][0]
    assert load_row["duration"] == "unknown"

    listed = coach.list_activities()["activities"][0]
    assert listed["duration_s"] is None
    assert "no_duration" in listed["flags"]

    week = coach.get_week("2026-07-05", "2026-07-05", today="2026-07-20")
    unplanned = week["deviations"]["ridden_not_planned"][0]
    assert unplanned["duration"] == "unknown"
    assert "unknown duration" in unplanned["sentence"]


def test_a_zero_stored_duration_reads_as_unknown_not_00_00():
    coach.import_activities([RIDE])
    activity_id = coach.list_activities()["activities"][0]["id"]
    _set_stored_duration(activity_id, 0)
    assert coach.compute_load()["activities"][0]["duration"] == "unknown"

    _set_stored_duration(activity_id, 1)
    assert coach.compute_load()["activities"][0]["duration"] != "unknown"


def test_a_legacy_row_with_placeholder_power_and_no_stored_flags_lists_no_power():
    """A row stored before the placeholder rule existed can carry a raw 0 in a
    guarded column beside a `flags_json` computed when there was nothing to
    flag. Flags are derived fresh on read, so they still agree with what the
    row now shows."""
    import sqlite3

    coach.import_activities([RIDE])
    activity_id = coach.list_activities()["activities"][0]["id"]
    conn = sqlite3.connect(store.db_path())
    conn.execute(
        "UPDATE activities SET avg_power = 0, normalized_power = 0, flags_json = NULL WHERE id = ?",
        (activity_id,),
    )
    conn.commit()
    conn.close()

    listed = coach.list_activities()["activities"][0]
    assert listed["avg_power"] is None
    assert "no_power" in listed["flags"]


def test_flags_are_derived_on_read_and_no_longer_written_at_import():
    """Flags are derived from the row on every read; the `flags_json` column is
    legacy and unread, so an import leaves it NULL."""
    no_local = {k: v for k, v in RIDE.items() if k != "startTimeLocal"}
    coach.import_activities([no_local])
    listed = coach.list_activities()["activities"][0]
    assert listed["flags"] == ["local_date_from_utc"]

    exported = coach.export_data()["data"]["tables"]["activities"][0]
    assert exported["flags_json"] is None


def test_a_malformed_flags_json_cell_does_not_take_down_the_listing():
    import sqlite3

    coach.import_activities([RIDE])
    conn = sqlite3.connect(store.db_path())
    conn.execute("UPDATE activities SET flags_json = 'no_power'")
    conn.commit()
    conn.close()

    assert coach.list_activities()["activities"][0]["flags"] == []
    coach.get_week("2026-07-01", "2026-07-07")


def test_an_identical_re_sync_of_a_legacy_null_flags_row_is_unchanged():
    import sqlite3

    no_local = {k: v for k, v in RIDE.items() if k != "startTimeLocal"}
    coach.import_activities([no_local])
    conn = sqlite3.connect(store.db_path())
    conn.execute("UPDATE activities SET flags_json = NULL")
    conn.commit()
    conn.close()

    result = coach.import_activities([no_local])
    assert result["unchanged"] == 1
    assert result["updated"] == 0
    assert "flags_json" not in json.dumps(result)


def test_import_read_back_does_not_select_raw_json(monkeypatch):
    """The read-back after an INSERT or UPDATE names its columns, so the whole
    stored Garmin payload is not pulled back just to be projected away."""
    import sqlite3

    statements: list[str] = []
    real_connect = sqlite3.connect

    def tracing_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", tracing_connect)
    coach.import_activities([RIDE, {**RIDE, "activityId": 5002}])
    coach.import_activities([{**RIDE, "activityName": "renamed"}])
    reads = [s for s in statements if s.lstrip().upper().startswith("SELECT * FROM ACTIVITIES")]
    assert reads == []
    assert any("SELECT" in s and "FROM activities" in s for s in statements)


def test_laps_with_no_duration_are_counted_not_accused():
    """Each contributed zero to the sum, so the total fell short of the ride and
    the tool warned that the ride's own splits belonged to a different ride."""
    coach.import_activities([RIDE])  # 4200 s
    result = coach.import_activity_laps(
        {
            "lapDTOs": [
                {"lapIndex": 1, "duration": 2100.0},
                {"lapIndex": 2},
                {"lapIndex": 3, "duration": 2100.0},
            ]
        },
        garmin_activity_id="5001",
    )
    assert "warning" not in result
    assert result["laps_missing_duration"] == 1
    assert "1 of 3 laps carry no duration" in result["duration_check"]
    assert result["lap_total_seconds"] == 4200


def test_laps_that_really_do_not_add_up_are_still_reported():
    coach.import_activities([RIDE])  # 4200 s
    result = coach.import_activity_laps(
        {"lapDTOs": [{"lapIndex": 1, "duration": 1200.0}]}, garmin_activity_id="5001"
    )
    assert "belong to a different ride" in result["warning"]
    assert "laps_missing_duration" not in result
    assert "see warning" in result["duration_check"]


def test_laps_that_do_add_up_say_so_rather_than_saying_nothing():
    """A missing `warning` cannot distinguish a sum that matched from one that
    was never made, and the tool docstring promises which it was."""
    coach.import_activities([RIDE])  # 4200 s
    result = coach.import_activity_laps(
        {"lapDTOs": [{"lapIndex": 1, "duration": 2100.0}, {"lapIndex": 2, "duration": 2100.0}]},
        garmin_activity_id="5001",
    )
    assert "warning" not in result
    assert result["duration_check"] == "the 2 laps sum to 4200 s against the activity's 4200 s."


def test_relinking_a_completed_session_does_not_warn_about_completing_it():
    """The note fired for any status that is not `planned`/`pushed`, so
    correcting a mislink said completion had been withheld from a session that
    is already completed."""
    coach.import_activities([RIDE, {**RIDE, "activityId": 5002, "avgPower": 150.0}])
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.link_activity(planned_id, garmin_activity_id="5002")

    result = coach.link_activity(planned_id, garmin_activity_id="5001")
    assert result["planned_workout"]["status"] == "completed"
    assert result["activity"]["garmin_activity_id"] == "5001"
    assert "status_unchanged" not in result


def test_a_colon_less_utc_offset_keeps_the_instant_it_carries():
    """`strftime("%z")` writes "+0200", which `fromisoformat` refuses before
    3.11 — and the fallback then dropped it, storing an evening ride two hours
    from where it happened."""
    coach.import_activities(
        [
            {
                "activityId": 7300,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-08-20T23:12:33.5+0200",
                "startTimeGMT": "2026-08-20T21:12:33.5+0000",
                "duration": 3600.0,
            }
        ]
    )
    stored = coach.list_activities()["activities"][0]
    assert stored["start_time_local"] == "2026-08-20T23:12:33"
    assert stored["start_time_utc"] == "2026-08-20T21:12:33"
    assert stored["local_date"] == "2026-08-20"


# --------------------------------------------------------------------------
# review round 4 — two of these are overcorrections by the round 3 fixes
# --------------------------------------------------------------------------


def test_a_sentinel_dated_ride_does_not_take_the_batch_down_with_it():
    """The offset conversion raised OverflowError on the zero-date sentinel, so
    one corrupt row aborted the whole import call. A bad row is rejected with a
    reason; it never costs the rides beside it."""
    result = coach.import_activities(
        [
            {"activityId": 8001, "startTimeGMT": "0001-01-01T00:00:00+0200", "duration": 3600.0},
            RIDE,
        ]
    )
    assert result["inserted"] == 1
    assert result["rejected"] == 1
    assert result["rejections"][0]["index"] == 0
    assert "start time" in result["rejections"][0]["reason"]
    assert [entry["garmin_activity_id"] for entry in result["activities"]["inserted"]] == ["5001"]


def test_timed_laps_that_already_exceed_the_ride_still_warn():
    """The round-3 fix suppressed the cross-check whenever any lap lacked a
    duration — but the untimed laps can only *add* time, so a partial sum
    already past the ride's duration is a mismatch nothing missing explains.
    A wrong-ride import passed in silence."""
    coach.import_activities([RIDE])  # 4200 s
    result = coach.import_activity_laps(
        {
            "lapDTOs": [
                {"lapIndex": 1, "duration": 5000.0},
                {"lapIndex": 2},
                {"lapIndex": 3, "duration": 5000.0},
            ]
        },
        garmin_activity_id="5001",
    )
    assert result["laps_missing_duration"] == 1
    assert "already exceeds it" in result["duration_check"]
    assert "belong to a different ride" in result["warning"]
    assert "2 timed laps sum to 10000 s but the activity is 4200 s" in result["warning"]


def test_a_shortfall_with_untimed_laps_is_still_not_a_mismatch():
    """The other direction of the same inference, and the part of the round-3
    fix that was right: the missing laps could be the shortfall."""
    coach.import_activities([RIDE])  # 4200 s
    result = coach.import_activity_laps(
        {"lapDTOs": [{"lapIndex": 1, "duration": 1200.0}, {"lapIndex": 2}]},
        garmin_activity_id="5001",
    )
    assert result["laps_missing_duration"] == 1
    assert "could be those laps rather than a gap" in result["duration_check"]
    assert "warning" not in result


def test_get_form_says_how_many_rides_it_could_not_score():
    """An unscored ride steps its day as a rest day, so a season with a dozen
    produces a CTL indistinguishable from detraining — silently, until now."""
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities(
        [
            RIDE,
            {
                "activityId": 8100,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-06 07:00:00",
                "duration": 7200.0,
            },
            {
                "activityId": 8101,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-07 07:00:00",
                "duration": 5400.0,
            },
        ]
    )
    form = coach.get_form("2026-07-05", "2026-07-08")
    assert form["unscored"] == 2
    assert "2 activities could not be scored" in form["unscored_warning"]
    assert "stepped as though it were a rest day" in form["unscored_warning"]
    assert "CTL and ATL read low" in form["unscored_warning"]


def test_get_form_says_nothing_when_every_ride_scored():
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities([RIDE])
    form = coach.get_form("2026-07-05", "2026-07-08")
    assert "unscored" not in form
    assert "unscored_warning" not in form


@pytest.mark.parametrize(
    ("name", "bad"),
    [
        ("seed_ctl", "nan"),
        ("seed_ctl", "inf"),
        ("seed_ctl", float("nan")),
        ("seed_atl", -1),
        ("seed_ctl", 300.01),
        ("seed_atl", True),
        ("seed_ctl", [1]),
    ],
)
def test_get_form_refuses_a_seed_that_is_not_a_plausible_load_by_name(name, bad):
    """Pydantic's lax float passes "nan" and "inf", and `form_series` then
    stepped NaN through every day: `ok: true` with `ctl: NaN` (invalid JSON)
    on each point. A negative seed produced a plausible negative series."""
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities([RIDE])
    with pytest.raises(coach.CoachError, match=name):
        coach.get_form("2026-07-05", "2026-07-07", **{name: bad})


@pytest.mark.parametrize(("name", "seed"), [("seed_ctl", 0), ("seed_ctl", 300), ("seed_atl", 300)])
def test_get_form_accepts_a_seed_just_inside_the_bounds(name, seed):
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities([RIDE])
    form = coach.get_form("2026-07-05", "2026-07-07", **{name: seed})
    latest = form["latest"]
    assert all(math.isfinite(latest[key]) for key in ("ctl", "atl", "tsb"))
    if name == "seed_ctl" and seed == 300:
        # 300 decayed over three days at 1/42 a day, plus a ride's small lift.
        assert 270 < latest["ctl"] < 300


def test_get_form_response_is_valid_json():
    from cycling_mcp import server

    reply = server.get_form("2026-07-05", "2026-07-07", seed_ctl="nan")
    # A bare NaN token would make this raise.
    parsed = json.loads(reply, parse_constant=lambda token: pytest.fail(f"non-JSON {token}"))
    assert parsed["ok"] is False
    assert "seed_ctl" in parsed["error"]


def test_add_ingredients_refuses_a_list_kcal_by_name_through_the_tool_layer():
    """Items are untyped dicts, so `real_number`'s list refusal is reachable
    over the wire, not only in-process."""
    from cycling_mcp import server

    reply = json.loads(
        server.add_ingredients(ingredients=[{"name": "Bad", "kcal_100g": [370], "protein_100g": 1}])
    )
    text = json.dumps(reply)
    assert "kcal_100g must be a number, got [370]" in text


def test_a_backdated_resting_hr_does_not_promise_zones_it_withholds():
    """The note ended "the zones below are the ones in force on …" while the
    zones gate — a resting HR says nothing about threshold — left the response
    without any. A model relaying it fabricates the zones or reports the
    contradiction."""
    coach.log_hr(resting_hr=48, effective_date="2026-08-01")
    result = coach.log_hr(resting_hr=52, effective_date="2026-01-01")

    assert result["is_current"] is False
    assert "backdated" in result["note"]
    assert "zones below" not in result["note"]
    assert "in_effect_today" in result["note"]
    assert "hr_zones" not in result


def test_a_backdated_threshold_still_points_at_the_zones_it_returns():
    coach.log_hr(threshold_hr=168, effective_date="2026-08-01")
    result = coach.log_hr(threshold_hr=160, effective_date="2026-01-01")
    assert "zones below are the ones in force on 2026-01-01" in result["note"]
    assert result["hr_zones"], "the note points at these"


# --- clearing a stored text field ----------------------------------------


def test_a_stored_constraint_can_be_retired_explicitly():
    """Blank is ignored by design, which left no way at all to say the
    collarbone healed — so every future plan routed around an injury that was
    over, or the coach wrote "none" and downstream read a constraint."""
    coach.update_profile(constraints="broken collarbone — no outdoor riding")
    result = coach.update_profile(clear=["constraints"])

    assert result["cleared_fields"] == ["constraints"]
    assert "only way to empty a stored field" in result["cleared_note"]
    assert result["athlete"]["constraints"] is None
    assert coach.get_profile()["athlete"]["constraints"] is None


def test_clearing_one_field_leaves_the_others_alone():
    coach.update_profile(availability="Tue, Thu, Sat", constraints="shift work until March")
    result = coach.update_profile(clear=["constraints"], equipment="Kickr")
    assert result["updated_fields"] == ["constraints", "equipment"]
    assert result["athlete"]["availability"] == "Tue, Thu, Sat"
    assert result["athlete"]["equipment"] == "Kickr"
    assert result["athlete"]["constraints"] is None


def test_blank_and_cleared_and_omitted_do_three_different_things():
    coach.update_profile(availability="Tue, Thu, Sat", constraints="shift work", equipment="Kickr")
    result = coach.update_profile(availability="", clear=["constraints"])

    assert result["athlete"]["availability"] == "Tue, Thu, Sat", "blank leaves it alone"
    assert result["athlete"]["constraints"] is None, "clear empties it"
    assert result["athlete"]["equipment"] == "Kickr", "omitted leaves it alone"
    assert result["cleared_fields"] == ["constraints"]
    assert result["ignored_blank_fields"] == ["availability"]
    assert "clear=['availability']" in result["ignored_blank_note"]


def test_a_field_given_both_blank_and_clear_is_cleared_once():
    """Not a contradiction — the blank is a no-op — but the response must not
    name the same field as both ignored and erased."""
    coach.update_profile(constraints="shift work")
    result = coach.update_profile(constraints="", clear=["constraints"])
    assert result["cleared_fields"] == ["constraints"]
    assert "ignored_blank_fields" not in result
    assert result["athlete"]["constraints"] is None


def test_a_field_given_both_new_text_and_clear_is_refused():
    coach.update_profile(constraints="shift work")
    with pytest.raises(coach.CoachError, match="both a new value and a request to clear"):
        coach.update_profile(constraints="travelling in June", clear=["constraints"])
    assert coach.get_profile()["athlete"]["constraints"] == "shift work"


def test_clearing_a_field_the_tool_does_not_own_is_refused():
    event = coach.add_event("Club 100", "2026-07-04", priority="B", note="church")["stored"]
    with pytest.raises(coach.CoachError, match="cannot clear 'debrief' here"):
        coach.update_event(event["id"], clear=["debrief"])
    with pytest.raises(coach.CoachError, match="cannot clear 'name' here"):
        coach.update_event(event["id"], clear=["name"])
    stored = coach.list_events()["events"][0]
    assert (stored["name"], stored["note"]) == ("Club 100", "church")


def test_a_debrief_can_be_cleared_off_the_wrong_race():
    event = coach.add_event("Club 100", "2026-07-04", priority="B", status="completed")["stored"]
    coach.record_race_result(event["id"], debrief="filed against the wrong race")
    result = coach.record_race_result(event["id"], clear=["debrief"])

    assert result["cleared_fields"] == ["debrief"]
    assert result["stored"]["debrief"] is None
    assert "No debrief stored" in result["missing"]


def test_clearing_a_debrief_does_not_complete_an_upcoming_race():
    """Erasing is a change, and still not a result. Reading "did anything
    change" instead of "was a result given" would undo round 3's fix."""
    event = coach.add_event("Club 100", FUTURE_EVENT_DATE, priority="A")["stored"]
    coach.update_event(event["id"], note="ignore me")
    result = coach.record_race_result(event["id"], clear=["debrief"])
    assert result["stored"]["status"] == "upcoming"
    assert result["cleared_fields"] == ["debrief"]


def test_an_annotation_and_a_session_note_can_be_cleared_too():
    coach.import_activities([RIDE])
    coach.annotate_activity(garmin_activity_id="5001", note="stored on the wrong ride", feel="ok")
    annotated = coach.annotate_activity(garmin_activity_id="5001", clear=["note"])
    assert annotated["cleared_fields"] == ["note"]
    assert annotated["stored"]["note"] is None
    assert annotated["stored"]["feel"] == "ok", "clearing one leaves the other"

    saved = coach.save_planned_workouts(
        [{"spec": SPEC, "scheduled_date": "2026-07-05", "note": "outdoors if dry"}]
    )
    planned_id = saved["planned_workouts"][0]["id"]
    updated = coach.update_planned_workout(planned_id, clear=["note"])
    assert updated["cleared_fields"] == ["note"]
    assert updated["planned_workout"]["note"] is None


def test_clear_takes_a_list_and_refuses_anything_else():
    with pytest.raises(coach.CoachError, match="clear must be a list"):
        coach.update_profile(clear={"constraints": True})


def test_a_ride_with_no_duration_says_the_laps_could_not_be_checked():
    """The other side of the same gate: with no ride duration there is nothing
    to compare against, and the untimed-laps sentence would refer to an "it"
    that does not exist."""
    _ride_with_no_duration(activity_id=8200)
    result = coach.import_activity_laps(
        {"lapDTOs": [{"lapIndex": 1, "duration": 1200.0}, {"lapIndex": 2}]},
        garmin_activity_id="8200",
    )
    assert "the activity carries no usable duration" in result["duration_check"]
    assert result["laps_missing_duration"] == 1
    assert "warning" not in result


# --------------------------------------------------------------------------
# review round 5 — the boundaries of the round 4 fixes, and the clear surface
# --------------------------------------------------------------------------


def test_one_corrupt_timestamp_does_not_cost_the_batch():
    """`float(10**400)` raised one line above the round-4 guard, so a single
    corrupt row aborted the call and lost every valid ride beside it."""
    result = coach.import_activities(
        [
            {"activityId": 9001, "startTimeGMT": 10**400, "duration": 3600.0},
            {"activityId": 9002, "startTimeLocal": "0001-01-01T00:00:00-05:00"},
            RIDE,
        ]
    )
    assert result["inserted"] == 1
    assert [entry["garmin_activity_id"] for entry in result["activities"]["inserted"]] == ["5001"]
    assert result["rejected"] == 2
    assert [entry["index"] for entry in result["rejections"]] == [0, 1]
    assert "before 1990-01-01" in result["rejections"][1]["reason"]


def test_a_zero_duration_ride_does_not_accuse_its_own_splits():
    """The importer now stores NULL for `"duration": 0`, so this test pins the
    write-time fold end to end. The `_positive` read at `import_activity_laps`
    is defence for a stored 0 surviving from a row imported before the fold
    (or restored by `import_data`), pinned separately by the legacy-row twin
    below."""
    coach.import_activities(
        [
            {
                "activityId": 9100,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-05 08:00:00",
                "duration": 0,
            }
        ]
    )
    result = coach.import_activity_laps(
        {"lapDTOs": [{"lapIndex": 1, "duration": 1200.0}]}, garmin_activity_id="9100"
    )
    assert "warning" not in result
    assert "the activity carries no usable duration" in result["duration_check"]


def test_a_legacy_zero_duration_row_does_not_accuse_its_own_splits():
    """A row imported before the placeholder-zero fold existed (or restored by
    `import_data`) can still carry a raw stored 0. `import_activity_laps`
    reads the activity's duration through `_positive`, so this stored 0 is
    caught the same way a freshly-folded NULL is."""
    coach.import_activities([RIDE])  # 4200 s
    activity_id = coach.list_activities()["activities"][0]["id"]
    _set_stored_duration(activity_id, 0)

    result = coach.import_activity_laps(
        {"lapDTOs": [{"lapIndex": 1, "duration": 1200.0}]}, garmin_activity_id="5001"
    )
    assert "warning" not in result
    assert "the activity carries no usable duration" in result["duration_check"]


def test_a_zero_duration_lap_is_untimed_not_a_zero_length_one():
    coach.import_activities([RIDE])  # 4200 s
    result = coach.import_activity_laps(
        {"lapDTOs": [{"lapIndex": 1, "duration": 4200.0}, {"lapIndex": 2, "duration": 0}]},
        garmin_activity_id="5001",
    )
    assert result["laps_missing_duration"] == 1
    assert "warning" not in result


def test_a_legacy_zero_duration_lap_row_reads_as_untimed():
    """A lap row stored before the placeholder-zero fold existed (or restored
    by `import_data`) can still carry a raw stored 0 in `duration_s`.
    `_lap_out` — the only path a stored lap reaches a caller through, in both
    `import_activity_laps` and `compliance_report` — reads it through
    `_positive`, the same defence as for a freshly-folded NULL."""
    assert coach._lap_out({"lap_index": 1, "duration_s": 0})["duration_s"] is None


def test_the_lap_sentences_agree_with_their_subject():
    coach.import_activities([RIDE])  # 4200 s
    one = coach.import_activity_laps(
        {"lapDTOs": [{"lapIndex": 1, "duration": 1200.0}]}, garmin_activity_id="5001"
    )
    assert one["warning"].startswith("the 1 timed lap sums to")
    many = coach.import_activity_laps(
        {"lapDTOs": [{"lapIndex": 1, "duration": 600.0}, {"lapIndex": 2, "duration": 600.0}]},
        garmin_activity_id="5001",
    )
    assert many["warning"].startswith("the 2 timed laps sum to")


def test_get_form_refuses_a_window_nobody_could_read():
    """ "All history" spelled 0001..9999 is 3.65 million points: a hang, not an
    answer. get_week over the same range is safe — it is a SQL BETWEEN."""
    with pytest.raises(coach.CoachError, match="covers at most"):
        coach.get_form("0001-01-01", "9999-12-31")
    with pytest.raises(coach.CoachError, match="3652059 days"):
        coach.get_form("0001-01-01", "9999-12-31")


def test_get_form_still_takes_a_long_but_sane_window():
    coach.log_ftp(value_watts=266, effective_date="2026-01-01")
    coach.import_activities([RIDE])
    form = coach.get_form("2024-01-01", "2026-08-24")
    assert form["start"] == "2024-01-01"
    assert len(form["series"]) == 967


def test_a_legacy_sentinel_row_does_not_drag_the_walk_back_to_year_one():
    """Import refuses these now, but a row stored before that rule existed
    would still set `earliest` to year 1 — 740,000 days of walk on every call
    and a `history_days_before_start` that suppressed warmup_incomplete."""
    import sqlite3

    coach.log_ftp(value_watts=266, effective_date="2026-01-01")
    coach.import_activities([RIDE])
    conn = sqlite3.connect(store.db_path())
    conn.execute(
        "INSERT INTO activities (athlete_id, garmin_activity_id, local_date, "
        "start_time_local, duration_s, avg_power, source, imported_at) "
        "VALUES (1, '9200', '0001-01-01', '0001-01-01T00:00:00', 3600, 200, 'garmin', 'x')"
    )
    conn.commit()
    conn.close()

    form = coach.get_form("2026-07-01", "2026-07-31")
    assert form["excluded_implausible_dates"] == ["0001-01-01"]
    assert "sentinel date" in form["excluded_implausible_note"]
    assert form["history_days_before_start"] < 400
    assert "warmup_incomplete" in form, "the fictitious history used to suppress this"
    assert len(form["series"]) == 31


def test_a_wrongly_auto_linked_session_can_be_unlinked():
    """`link_activity` only ever re-links to another real ride, so a session
    auto-linked to the wrong activity and actually missed fell out of both of
    get_week's deviation lists at once and compliance_report kept answering
    about that ride."""
    coach.log_ftp(value_watts=266, effective_date="2026-01-01")
    coach.import_activities([RIDE])
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.link_activity(planned_id, auto=True)

    result = coach.update_planned_workout(planned_id, clear=["linked_activity_id"], status="missed")
    assert result["cleared_fields"] == ["linked_activity_id"]
    assert result["planned_workout"]["linked_activity_id"] is None
    assert result["planned_workout"]["status"] == "missed"

    week = coach.get_week("2026-07-05", "2026-07-11", today="2026-07-20")
    assert [entry["activity_id"] for entry in week["deviations"]["ridden_not_planned"]] == [1]
    with pytest.raises(coach.CoachError, match="has no activity linked"):
        coach.compliance_report(planned_id)


def test_unlinking_and_relinking_in_one_call_is_refused():
    coach.import_activities([RIDE])
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.link_activity(planned_id, auto=True)
    with pytest.raises(coach.CoachError, match="both a new value and a request to clear"):
        coach.update_planned_workout(planned_id, linked_activity_id=1, clear=["linked_activity_id"])
    assert (
        coach.get_week("2026-07-05", "2026-07-11")["planned_workouts"][0]["linked_activity_id"] == 1
    )


# --- round-9 rework: update_planned_workout's linked_activity_id had the
# same unfixed whole-number defect ---


def test_update_planned_workout_linked_activity_id_of_a_list_is_a_coach_error():
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    with pytest.raises(coach.CoachError, match="linked_activity_id"):
        coach.update_planned_workout(planned_id, linked_activity_id=[1])


def test_update_planned_workout_linked_activity_id_of_a_plain_int_still_works():
    """Just outside the new whole-number guard: an ordinary id keeps working
    after linked_activity_id is routed through the shared coercer."""
    coach.import_activities([RIDE])
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    result = coach.update_planned_workout(planned_id, linked_activity_id=1, status="completed")
    assert result["planned_workout"]["linked_activity_id"] == 1


def test_a_whole_race_result_can_be_retracted():
    """A result is three things. Clearing the debrief alone left a finish time
    on an again-upcoming race and a ride get_week still read as that race's."""
    coach.log_ftp(value_watts=266, effective_date="2026-01-01")
    coach.import_activities([RIDE])
    event = coach.add_event("Club 100", "2026-07-05", priority="B")["stored"]
    coach.record_race_result(
        event["id"], garmin_activity_id="5001", finish_time="4:32:10", debrief="wrong race"
    )

    result = coach.record_race_result(
        event["id"],
        status="upcoming",
        clear=["debrief", "finish_time", "linked_activity_id"],
    )
    assert result["cleared_fields"] == ["debrief", "finish_time", "linked_activity_id"]
    assert result["stored"]["status"] == "upcoming"
    assert result["stored"]["finish_time_s"] is None
    assert "finish_time" not in result["stored"], "no time to format any more"
    assert result["stored"]["linked_activity_id"] is None

    week = coach.get_week("2026-07-05", "2026-07-11", today="2026-07-20")
    ridden = week["deviations"]["ridden_not_planned"]
    assert [entry["activity_id"] for entry in ridden] == [1], "the ride is training again"


def test_clearing_a_finish_time_does_not_complete_an_upcoming_race():
    event = coach.add_event("Club 100", FUTURE_EVENT_DATE, priority="A")["stored"]
    result = coach.record_race_result(event["id"], clear=["finish_time"])
    assert result["stored"]["status"] == "upcoming"
    assert result["cleared_fields"] == ["finish_time"]


def test_a_bare_field_name_clears_the_same_way_a_list_does():
    """The coach layer tolerates a bare name; the tool signatures say
    `str | list[str]` so the wire agrees with it."""
    coach.update_profile(constraints="shift work")
    result = coach.update_profile(clear="constraints")
    assert result["cleared_fields"] == ["constraints"]
    assert result["athlete"]["constraints"] is None


def test_a_negative_duration_is_not_a_length_either():
    """Null, zero and negative are the same answer — this row does not say how
    long — and only the first was treated that way."""
    coach.import_activities(
        [
            {
                "activityId": 9300,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-05 08:00:00",
                "duration": -5,
            }
        ]
    )
    result = coach.import_activity_laps(
        {"lapDTOs": [{"lapIndex": 1, "duration": 1200.0}, {"lapIndex": 2, "duration": -5}]},
        garmin_activity_id="9300",
    )
    assert "warning" not in result
    assert result["laps_missing_duration"] == 1
    assert "the activity carries no usable duration" in result["duration_check"]


def test_a_far_future_window_does_not_walk_from_the_first_ride():
    """The span cap bounds the window, not the walk: form_series starts at the
    earliest stored ride, so a five-year window ending in 9999 crossed eight
    thousand years to reach it — inside the cap, and still 2.9M steps."""
    coach.log_ftp(value_watts=266, effective_date="2026-01-01")
    coach.import_activities([RIDE])
    form = coach.get_form("9998-01-01", "9999-01-01")
    assert len(form["series"]) == 366
    assert "1 ride sits more than 3660 days before" in form["runup_capped"]
    assert form["history_days_before_start"] == 0


def test_a_normal_window_is_never_capped():
    coach.log_ftp(value_watts=266, effective_date="2026-01-01")
    coach.import_activities([RIDE])
    form = coach.get_form("2026-07-05", "2026-07-31")
    assert "runup_capped" not in form
    assert "excluded_implausible_dates" not in form


# --------------------------------------------------------------------------
# review round 6
# --------------------------------------------------------------------------


def test_get_form_near_year_one_does_not_overflow_the_runup_clamp():
    """`first - timedelta(days=MAX_FORM_RUNUP_DAYS)` used to be evaluated
    before `max()` ever saw the result, so any window starting inside about
    the first ten years of the representable range raised OverflowError — an
    ArithmeticError, outside every refusal `_coach` knows how to catch."""
    result = coach.get_form("0001-06-01", "0001-08-01")
    assert result["start"] == "0001-06-01"
    assert result["end"] == "0001-08-01"
    assert len(result["series"]) == 62
    assert "warmup_incomplete" in result


def test_get_form_starting_exactly_at_the_plausible_date_floor_is_unchanged():
    result = coach.get_form("1990-01-01", "1990-01-10")
    assert result["start"] == "1990-01-01"
    assert len(result["series"]) == 10


def test_compliance_report_zero_duration_ride_is_not_a_measurement():
    """A stored 0 is the same placeholder as a null duration, not a ride that
    took no time at all — comparing it against the plan asserted a deviation
    nobody actually rode. The importer now stores NULL for this input, so
    this test pins the write-time fold end to end; the `_positive` read at
    `compliance_report` is defence for a stored 0 surviving from a row
    imported before the fold, pinned separately by the legacy-row twin
    below."""
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities(
        [
            {
                "activityId": 9500,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-05 08:00:00",
                "duration": 0,
            }
        ]
    )
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.link_activity(planned_id, auto=True)
    report = coach.compliance_report(planned_id)
    assert report["actual"]["duration_s"] is None
    assert any("carries no duration" in s for s in report["sentences"])
    assert not any(
        "shorter than planned" in s or "longer than planned" in s for s in report["sentences"]
    )


def test_compliance_report_legacy_zero_duration_ride_is_not_a_measurement():
    """A row stored before the placeholder-zero fold existed (or restored by
    `import_data`) can still carry a raw stored 0 in `duration_s`.
    `compliance_report` reads it through `_positive`, the same defence as for
    a freshly-folded NULL."""
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities(
        [
            {
                "activityId": 9501,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-05 08:00:00",
                "duration": 4200.0,
            }
        ]
    )
    activity_id = coach.list_activities()["activities"][0]["id"]
    _set_stored_duration(activity_id, 0)
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.link_activity(planned_id, auto=True)
    report = coach.compliance_report(planned_id)
    assert report["actual"]["duration_s"] is None
    assert any("carries no duration" in s for s in report["sentences"])


def test_compliance_report_zero_avg_hr_and_power_are_not_measurements():
    """A no-strap / no-meter ride stores 0 for avg_hr / avg_power, the same
    Garmin placeholder `actual_seconds` is already guarded against six lines
    above. Read raw, `avg_hr: 0` sits next to a `reason` saying the ride has
    no heart rate at all — a fabricated deviation against the session's
    hr_note check figure, in the one dict a reader looks at before the
    per-block rows."""
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities(
        [
            {
                "activityId": 9600,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-05 08:00:00",
                "duration": 3600.0,
                "averageHR": 0,
                "avgPower": 0,
            }
        ]
    )
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.link_activity(planned_id, auto=True)
    report = coach.compliance_report(planned_id)
    assert report["actual"]["avg_hr"] is None
    assert report["actual"]["avg_power_w"] is None


def test_compliance_report_avg_hr_of_one_is_a_real_measurement():
    """Value just outside the guard: 1 bpm is nonsense physiologically, but it
    is not the placeholder zero, so it must pass through unchanged."""
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities(
        [
            {
                "activityId": 9601,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-05 08:00:00",
                "duration": 3600.0,
                "averageHR": 1,
            }
        ]
    )
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.link_activity(planned_id, auto=True)
    report = coach.compliance_report(planned_id)
    assert report["actual"]["avg_hr"] == 1


def test_unlinking_an_auto_completed_session_reverts_status_to_planned():
    planned_id = _week_with_a_plan_and_a_ride()
    coach.link_activity(planned_id, auto=True)
    result = coach.update_planned_workout(planned_id, clear=["linked_activity_id"])
    assert result["planned_workout"]["status"] == "planned"
    assert result["planned_workout"]["linked_activity_id"] is None
    assert "status_reverted_note" in result
    assert "reverted from completed to planned" in result["status_reverted_note"]


def test_unlinking_with_an_explicit_status_does_not_revert():
    planned_id = _week_with_a_plan_and_a_ride()
    coach.link_activity(planned_id, auto=True)
    result = coach.update_planned_workout(planned_id, clear=["linked_activity_id"], status="missed")
    assert result["planned_workout"]["status"] == "missed"
    assert "status_reverted_note" not in result


def test_unlinking_an_already_planned_session_has_no_revert_note():
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    result = coach.update_planned_workout(planned_id, clear=["linked_activity_id"])
    assert result["planned_workout"]["status"] == "planned"
    assert "status_reverted_note" not in result


def test_full_race_retraction_reverts_status_to_upcoming():
    coach.import_activities([RIDE])
    # Born `upcoming` explicitly: a past date defaults to `completed` with no
    # result behind it, and only a completion a result produced is reverted.
    event = coach.add_event("Club 100", "2026-07-05", priority="B", status="upcoming")["stored"]
    recorded = coach.record_race_result(
        event["id"], garmin_activity_id="5001", finish_time="4:32:10", debrief="wrong race"
    )
    assert recorded["stored"]["status"] == "completed"
    result = coach.record_race_result(
        event["id"], clear=["debrief", "finish_time", "linked_activity_id"]
    )
    assert result["stored"]["status"] == "upcoming"
    assert "status_reverted_note" in result
    assert "reverted from completed to upcoming" in result["status_reverted_note"]


def test_partial_race_clear_with_a_finish_time_remaining_stays_completed():
    event = coach.add_event("Club 100", "2026-07-04", priority="B")["stored"]
    coach.record_race_result(event["id"], finish_time="4:32:10", debrief="held on")
    result = coach.record_race_result(event["id"], clear=["debrief"])
    assert result["stored"]["status"] == "completed"
    assert "status_reverted_note" not in result


def test_a_no_op_clear_on_a_completed_event_with_no_result_does_not_revert_status():
    """`_stage_clear` records a field name even when the column was already
    NULL, so a clear that removed nothing is not evidence a result was
    retracted. A past-dated add_event defaults a race to completed with no
    result at all; a no-op clear on it must not un-complete it, and must not
    report a retraction that did not happen."""
    event = coach.add_event("Past Sportive", "2026-06-01")["stored"]
    assert event["status"] == "completed"
    result = coach.record_race_result(event["id"], clear=["debrief"])
    assert result["stored"]["status"] == "completed"
    assert "status_reverted_note" not in result


def test_explicit_status_wins_over_the_retraction_revert():
    coach.import_activities([RIDE])
    event = coach.add_event("Club 100", "2026-07-05", priority="B")["stored"]
    coach.record_race_result(
        event["id"], garmin_activity_id="5001", finish_time="4:32:10", debrief="wrong race"
    )
    result = coach.record_race_result(
        event["id"], status="dns", clear=["debrief", "finish_time", "linked_activity_id"]
    )
    assert result["stored"]["status"] == "dns"
    assert "status_reverted_note" not in result


def test_bare_probe_on_a_past_dated_completed_event_does_not_revert_status():
    """add_event on a past date defaults status to completed with no result at
    all. A bare record_race_result — an existence probe, a partial retry —
    must not un-complete a race the athlete already rode just because it
    finds no_result_left true; status_reverted also requires that THIS call
    cleared something."""
    event = coach.add_event("Past Sportive", "2026-06-01")["stored"]
    assert event["status"] == "completed"
    result = coach.record_race_result(event["id"])
    assert result["updated_fields"] == []
    assert result["stored"]["status"] == "completed"
    assert "stays completed" in result["status_unchanged"]
    assert "status_reverted_note" not in result


def test_blank_debrief_on_a_deliberately_completed_event_does_not_revert_status():
    """A blank debrief (not a `clear`) is ignored text, per _stage_text — it
    must not be read as retracting the result and reverting a status that was
    set on purpose with no result attached."""
    event = coach.add_event("Club 100", "2026-07-05", priority="B")["stored"]
    coach.record_race_result(event["id"], status="completed")
    result = coach.record_race_result(event["id"], debrief="   ")
    assert result["stored"]["status"] == "completed"
    assert "status_reverted_note" not in result


def test_unlinking_a_manually_completed_session_with_no_link_does_not_revert():
    """status='completed' set manually (ridden on another app, no Garmin
    link) followed by clear=['linked_activity_id'] must not revert status —
    'linked_activity_id' in cleared is true even though nothing was linked."""
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.update_planned_workout(planned_id, status="completed")
    result = coach.update_planned_workout(planned_id, clear=["linked_activity_id"])
    assert result["planned_workout"]["status"] == "completed"
    assert "status_reverted_note" not in result
    # No link ever existed, so there is nothing for status_kept_note to say
    # either — that note is specifically about a link that did not revert.
    assert "status_kept_note" not in result


def _upcoming_status(event_id):
    return next(e for e in coach.list_events("all")["events"] if e["id"] == event_id)["status"]


def test_zero_finish_time_is_refused():
    # A future date, so the event starts `upcoming` rather than defaulting to
    # `completed` at creation (add_event completes anything already past) —
    # otherwise the assertion below could not tell a real refusal from a
    # status that was `completed` before the call ever ran.
    event = coach.add_event("Club 100", FUTURE_EVENT_DATE, priority="B")["stored"]
    with pytest.raises(coach.CoachError, match="finish_time"):
        coach.record_race_result(event["id"], finish_time=0)
    assert _upcoming_status(event["id"]) == "upcoming"


def test_a_negative_finish_time_is_refused():
    event = coach.add_event("Club 100", FUTURE_EVENT_DATE, priority="B")["stored"]
    with pytest.raises(coach.CoachError, match="finish_time"):
        coach.record_race_result(event["id"], finish_time=-272)
    assert _upcoming_status(event["id"]) == "upcoming"


def test_a_finish_time_of_one_second_is_accepted():
    event = coach.add_event("Club 100", FUTURE_EVENT_DATE, priority="B")["stored"]
    result = coach.record_race_result(event["id"], finish_time=1)
    assert result["stored"]["finish_time_s"] == 1
    assert result["stored"]["status"] == "completed"


def test_capped_rides_do_not_pollute_methods_or_the_mixed_methods_warning():
    """A ride that cannot feed the walk must not feed `methods` either — it
    was scored on its own day and then thrown away by the post-loop filter,
    so `mixed_methods_warning` fired about a ride nothing downstream ever saw."""
    coach.log_ftp(value_watts=266, effective_date="2015-01-01")
    coach.log_hr(threshold_hr=170, effective_date="2015-01-01")
    coach.import_activities([RIDE])  # 2026-07-05, power, inside the window
    hr_only = {k: v for k, v in RIDE.items() if k not in ("avgPower", "normPower")}
    coach.import_activities(
        [
            {
                **hr_only,
                "activityId": 9700,
                "startTimeLocal": "2015-07-05 07:00:00",
                "startTimeGMT": "2015-07-05 05:00:00",
            }
        ]
    )
    form = coach.get_form("2026-07-05", "2026-07-06")
    assert "hr" not in form["methods"]
    assert "mixed_methods_warning" not in form
    assert form.get("unscored", 0) == 0
    assert "1 ride sits more than 3660 days before" in form["runup_capped"]


def test_a_capped_rides_null_tss_does_not_count_as_unscored():
    coach.log_ftp(value_watts=266, effective_date="2015-01-01")
    coach.import_activities([RIDE])  # inside the window, scored
    coach.import_activities(
        [
            {
                "activityId": 9701,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2015-07-05 07:00:00",
                "startTimeGMT": "2015-07-05 05:00:00",
                "duration": 3600.0,
            }
        ]
    )  # no power, no HR — would be unscored if it were walked at all
    form = coach.get_form("2026-07-05", "2026-07-06")
    assert form.get("unscored", 0) == 0
    assert "1 ride sits more than 3660 days before" in form["runup_capped"]


def test_an_implausible_dated_rides_null_tss_does_not_count_as_unscored():
    import sqlite3

    coach.log_ftp(value_watts=266, effective_date="2026-01-01")
    coach.import_activities([RIDE])
    conn = sqlite3.connect(store.db_path())
    conn.execute(
        "INSERT INTO activities (athlete_id, garmin_activity_id, local_date, "
        "start_time_local, source, imported_at) "
        "VALUES (1, '9800', '0001-01-01', '0001-01-01T00:00:00', 'garmin', 'x')"
    )
    conn.commit()
    conn.close()

    form = coach.get_form("2026-07-01", "2026-07-31")
    assert form.get("unscored", 0) == 0
    assert form["excluded_implausible_dates"] == ["0001-01-01"]


def test_agree_handles_consonant_y_verbs():
    """`_agree(1, "carry")` used to read "carrys"."""
    assert coach._agree(1, "carry") == "carries"
    assert coach._agree(2, "carry") == "carry"
    assert coach._agree(1, "sum") == "sums"
    assert coach._agree(3, "sum") == "sum"


def test_the_implausible_note_agrees_with_a_single_ride():
    import sqlite3

    coach.log_ftp(value_watts=266, effective_date="2026-01-01")
    coach.import_activities([RIDE])
    conn = sqlite3.connect(store.db_path())
    conn.execute(
        "INSERT INTO activities (athlete_id, garmin_activity_id, local_date, "
        "start_time_local, duration_s, avg_power, source, imported_at) "
        "VALUES (1, '9600', '0001-01-01', '0001-01-01T00:00:00', 3600, 200, 'garmin', 'x')"
    )
    conn.commit()
    conn.close()

    form = coach.get_form("2026-07-01", "2026-07-31")
    assert form["excluded_implausible_note"] == (
        "1 stored ride carries a date before 1990-01-01 and was left out of the run-up: a "
        "sentinel date would otherwise start the walk two thousand years early. Import refuses "
        "these now; these rows predate that."
    )


def test_the_implausible_note_agrees_with_several_rides():
    import sqlite3

    coach.log_ftp(value_watts=266, effective_date="2026-01-01")
    coach.import_activities([RIDE])
    conn = sqlite3.connect(store.db_path())
    for gid in ("9601", "9602"):
        conn.execute(
            "INSERT INTO activities (athlete_id, garmin_activity_id, local_date, "
            "start_time_local, duration_s, avg_power, source, imported_at) "
            "VALUES (1, ?, '0001-01-01', '0001-01-01T00:00:00', 3600, 200, 'garmin', 'x')",
            (gid,),
        )
    conn.commit()
    conn.close()

    form = coach.get_form("2026-07-01", "2026-07-31")
    assert form["excluded_implausible_note"] == (
        "2 stored rides carry a date before 1990-01-01 and were left out of the run-up: a "
        "sentinel date would otherwise start the walk two thousand years early. Import refuses "
        "these now; these rows predate that."
    )


def test_rpe_can_be_cleared():
    coach.import_activities([RIDE])
    coach.annotate_activity(garmin_activity_id="5001", rpe=7)
    result = coach.annotate_activity(garmin_activity_id="5001", clear=["rpe"])
    assert result["cleared_fields"] == ["rpe"]
    assert result["stored"]["rpe"] is None


def test_clearing_rpe_when_none_is_stored_still_succeeds():
    coach.import_activities([RIDE])
    result = coach.annotate_activity(garmin_activity_id="5001", clear=["rpe"])
    assert result["cleared_fields"] == ["rpe"]
    assert result["stored"]["rpe"] is None


def test_list_activities_limit_of_one_still_works():
    coach.import_activities([RIDE])
    assert coach.list_activities(limit=1)["count"] == 1


@pytest.mark.parametrize("limit", [0, -1])
def test_list_activities_limit_below_one_is_refused(limit):
    with pytest.raises(coach.CoachError, match="limit must be at least 1"):
        coach.list_activities(limit=limit)


# --------------------------------------------------------------------------
# review round 8
# --------------------------------------------------------------------------


def test_non_starting_event_statuses_is_the_training_module_object():
    """Moved to training.py — the cycle-free home for shared vocabulary — and
    re-exported here for out-of-tree importers; everything in-tree now reads
    it from `.training`. This pin is what keeps the re-export honest."""
    assert coach.NON_STARTING_EVENT_STATUSES is training.NON_STARTING_EVENT_STATUSES


def test_clearing_a_legacy_zero_finish_time_keeps_completed_when_no_result_completed_it():
    """A legacy `finish_time_s = 0` — storable by every pre-0.3.0 release,
    before the <= 0 refusal in record_race_result existed — is still a
    retractable value: `clear=['finish_time']` removes it. But the row's
    `completed` was not produced by a result (`pre_result_status` is NULL on
    every row that predates the column), so there is nothing to revert to and
    the status stays, with a note saying why."""
    import sqlite3

    coach.get_profile()  # ensures the schema is migrated before the raw insert below
    conn = sqlite3.connect(store.db_path())
    cursor = conn.execute(
        "INSERT INTO events (athlete_id, name, event_date, status, finish_time_s, "
        "created_at, updated_at) VALUES (1, 'Legacy Race', '2026-06-01', 'completed', 0, "
        "'x', 'x')"
    )
    event_id = cursor.lastrowid
    conn.commit()
    conn.close()

    result = coach.record_race_result(event_id, clear=["finish_time"])
    assert result["stored"]["status"] == "completed"
    assert result["cleared_fields"] == ["finish_time"]
    assert "status_reverted_note" not in result
    assert "status_kept_note" in result


def test_clearing_a_column_that_already_held_nothing_does_not_revert_status():
    """Value just outside the guard: a cleared column that was already NULL
    is not evidence a result was retracted — the existence-probe protection
    the adjacent comment documents must survive `is not None` replacing the
    truthiness test."""
    import sqlite3

    coach.get_profile()  # ensures the schema is migrated before the raw insert below
    conn = sqlite3.connect(store.db_path())
    cursor = conn.execute(
        "INSERT INTO events (athlete_id, name, event_date, status, created_at, updated_at) "
        "VALUES (1, 'Legacy Race', '2026-06-01', 'completed', 'x', 'x')"
    )
    event_id = cursor.lastrowid
    conn.commit()
    conn.close()

    result = coach.record_race_result(event_id, clear=["finish_time"])
    assert result["stored"]["status"] == "completed"
    assert "status_reverted_note" not in result


def test_status_reverted_note_names_only_the_field_actually_cleared():
    """A debrief-only retraction must not claim a finish time and a linked
    ride were cleared too.

    The event date stays `2026-07-05` — the second test below links a ride
    dated `2026-07-05`, and `record_race_result` refuses a wrong-date link —
    so `status="upcoming"` is passed explicitly at creation instead of
    relying on `add_event`'s today-relative default, which would have born
    this event `completed` outright (that date is now in the past) and let
    the round trip this test claims to cover go unexercised. Both status
    changes are asserted directly so the round trip is pinned, not assumed."""
    event = coach.add_event("Club 100", "2026-07-05", priority="B", status="upcoming")["stored"]
    recorded = coach.record_race_result(event["id"], debrief="wrong race")
    assert recorded["stored"]["status"] == "completed"
    result = coach.record_race_result(event["id"], clear=["debrief"])
    assert result["stored"]["status"] == "upcoming"
    note = result["status_reverted_note"]
    assert "debrief" in note
    assert "finish time" not in note
    assert "linked ride" not in note


def test_status_reverted_note_names_every_field_that_was_cleared():
    """See the docstring above: `status="upcoming"` is explicit so the
    initial `record_race_result` call genuinely auto-completes the event
    (rather than finding it already `completed` from `add_event`'s
    today-relative default) and the clear genuinely reverts it."""
    coach.import_activities([RIDE])
    event = coach.add_event("Club 100", "2026-07-05", priority="B", status="upcoming")["stored"]
    recorded = coach.record_race_result(
        event["id"], garmin_activity_id="5001", finish_time="4:32:10", debrief="wrong race"
    )
    assert recorded["stored"]["status"] == "completed"
    result = coach.record_race_result(
        event["id"], clear=["debrief", "finish_time", "linked_activity_id"]
    )
    assert result["stored"]["status"] == "upcoming"
    note = result["status_reverted_note"]
    assert "debrief" in note
    assert "finish time" in note
    assert "linked ride" in note


def test_unlinking_a_pushed_and_auto_completed_session_reverts_status_to_pushed():
    """`link_activity` auto-completes from `pushed` as well as `planned` —
    reverting always to `planned` claimed 'written, not sent anywhere' while
    the workout still sat on the head unit, inviting a duplicate re-push."""
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.update_planned_workout(planned_id, status="pushed", pushed_to="garmin")
    coach.import_activities([RIDE])
    coach.link_activity(planned_id, auto=True)

    result = coach.update_planned_workout(planned_id, clear=["linked_activity_id"])
    assert result["planned_workout"]["status"] == "pushed"
    assert "status_reverted_note" in result
    assert "reverted from completed to pushed" in result["status_reverted_note"]


def test_link_activity_candidate_with_negative_duration_has_no_delta_and_sorts_last():
    """A negative stored duration is a bad datum, not a fast ride — routed
    through _positive the same way compute_activity_load and compare_block
    treat every other stored duration, so a candidate cannot carry a
    confident nonsense duration_delta_s. The importer now stores NULL for
    this input, so this test pins the write-time fold end to end; the
    `_positive` read at the candidate builder is defence for a stored
    negative surviving from a row imported before the fold, pinned
    separately by the legacy-row twin below."""
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.import_activities([RIDE])  # duration 4200s, delta +600s against 3600s planned
    coach.import_activities(
        [
            {
                "activityId": 9900,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-05 09:00:00",
                "startTimeGMT": "2026-07-05 07:00:00",
                "duration": -100,
            }
        ]
    )

    result = coach.link_activity(planned_id, auto=True)
    assert result["linked"] is False
    ids = [candidate["garmin_activity_id"] for candidate in result["candidates"]]
    assert ids == ["5001", "9900"]
    assert "duration_delta_s" in result["candidates"][0]
    assert "duration_delta_s" not in result["candidates"][1]


def test_link_activity_candidate_with_legacy_negative_duration_has_no_delta_and_sorts_last():
    """A row stored before the placeholder-zero fold existed (or restored by
    `import_data`) can still carry a raw negative `duration_s`. The candidate
    builder reads it through `_positive`, the same defence as for a
    freshly-folded NULL."""
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.import_activities([RIDE])  # duration 4200s, delta +600s against 3600s planned
    coach.import_activities(
        [
            {
                "activityId": 9901,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-05 09:00:00",
                "startTimeGMT": "2026-07-05 07:00:00",
                "duration": 3600.0,
            }
        ]
    )
    activities = coach.list_activities()["activities"]
    legacy_id = next(a["id"] for a in activities if a["garmin_activity_id"] == "9901")
    _set_stored_duration(legacy_id, -100)

    result = coach.link_activity(planned_id, auto=True)
    assert result["linked"] is False
    ids = [candidate["garmin_activity_id"] for candidate in result["candidates"]]
    assert ids == ["5001", "9901"]
    assert "duration_delta_s" in result["candidates"][0]
    assert "duration_delta_s" not in result["candidates"][1]


def test_get_form_unscored_warning_wording_excludes_capped_rides():
    """`unscored_warning` used to say 'Counted over every ride up to {last}'
    even though the round-7 capped-runup `continue` already excludes capped
    rides from the count — the wording has to describe what is actually
    counted."""
    coach.log_ftp(value_watts=266, effective_date="2015-01-01")
    coach.import_activities([RIDE])  # 2026-07-05, power, in window and scored
    coach.import_activities(
        [
            {
                "activityId": 9702,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2015-07-05 07:00:00",
                "startTimeGMT": "2015-07-05 05:00:00",
                "duration": 3600.0,
            }
        ]
    )  # capped out of the run-up; would be unscored (no power, no HR) if walked
    coach.import_activities(
        [
            {
                "activityId": 9703,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-06 08:00:00",
                "startTimeGMT": "2026-07-06 06:00:00",
                "duration": 3600.0,
            }
        ]
    )  # in-window, no power, no HR: the one ride actually unscored

    form = coach.get_form("2026-07-05", "2026-07-06")
    assert "runup_capped" in form
    assert form["unscored"] == 1
    assert (
        "Counted over the rides these figures are built from, up to 2026-07-06"
        in form["unscored_warning"]
    )
    assert "every ride" not in form["unscored_warning"]


def test_import_flags_note_explains_no_utc_time():
    """`no_utc_time` (produced when a row has a local start time but no
    start_time_utc) was missing from flags_note even though that column is
    the ordering tiebreak everywhere rides are listed or linked."""
    result = coach.import_activities([{k: v for k, v in RIDE.items() if k != "startTimeGMT"}])
    assert "no_utc_time" in result["flags"][0]["flags"]
    assert "no_utc_time" in result["flags_note"]


def test_list_activities_limit_none_is_refused_as_a_coach_error():
    """`int(None)` raises a bare TypeError, outside _coach's catch tuple —
    unreachable via the MCP schema (which types `limit` as int) but a sharp
    edge for an in-process caller."""
    with pytest.raises(coach.CoachError, match="limit"):
        coach.list_activities(limit=None)
    # Value just outside the guard: a real integer still works.
    coach.import_activities([RIDE])
    assert coach.list_activities(limit=1)["count"] == 1


# --------------------------------------------------------------------------
# review round 9
# --------------------------------------------------------------------------

# --- finding 1: negative/zero power and HR are not measurements, on every
# --- surface that reads a stored activity row, not only compliance_report ---


def test_compute_load_negative_avg_hr_is_null_tss_with_a_reason_and_no_avg_hr():
    coach.log_hr(threshold_hr=170, effective_date="2026-06-01")
    coach.import_activities(
        [
            {
                "activityId": 9801,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-05 08:00:00",
                "duration": 3600.0,
                "averageHR": -150,
            }
        ]
    )
    entry = coach.compute_load(start="2026-01-01")["activities"][0]
    assert entry["tss"] is None
    assert entry["reason"]
    assert entry["avg_hr"] is None


def test_compute_load_negative_avg_power_is_null_tss_not_a_negative_if():
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities(
        [
            {
                "activityId": 9802,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-05 08:00:00",
                "duration": 3600.0,
                "avgPower": -50,
            }
        ]
    )
    entry = coach.compute_load(start="2026-01-01")["activities"][0]
    assert entry["tss"] is None
    assert entry["avg_power"] is None
    assert "intensity_factor" not in entry


def test_list_activities_stored_zero_avg_hr_is_emitted_as_none():
    coach.import_activities(
        [
            {
                "activityId": 9803,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-05 08:00:00",
                "duration": 3600.0,
                "averageHR": 0,
            }
        ]
    )
    entry = coach.list_activities(start="2026-01-01")["activities"][0]
    assert entry["avg_hr"] is None


def test_compliance_report_summary_sentence_drops_a_negative_wattage_claim():
    """The summary sentence must agree with the `actual` dict beside it —
    both already went through `_positive` there, but the sentence read the
    raw column and printed 'rode ... at -50 W'."""
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities(
        [
            {
                "activityId": 9804,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-05 08:00:00",
                "duration": 3600.0,
                "avgPower": -50,
            }
        ]
    )
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.link_activity(planned_id, auto=True)
    report = coach.compliance_report(planned_id)
    summary = report["sentences"][0]
    # The clause covering the *ride* — "at N W" — must be absent; the
    # planned-side clause ("NP 206 W") is unrelated and stays.
    assert "-50" not in summary
    assert "rode 1:00:00." in summary


def test_import_activity_laps_emits_placeholder_power_and_hr_as_none():
    """The lap-level twin of the activity-level guard above: a stored
    `averagePower: 0` / `averageHR: -150` must not be echoed verbatim at the
    `import_activity_laps` display surface, even though `duration_s` — not a
    measured field — stays the stored number."""
    coach.import_activities([RIDE])
    result = coach.import_activity_laps(
        {
            "lapDTOs": [
                {"duration": 600.0, "averagePower": 0, "averageHR": -150},
            ]
        },
        garmin_activity_id="5001",
    )
    lap = result["laps"][0]
    assert lap["avg_power"] is None
    assert lap["avg_hr"] is None
    assert lap["duration_s"] == 600.0


def test_import_activity_laps_still_emits_a_small_positive_power():
    """Just outside the guard: a real (if implausible) small measurement must
    not be eaten by the new `_lap_out` wrapper."""
    coach.import_activities([RIDE])
    result = coach.import_activity_laps(
        {"lapDTOs": [{"duration": 600.0, "averagePower": 1}]},
        garmin_activity_id="5001",
    )
    assert result["laps"][0]["avg_power"] == 1


def test_compliance_report_laps_also_null_out_placeholder_power_and_hr():
    """The same defect, at the `compliance_report` lap surface (coach.py:3297)
    rather than the `import_activity_laps` one."""
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities([RIDE])
    coach.import_activity_laps(
        {
            "lapDTOs": [
                {"duration": 600.0, "averagePower": 0, "averageHR": -150},
            ]
        },
        garmin_activity_id="5001",
    )
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.link_activity(planned_id, auto=True)
    report = coach.compliance_report(planned_id)
    lap = report["laps"][0]
    assert lap["avg_power"] is None
    assert lap["avg_hr"] is None
    assert lap["duration_s"] == 600.0


def test_avg_power_of_one_and_avg_hr_of_thirty_survive_every_surface():
    """Value just outside the guard, checked at the two surfaces above: a
    small positive value is a real (if implausible) measurement and must not
    be eaten by `_positive` anywhere it is emitted."""
    coach.log_ftp(value_watts=266, effective_date="2026-06-01")
    coach.import_activities(
        [
            {
                "activityId": 9805,
                "activityType": {"typeKey": "road_biking"},
                "startTimeLocal": "2026-07-05 08:00:00",
                "duration": 3600.0,
                "avgPower": 1,
            }
        ]
    )
    load_entry = coach.compute_load(start="2026-01-01")["activities"][0]
    assert load_entry["avg_power"] == 1
    assert load_entry["tss"] is not None
    list_entry = coach.list_activities(start="2026-01-01")["activities"][0]
    assert list_entry["avg_power"] == 1


# --- finding 2: the unlink revert records the pre-link status instead of
# --- re-deriving it from pushed_to ---


def _pre_link_status(planned_id):
    import sqlite3

    conn = sqlite3.connect(store.db_path())
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT pre_link_status FROM planned_workouts WHERE id = ?", (planned_id,)
    ).fetchone()
    conn.close()
    return row["pre_link_status"]


def test_pushed_with_no_pushed_to_reverts_to_pushed_not_planned():
    """Probe (a): pushed_to left NULL on a session that really is `pushed`
    used to read as 'never pushed' and revert to `planned`, duplicating the
    re-push risk. Recording the pre-link status at link time removes the
    guess: the column read back is `pre_link_status`, not `pushed_to`."""
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.update_planned_workout(planned_id, status="pushed")
    coach.import_activities([RIDE])
    coach.link_activity(planned_id, auto=True)
    assert _pre_link_status(planned_id) == "pushed"

    result = coach.update_planned_workout(planned_id, clear=["linked_activity_id"])
    assert result["planned_workout"]["status"] == "pushed"
    assert _pre_link_status(planned_id) is None


def test_walked_back_to_planned_after_a_push_reverts_to_planned_not_pushed():
    """Probe (c): pushed_to lingers after a session is deliberately walked
    back to `planned` (it is not clearable) — inferring from pushed_to alone
    would claim the session was still on the platform. `pre_link_status`
    records the status at the moment of THIS link, which is `planned`."""
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.update_planned_workout(planned_id, status="pushed", pushed_to="garmin")
    coach.update_planned_workout(planned_id, status="planned")
    coach.import_activities([RIDE])
    coach.link_activity(planned_id, auto=True)
    assert _pre_link_status(planned_id) == "planned"

    result = coach.update_planned_workout(planned_id, clear=["linked_activity_id"])
    assert result["planned_workout"]["status"] == "planned"


def test_a_legacy_null_record_on_a_completed_link_is_kept_not_inferred():
    """A row with pre_link_status NULL on a completed, linked session — either
    it predates the column, or a hand status write already consumed the
    record — must not fall back to guessing from pushed_to. status stays
    completed and status_kept_note says so, with no 'inferred' text
    anywhere in the response."""
    import sqlite3

    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.import_activities([RIDE])
    coach.link_activity(planned_id, auto=True)
    assert _pre_link_status(planned_id) == "planned"

    conn = sqlite3.connect(store.db_path())
    conn.execute("UPDATE planned_workouts SET pre_link_status = NULL WHERE id = ?", (planned_id,))
    conn.commit()
    conn.close()

    result = coach.update_planned_workout(
        planned_id, pushed_to="garmin", clear=["linked_activity_id"]
    )
    assert result["planned_workout"]["status"] == "completed"
    assert "status_reverted_note" not in result
    assert "status_kept_note" in result
    assert "linked before that was recorded" in result["status_kept_note"]
    assert "inferred" not in json.dumps(result)


def test_unlinking_a_hand_completed_then_linked_session_keeps_completed():
    """Probe (a): status set to completed by hand (ridden on another app),
    then link_activity attaches a ride to it (the else branch — the session
    was already completed, so this cannot be a fresh auto-completion). The
    link never recorded a pre_link_status, so unlinking must keep completed,
    not revert it to planned under a note that falsely claims link_activity
    set it."""
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.update_planned_workout(planned_id, status="completed")
    coach.import_activities([RIDE])
    coach.link_activity(planned_id, activity_id=None, garmin_activity_id="5001")
    assert _pre_link_status(planned_id) is None

    result = coach.update_planned_workout(planned_id, clear=["linked_activity_id"])
    assert result["planned_workout"]["status"] == "completed"
    assert "status_reverted_note" not in result
    assert "status_kept_note" in result
    assert "set by hand" in result["status_kept_note"]


def test_a_hand_status_after_the_link_nulls_the_record_and_unlink_keeps_it():
    """Probe (b): link_activity auto-completes (pre_link_status == 'planned'),
    then the coach hand-sets 'skipped' (nulling the record — a hand status
    write supersedes it) and then hand-sets 'completed' again. Unlinking must
    keep completed and say so, not revert to planned under the false claim
    that link_activity set it."""
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.import_activities([RIDE])
    coach.link_activity(planned_id, auto=True)
    assert _pre_link_status(planned_id) == "planned"

    coach.update_planned_workout(planned_id, status="skipped")
    assert _pre_link_status(planned_id) is None
    coach.update_planned_workout(planned_id, status="completed")

    result = coach.update_planned_workout(planned_id, clear=["linked_activity_id"])
    assert result["planned_workout"]["status"] == "completed"
    assert "status_reverted_note" not in result
    assert "status_kept_note" in result


def test_a_mislink_correction_relink_keeps_the_first_record_and_still_reverts():
    """Value just outside the guard: re-linking an already-completed session
    to a different ride (a mislink correction, link_activity's else branch)
    must not touch the pre_link_status the first link recorded. It is still
    the truth — nothing has set status by hand since — so unlinking still
    reverts, all the way back to the status recorded by the FIRST link."""
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.import_activities([RIDE])
    coach.link_activity(planned_id, auto=True)
    assert _pre_link_status(planned_id) == "planned"

    coach.import_activities(
        [
            {
                "activityId": 5002,
                "activityType": {"typeKey": "virtual_ride"},
                "startTimeLocal": "2026-07-05 09:00:00",
                "startTimeGMT": "2026-07-05 07:00:00",
                "duration": 3600.0,
            }
        ]
    )
    second = next(
        a for a in coach.list_activities()["activities"] if a["garmin_activity_id"] == "5002"
    )
    relinked = coach.link_activity(planned_id, activity_id=second["id"])
    assert relinked["linked"] is True
    assert _pre_link_status(planned_id) == "planned"

    result = coach.update_planned_workout(planned_id, clear=["linked_activity_id"])
    assert result["planned_workout"]["status"] == "planned"
    assert "status_reverted_note" in result
    assert "the status it held before the link" in result["status_reverted_note"]


def test_an_explicit_status_unlink_still_clears_pre_link_status():
    """Verifier NOTE 4: `pre_link_status` used to be cleared only on the
    auto-revert branch, so an unlink that passes `status` explicitly left it
    behind — stale evidence about a link that no longer exists. It must be
    cleared whenever `linked_activity_id` is cleared, explicit status or not."""
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.import_activities([RIDE])
    coach.link_activity(planned_id, auto=True)
    assert _pre_link_status(planned_id) == "planned"

    result = coach.update_planned_workout(planned_id, status="missed", clear=["linked_activity_id"])
    assert result["planned_workout"]["status"] == "missed"
    assert _pre_link_status(planned_id) is None


def test_pre_link_status_is_not_named_in_updated_fields():
    """No read surface exposes `pre_link_status` — it is bookkeeping for the
    next unlink, not a field a caller can look up elsewhere, so it should not
    appear in `updated_fields` even though it is one of the staged columns."""
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.import_activities([RIDE])
    coach.link_activity(planned_id, auto=True)

    result = coach.update_planned_workout(planned_id, clear=["linked_activity_id"])
    assert "pre_link_status" not in result["updated_fields"]
    assert "status" in result["updated_fields"]


# --- finding 3: record_race_result's no_result_left gate must match
# --- retracted_fields' is-not-None test, not fall back to truthiness ---


def test_a_legacy_zero_finish_time_survives_a_debrief_only_clear():
    """A pre-0.3.0 row can carry `finish_time_s = 0` (the `<= 0` refusal did
    not exist yet). Clearing only the debrief must not read the surviving 0
    as 'nothing held' and revert a status that still has a result attached."""
    import sqlite3

    coach.get_profile()  # ensures the schema is migrated before the raw insert below
    conn = sqlite3.connect(store.db_path())
    cursor = conn.execute(
        "INSERT INTO events (athlete_id, name, event_date, status, finish_time_s, debrief, "
        "created_at, updated_at) VALUES (1, 'Legacy Race', '2026-06-01', 'completed', 0, "
        "'wrong race', 'x', 'x')"
    )
    event_id = cursor.lastrowid
    conn.commit()
    conn.close()

    result = coach.record_race_result(event_id, clear=["debrief"])
    assert result["stored"]["status"] == "completed"
    assert result["stored"]["finish_time_s"] == 0
    assert "status_reverted_note" not in result


def test_clearing_every_field_off_the_same_legacy_zero_row_keeps_completed():
    """Just outside the guard: clear every result field, including the zero
    finish_time_s itself. The retraction happens, but no result completed the
    row, so `completed` stays and the response says so."""
    import sqlite3

    coach.get_profile()
    conn = sqlite3.connect(store.db_path())
    cursor = conn.execute(
        "INSERT INTO events (athlete_id, name, event_date, status, finish_time_s, debrief, "
        "created_at, updated_at) VALUES (1, 'Legacy Race', '2026-06-01', 'completed', 0, "
        "'wrong race', 'x', 'x')"
    )
    event_id = cursor.lastrowid
    conn.commit()
    conn.close()

    result = coach.record_race_result(
        event_id, clear=["debrief", "finish_time", "linked_activity_id"]
    )
    assert result["stored"]["status"] == "completed"
    assert "status_reverted_note" not in result
    assert "status_kept_note" in result


# --- finding 6: list_activities' limit coercion ---


def test_list_activities_limit_infinity_is_a_coach_error_not_an_overflow_error():
    with pytest.raises(coach.CoachError, match="limit"):
        coach.list_activities(limit=float("inf"))


def test_list_activities_limit_of_a_non_integral_float_is_refused_with_its_own_value():
    with pytest.raises(coach.CoachError) as exc:
        coach.list_activities(limit=1.9)
    assert "1.9" in str(exc.value)


def test_list_activities_limit_of_true_is_refused_not_silently_one():
    with pytest.raises(coach.CoachError, match="limit"):
        coach.list_activities(limit=True)


def test_list_activities_limit_of_half_reports_the_value_given_not_a_truncated_zero():
    with pytest.raises(coach.CoachError) as exc:
        coach.list_activities(limit=0.5)
    message = str(exc.value)
    assert "0.5" in message
    assert "at least 1, got 0" not in message


def test_list_activities_limit_accepted_shapes_still_work():
    """Just outside every new guard: a plain int, an integral float, and an
    integer string all keep working, and limit=0 stays refused."""
    coach.import_activities([RIDE])
    assert coach.list_activities(limit=1)["count"] == 1
    assert coach.list_activities(limit=10.0)["count"] == 1
    assert coach.list_activities(limit="10")["count"] == 1
    with pytest.raises(coach.CoachError, match="limit must be at least 1"):
        coach.list_activities(limit=0)


# --- round 9 rework: the overflow moved one line down, to `limit + 1` ---


def test_list_activities_limit_just_below_the_sqlite_int64_bound_still_works():
    """Just outside the new upper-bound guard: `limit + 1` must still bind as
    a SQLite INTEGER, so the largest accepted `limit` is 2**63 - 2."""
    coach.import_activities([RIDE])
    assert coach.list_activities(limit=2**63 - 2)["count"] == 1


def test_list_activities_limit_at_the_sqlite_int64_bound_is_a_coach_error():
    with pytest.raises(coach.CoachError) as exc:
        coach.list_activities(limit=2**63 - 1)
    assert str(2**63 - 1) in str(exc.value)


def test_list_activities_limit_far_past_the_sqlite_int64_bound_is_a_coach_error():
    """Mirrors test_nutrition's 400-digit-number probe: an absurdly large int
    is a refusal naming the value, never a bare OverflowError out of sqlite3."""
    huge = 10**20
    with pytest.raises(coach.CoachError) as exc:
        coach.list_activities(limit=huge)
    assert str(huge) in str(exc.value)


# --------------------------------------------------------------------------
# review round 11: what completed an event, and what a push did after the link
# --------------------------------------------------------------------------

PAST_EVENT_DATE = (date.today() - timedelta(days=28)).isoformat()


def _raw_event(**columns):
    """Insert an events row directly — the only way to reach states no current
    write path can produce (legacy zeros, restored text)."""
    import sqlite3

    coach.get_profile()  # ensures the schema is migrated before the raw insert below
    row = {
        "athlete_id": 1,
        "name": "Raw Race",
        "event_date": "2026-06-01",
        "status": "completed",
        "created_at": "x",
        "updated_at": "x",
        **columns,
    }
    conn = sqlite3.connect(store.db_path())
    cursor = conn.execute(
        f"INSERT INTO events ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
        tuple(row.values()),
    )
    conn.commit()
    event_id = cursor.lastrowid
    conn.close()
    return event_id


def _pre_result_status(event_id):
    import sqlite3

    conn = sqlite3.connect(store.db_path())
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT pre_result_status FROM events WHERE id = ?", (event_id,)).fetchone()
    conn.close()
    return row["pre_result_status"]


def test_a_retraction_keeps_a_completion_the_past_date_default_produced():
    """Probe (a): add_event on a past date is born `completed` with no result.
    A result filed and then retracted must not un-complete a race that was
    never completed BY a result — the note claiming it was would be false."""
    event = coach.add_event("Past race", PAST_EVENT_DATE)["stored"]
    assert event["status"] == "completed"
    coach.record_race_result(event["id"], finish_time="3:00:00")
    assert _pre_result_status(event["id"]) is None

    result = coach.record_race_result(event["id"], clear=["finish_time"])
    assert result["stored"]["status"] == "completed"
    assert result["cleared_fields"] == ["finish_time"]
    assert "status_reverted_note" not in result
    assert "status_kept_note" in result
    assert _upcoming_status(event["id"]) == "completed"
    past = coach.list_events(when="past")["events"]
    assert [e["id"] for e in past] == [event["id"]]
    assert coach.list_events(status="upcoming")["events"] == []


def test_a_retraction_keeps_a_completion_written_by_hand():
    """Probe (b): update_event(status='completed') is a coaching decision, not
    the product of a result."""
    event = coach.add_event("Race", FUTURE_EVENT_DATE)["stored"]
    coach.update_event(event["id"], status="completed")
    coach.record_race_result(event["id"], debrief="x")
    result = coach.record_race_result(event["id"], clear=["debrief"])
    assert result["stored"]["status"] == "completed"
    assert "status_reverted_note" not in result
    assert "status_kept_note" in result


def test_an_explicit_completed_beside_a_result_still_records_the_revert_point():
    """Probe (c), rewritten: an explicit `completed` that arrives WITH a result
    is the same completion the auto-complete would have written, so the
    retraction must still be able to undo it — and must not claim no result
    completed it."""
    event = coach.add_event("Race", FUTURE_EVENT_DATE, priority="A")["stored"]
    recorded = coach.record_race_result(event["id"], finish_time="4:00:00", status="completed")
    assert recorded["stored"]["status"] == "completed"
    assert _pre_result_status(event["id"]) == "upcoming"

    result = coach.record_race_result(event["id"], clear=["finish_time"])
    assert result["stored"]["status"] == "upcoming"
    assert "status_reverted_note" in result
    assert "reverted from completed to upcoming" in result["status_reverted_note"]
    assert "status_kept_note" not in result
    assert coach.list_events()["next_a_event"]["id"] == event["id"]
    assert _pre_result_status(event["id"]) is None


def test_a_redundant_completed_on_an_already_result_completed_event_keeps_the_record():
    event = coach.add_event("Race", FUTURE_EVENT_DATE)["stored"]
    coach.record_race_result(event["id"], finish_time="4:00:00")
    assert _pre_result_status(event["id"]) == "upcoming"
    coach.record_race_result(event["id"], debrief="x", status="completed")
    assert _pre_result_status(event["id"]) == "upcoming"

    result = coach.record_race_result(
        event["id"], clear=["debrief", "finish_time", "linked_activity_id"]
    )
    assert result["stored"]["status"] == "upcoming"
    assert "status_reverted_note" in result
    assert "status_kept_note" not in result


def test_a_result_with_a_non_completed_status_nulls_the_record():
    event = coach.add_event("Race", FUTURE_EVENT_DATE)["stored"]
    recorded = coach.record_race_result(event["id"], finish_time="4:00:00", status="abandoned")
    assert recorded["stored"]["status"] == "abandoned"
    assert _pre_result_status(event["id"]) is None

    result = coach.record_race_result(event["id"], clear=["finish_time"])
    assert result["stored"]["status"] == "abandoned"
    assert "status_reverted_note" not in result
    assert "status_kept_note" not in result


def test_a_status_only_call_is_a_hand_write_even_on_record_race_result():
    """Just outside: `status` with no result is not a completion a result
    produced, so the later retraction keeps it and says why — without claiming
    something the record cannot know."""
    event = coach.add_event("Race", FUTURE_EVENT_DATE)["stored"]
    coach.record_race_result(event["id"], status="completed")
    assert _pre_result_status(event["id"]) is None
    # Already completed, so no auto-complete: the record stays NULL.
    coach.record_race_result(event["id"], finish_time="4:00:00")
    assert _pre_result_status(event["id"]) is None

    result = coach.record_race_result(event["id"], clear=["finish_time"])
    assert result["stored"]["status"] == "completed"
    assert "status_reverted_note" not in result
    note = result["status_kept_note"]
    assert "no recorded pre-result status" in note
    assert "no result completed it" not in note


def test_a_result_that_auto_completed_an_upcoming_event_is_fully_undone_by_retraction():
    """The one completion a retraction may undo: a result took the event from
    `upcoming` to `completed`, and every part of that result is now gone."""
    event = coach.add_event("Race", FUTURE_EVENT_DATE)["stored"]
    assert event["status"] == "upcoming"
    recorded = coach.record_race_result(event["id"], finish_time="4:00:00", debrief="x")
    assert recorded["stored"]["status"] == "completed"
    assert _pre_result_status(event["id"]) == "upcoming"

    result = coach.record_race_result(
        event["id"], clear=["debrief", "finish_time", "linked_activity_id"]
    )
    assert result["stored"]["status"] == "upcoming"
    assert "status_reverted_note" in result
    assert "status_kept_note" not in result
    assert result["cleared_fields"] == ["debrief", "finish_time", "linked_activity_id"]
    assert set(result["updated_fields"]) == {
        "debrief",
        "finish_time",
        "linked_activity_id",
        "status",
    }
    assert _pre_result_status(event["id"]) is None


def test_a_hand_status_between_the_result_and_the_retraction_consumes_the_record():
    """Just outside: the result completed it, then somebody wrote `completed`
    by hand. The hand write is the last word, so the retraction keeps it."""
    event = coach.add_event("Race", FUTURE_EVENT_DATE)["stored"]
    coach.record_race_result(event["id"], finish_time="4:00:00", debrief="x")
    assert _pre_result_status(event["id"]) == "upcoming"
    coach.update_event(event["id"], status="completed")
    assert _pre_result_status(event["id"]) is None

    result = coach.record_race_result(event["id"], clear=["debrief", "finish_time"])
    assert result["stored"]["status"] == "completed"
    assert "status_reverted_note" not in result
    assert "status_kept_note" in result


def test_a_partial_retraction_leaves_completed_and_says_nothing_either_way():
    event = coach.add_event("Race", FUTURE_EVENT_DATE)["stored"]
    coach.record_race_result(event["id"], finish_time="4:00:00", debrief="x")
    result = coach.record_race_result(event["id"], clear=["debrief"])
    assert result["stored"]["status"] == "completed"
    assert "status_reverted_note" not in result
    assert "status_kept_note" not in result
    assert _pre_result_status(event["id"]) == "upcoming"


def test_pre_result_status_is_not_a_read_surface_field():
    event = coach.add_event("Race", FUTURE_EVENT_DATE)["stored"]
    assert "pre_result_status" not in event
    recorded = coach.record_race_result(event["id"], finish_time="4:00:00")
    assert _pre_result_status(event["id"]) == "upcoming"
    assert "pre_result_status" not in recorded["updated_fields"]
    assert "pre_result_status" not in json.dumps(recorded)
    assert "pre_result_status" not in json.dumps(coach.list_events())
    updated = coach.update_event(event["id"], status="completed")
    assert "pre_result_status" not in updated["updated_fields"]
    assert "pre_result_status" not in json.dumps(updated)


def test_record_race_result_reports_the_parameter_the_caller_passed():
    event = coach.add_event("Race", FUTURE_EVENT_DATE)["stored"]
    result = coach.record_race_result(event["id"], finish_time="4:00:00")
    assert result["updated_fields"] == ["finish_time", "status"]


# --- finding 4: a stored finish time the read surface cannot render ---


def test_a_negative_legacy_finish_time_is_reported_raw_and_not_rendered():
    event_id = _raw_event(finish_time_s=-60)
    entry = next(e for e in coach.list_events()["events"] if e["id"] == event_id)
    assert entry["finish_time_s"] == -60
    assert "finish_time" not in entry


def test_a_text_finish_time_does_not_take_the_read_surface_down():
    event_id = _raw_event(finish_time_s="1:02:03", event_date="2026-06-01")
    entry = next(e for e in coach.list_events()["events"] if e["id"] == event_id)
    assert "finish_time" not in entry
    week = coach.get_week("2026-05-30", "2026-06-02")
    assert [e["id"] for e in week["events"]] == [event_id]


def test_a_write_on_a_text_finish_time_row_answers_what_it_wrote():
    """The projection used to run after the commit, so a restored text value
    made a successful write report a refusal."""
    event_id = _raw_event(finish_time_s="1:02:03")
    result = coach.record_race_result(event_id, debrief="felt strong")
    assert result["updated_fields"] == ["debrief"]
    assert result["stored"]["debrief"] == "felt strong"
    assert "finish_time" not in result["stored"]
    updated = coach.update_event(event_id, note="hilly")
    assert updated["updated_fields"] == ["note"]


def _corrupt_planned(planned_id: int, column: str, value: str) -> None:
    import sqlite3

    conn = sqlite3.connect(store.db_path())
    conn.execute(f"UPDATE planned_workouts SET {column} = ? WHERE id = ?", (value, planned_id))
    conn.commit()
    conn.close()


def _raw_planned(planned_id: int) -> tuple:
    import sqlite3

    conn = sqlite3.connect(store.db_path())
    row = conn.execute(
        "SELECT status, linked_activity_id, pre_link_status, note FROM planned_workouts "
        "WHERE id = ?",
        (planned_id,),
    ).fetchone()
    conn.close()
    return row


def test_a_link_that_cannot_report_itself_does_not_commit():
    """The planned-workout summary used to be built after the block committed,
    so a restored corrupt `spec_json` made a completed link report a refusal —
    the session linked and completed while the caller was told nothing happened."""
    coach.import_activities([RIDE])
    planned = _a_planned_workout_id()
    _corrupt_planned(planned, "spec_json", "{oops")
    activity_id = coach.list_activities()["activities"][0]["id"]
    with pytest.raises(json.JSONDecodeError):
        coach.link_activity(planned, activity_id=activity_id)
    assert _raw_planned(planned) == ("planned", None, None, None)


def test_an_update_that_cannot_report_itself_does_not_commit():
    planned = _a_planned_workout_id()
    _corrupt_planned(planned, "warnings_json", "[oops")
    with pytest.raises(json.JSONDecodeError):
        coach.update_planned_workout(planned, note="hilly")
    assert _raw_planned(planned) == ("planned", None, None, None)


def test_an_unlink_that_cannot_report_itself_does_not_revert():
    """The worst shape of it: the revert committed and its `status_reverted_note`
    never reached the caller."""
    coach.import_activities([RIDE])
    planned = _a_planned_workout_id()
    activity_id = coach.list_activities()["activities"][0]["id"]
    coach.link_activity(planned, activity_id=activity_id)
    _corrupt_planned(planned, "spec_json", "{oops")
    with pytest.raises(json.JSONDecodeError):
        coach.update_planned_workout(planned, clear=["linked_activity_id"])
    assert _raw_planned(planned) == ("completed", activity_id, "planned", None)


def test_a_finish_time_of_one_second_renders_and_zero_does_not():
    one = _raw_event(finish_time_s=1, name="One")
    zero = _raw_event(finish_time_s=0, name="Zero")
    entries = {e["id"]: e for e in coach.list_events()["events"]}
    assert entries[one]["finish_time"] == "00:01"
    assert "finish_time" not in entries[zero]


def test_a_non_finite_or_sub_second_finish_time_is_reported_raw_and_never_rendered():
    """`inf` used to raise OverflowError out of every listing of the row, and
    `int(0.5)` is 0, which rendered a positive value as a zero-length finish.
    Both are only reachable through a restore. A non-finite raw value is
    reported as None — reported raw, it serialised as `Infinity`, not JSON —
    while a finite one is still reported as stored."""
    inf = _raw_event(finish_time_s=float("inf"), name="Inf")
    half = _raw_event(finish_time_s=0.5, name="Half")
    entries = {e["id"]: e for e in coach.list_events()["events"]}
    assert "finish_time" not in entries[inf]
    assert entries[inf]["finish_time_s"] is None
    assert "finish_time" not in entries[half]
    assert entries[half]["finish_time_s"] == 0.5
    week = coach.get_week("2026-05-30", "2026-06-02")
    assert {e["id"] for e in week["events"]} >= {inf, half}
    result = coach.record_race_result(inf, debrief="felt strong")
    assert result["updated_fields"] == ["debrief"]


# --- finding 5: a push written after the link is not "never sent" ---


def _linked_planned_id():
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.import_activities([RIDE])
    coach.link_activity(planned_id, auto=True)
    assert _pre_link_status(planned_id) == "planned"
    return planned_id


def test_a_push_written_after_the_link_reverts_to_pushed_one_call():
    planned_id = _linked_planned_id()
    result = coach.update_planned_workout(
        planned_id, pushed_to="garmin", clear=["linked_activity_id"]
    )
    assert result["planned_workout"]["status"] == "pushed"
    assert "reverted from completed to pushed" in result["status_reverted_note"]
    assert "same way link_activity set it" not in result["status_reverted_note"]
    assert _pre_link_status(planned_id) is None


def test_a_push_written_after_the_link_reverts_to_pushed_two_calls():
    planned_id = _linked_planned_id()
    coach.update_planned_workout(planned_id, pushed_to="garmin")
    assert _pre_link_status(planned_id) == "pushed"
    result = coach.update_planned_workout(planned_id, clear=["linked_activity_id"])
    assert result["planned_workout"]["status"] == "pushed"
    assert "reverted from completed to pushed" in result["status_reverted_note"]
    assert "same way link_activity set it" not in result["status_reverted_note"]
    assert _pre_link_status(planned_id) is None


def test_a_push_present_before_the_link_still_reverts_to_planned():
    """Just outside: `pushed_to` written before the link, with the status still
    `planned`, is not a push after the link — no record is upgraded."""
    saved = coach.save_planned_workouts([{"spec": SPEC, "scheduled_date": "2026-07-05"}])
    planned_id = saved["planned_workouts"][0]["id"]
    coach.update_planned_workout(planned_id, pushed_to="garmin")
    coach.import_activities([RIDE])
    coach.link_activity(planned_id, auto=True)
    assert _pre_link_status(planned_id) == "planned"
    result = coach.update_planned_workout(planned_id, clear=["linked_activity_id"])
    assert result["planned_workout"]["status"] == "planned"
    assert "reverted from completed to planned" in result["status_reverted_note"]


def test_a_pushed_to_write_with_an_explicit_status_does_not_upgrade_the_record():
    planned_id = _linked_planned_id()
    coach.update_planned_workout(planned_id, status="skipped", pushed_to="garmin")
    assert _pre_link_status(planned_id) is None


def test_a_pushed_to_write_with_no_record_to_upgrade_changes_nothing():
    planned_id = _linked_planned_id()
    import sqlite3

    conn = sqlite3.connect(store.db_path())
    conn.execute("UPDATE planned_workouts SET pre_link_status = NULL WHERE id = ?", (planned_id,))
    conn.commit()
    conn.close()
    coach.update_planned_workout(planned_id, pushed_to="garmin")
    assert _pre_link_status(planned_id) is None


# --------------------------------------------------------------------------
# every update tool answers in the caller's own vocabulary
# --------------------------------------------------------------------------

_SKYR_ROW = {
    "name": "Skyr nature 0%",
    "aliases": ["skyr"],
    "kcal_100g": 63,
    "protein_100g": 11,
    "fiber_100g": 0,
    "default_portion_g": 200,
}
#: `update_ingredient` takes its field names as `**changes`, so its signature
#: cannot name them: the required macros and the state and flag that are not
#: clearable, on top of the clearable ones.
_INGREDIENT_CHANGE_NAMES = {
    "kcal_100g",
    "protein_100g",
    "fiber_100g",
    "state",
    "counts_toward_protein",
}


def _case_update_profile(clear):
    if clear:
        coach.update_profile(constraints="knee")
        return coach.update_profile, coach.update_profile(clear=["constraints"])
    return coach.update_profile, coach.update_profile(height_cm=180)


def _case_update_event(clear):
    event = coach.add_event("Race", FUTURE_EVENT_DATE, note="flat")["stored"]
    if clear:
        return coach.update_event, coach.update_event(event["id"], clear=["note"])
    return coach.update_event, coach.update_event(event["id"], note="hilly")


def _case_record_race_result(clear):
    event = coach.add_event("Race", FUTURE_EVENT_DATE, status="upcoming")["stored"]
    if clear:
        coach.record_race_result(event["id"], finish_time="4:00:00")
        result = coach.record_race_result(event["id"], clear=["finish_time"])
        assert result["cleared_fields"] == ["finish_time"]
        return coach.record_race_result, result
    return coach.record_race_result, coach.record_race_result(
        event["id"], finish_time="4:00:00", debrief="x"
    )


def _case_annotate_activity(clear):
    coach.import_activities([RIDE])
    if clear:
        coach.annotate_activity(garmin_activity_id="5001", rpe=7)
        return coach.annotate_activity, coach.annotate_activity(
            garmin_activity_id="5001", clear=["rpe"]
        )
    return coach.annotate_activity, coach.annotate_activity(garmin_activity_id="5001", rpe=7)


def _case_update_planned_workout(clear):
    pid = _a_planned_workout_id()
    if clear:
        coach.update_planned_workout(pid, note="x")
        return coach.update_planned_workout, coach.update_planned_workout(pid, clear=["note"])
    return coach.update_planned_workout, coach.update_planned_workout(pid, spec=SPEC)


def _case_update_ingredient(clear):
    nutrition.add_ingredients([{**_SKYR_ROW, "note": "weigh it"}])
    if clear:
        return nutrition.update_ingredient, nutrition.update_ingredient(name="skyr", clear=["note"])
    return nutrition.update_ingredient, nutrition.update_ingredient(
        name="skyr", new_name="Skyr", kcal_100g=64
    )


def _case_edit_log_entry(clear):
    nutrition.add_ingredients([_SKYR_ROW])
    logged = nutrition.log_food(
        [{"ingredient": "skyr", "grams": 200, "note": "tub"}], log_date="2026-08-24"
    )
    entry_id = logged["entries"][0]["id"]
    if clear:
        return nutrition.edit_log_entry, nutrition.edit_log_entry(entry_id, clear=["note"])
    return nutrition.edit_log_entry, nutrition.edit_log_entry(entry_id, portions=2)


_UPDATE_CASES = {
    "update_profile": (_case_update_profile, coach.CLEARABLE_PROFILE_FIELDS, set()),
    "update_event": (_case_update_event, coach.CLEARABLE_EVENT_FIELDS, set()),
    "record_race_result": (_case_record_race_result, coach.CLEARABLE_RESULT_FIELDS, set()),
    "annotate_activity": (_case_annotate_activity, coach.CLEARABLE_ACTIVITY_FIELDS, set()),
    "update_planned_workout": (
        _case_update_planned_workout,
        coach.CLEARABLE_PLANNED_FIELDS,
        set(),
    ),
    "update_ingredient": (
        _case_update_ingredient,
        nutrition.CLEARABLE_INGREDIENT_FIELDS,
        _INGREDIENT_CHANGE_NAMES,
    ),
    "edit_log_entry": (_case_edit_log_entry, nutrition.CLEARABLE_LOG_ENTRY_FIELDS, set()),
}


@pytest.mark.parametrize("clear", [False, True], ids=["change", "clear"])
@pytest.mark.parametrize("tool", sorted(_UPDATE_CASES))
def test_every_update_tools_updated_fields_is_in_the_callers_vocabulary(tool, clear):
    """A response that names a storage column (`spec_json`, `finish_time_s`,
    `name_key`, `kcal`) names something the caller never passed and cannot
    hand back to `clear`. Both `updated_fields` and `cleared_fields` must be
    parameters of the tool, clearable names, or (for `**changes`) the field
    names that tool accepts."""
    build, clearable, extra = _UPDATE_CASES[tool]
    fn, result = build(clear)
    vocabulary = set(inspect.signature(fn).parameters) | set(clearable) | extra
    assert result["updated_fields"] or clear
    assert set(result["updated_fields"]) <= vocabulary
    assert set(result.get("cleared_fields", [])) <= vocabulary


# --------------------------------------------------------------------------
# review round 12: the finish-time vocabulary, and a v7-era completion
# --------------------------------------------------------------------------


def test_finish_time_is_the_one_name_for_the_value_and_the_clear():
    event = coach.add_event("Race", FUTURE_EVENT_DATE)["stored"]
    recorded = coach.record_race_result(event["id"], finish_time="4:00:00", debrief="x")
    assert set(recorded["updated_fields"]) == {"debrief", "finish_time", "status"}

    # Only the time is cleared, so the debrief keeps the event completed.
    result = coach.record_race_result(event["id"], clear=["finish_time"])
    assert result["cleared_fields"] == ["finish_time"]
    assert result["updated_fields"] == ["finish_time"]
    assert result["stored"]["finish_time_s"] is None
    assert "finish_time_s" not in json.dumps(result["cleared_fields"] + result["updated_fields"])


def test_the_storage_column_name_is_still_accepted_as_a_clear_alias():
    event = coach.add_event("Race", FUTURE_EVENT_DATE)["stored"]
    coach.record_race_result(event["id"], finish_time="4:00:00", debrief="x")
    result = coach.record_race_result(event["id"], clear=["finish_time_s"])
    assert result["cleared_fields"] == ["finish_time"]
    assert result["updated_fields"] == ["finish_time"]
    assert result["stored"]["finish_time_s"] is None

    # A bare string folds too, and both spellings together report the field once.
    coach.record_race_result(event["id"], finish_time="4:00:00")
    both = coach.record_race_result(event["id"], clear=["finish_time", "finish_time_s"])
    assert both["cleared_fields"] == ["finish_time"]
    coach.record_race_result(event["id"], finish_time="4:00:00")
    bare = coach.record_race_result(event["id"], clear="finish_time_s")
    assert bare["cleared_fields"] == ["finish_time"]


def test_an_unknown_result_clear_name_lists_the_callers_vocabulary():
    event = coach.add_event("Race", FUTURE_EVENT_DATE)["stored"]
    with pytest.raises(coach.CoachError) as exc:
        coach.record_race_result(event["id"], clear=["finish_tim"])
    assert "['debrief', 'finish_time', 'linked_activity_id']" in str(exc.value)
    assert "finish_time_s" not in str(exc.value)


@pytest.mark.parametrize("spelling", ["finish_time", "finish_time_s"])
def test_a_finish_time_value_beside_its_clear_is_the_both_given_refusal(spelling):
    event = coach.add_event("Race", FUTURE_EVENT_DATE)["stored"]
    with pytest.raises(coach.CoachError, match="both a new value and a request to clear"):
        coach.record_race_result(event["id"], finish_time="4:00:00", clear=[spelling])
    assert coach.list_events()["events"][0]["status"] == "upcoming"


def test_a_v7_era_result_completion_reverts_after_migration_9(tmp_path, monkeypatch):
    """A row completed by a result under v8 reads NULL there. Migration 9
    backfills it, so the retraction that used to keep `completed` reverts."""
    import sqlite3

    path = tmp_path / "v8" / "coach.db"
    path.parent.mkdir()
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    store.schema_version(conn)
    for version, statements in store.MIGRATIONS[:8]:
        for statement in statements():
            conn.execute(statement)
        conn.execute(
            "INSERT INTO schema_version (version, applied_at) VALUES (?, '2026-01-01T00:00:00Z')",
            (version,),
        )
    created = "2026-05-01T10:00:00Z"
    conn.execute(
        "INSERT INTO events (athlete_id, name, event_date, priority, status, finish_time_s, "
        "created_at, updated_at) VALUES (1, 'Race', ?, 'A', 'completed', 14400, ?, ?)",
        (FUTURE_EVENT_DATE, created, created),
    )
    event_id = conn.execute("SELECT id FROM events").fetchone()[0]
    conn.close()
    monkeypatch.setenv(store.ENV_DB_PATH, str(path))

    assert coach.list_events()["next_a_event"] is None  # completed: not upcoming
    result = coach.record_race_result(event_id, clear=["finish_time"])
    assert result["stored"]["status"] == "upcoming"
    assert "status_reverted_note" in result
    assert coach.list_events()["next_a_event"]["id"] == event_id


def _pre_v9_result_export(schema_version, event_date=None):
    """An export of a result-completed A-race as an old install wrote it: the
    revert record NULL (migration 8 could not have recorded it for a v7-era
    row), stamped with the given schema version (None removes the key)."""
    event = coach.add_event("Race", FUTURE_EVENT_DATE, priority="A")["stored"]
    coach.record_race_result(event["id"], finish_time="4:00:00")
    export = coach.export_data()["data"]
    row = export["tables"]["events"][0]
    assert row["pre_result_status"] == "upcoming"
    row["pre_result_status"] = None
    if event_date is not None:
        row["event_date"] = event_date
    if schema_version is None:
        del export["schema_version"]
    else:
        export["schema_version"] = schema_version
    return event["id"], export


def test_restoring_a_pre_v9_export_backfills_the_revert_record():
    """Export on the old install, restore on the new one: the rows arrive
    verbatim after open_db() has migrated, so migration 9 never sees them. The
    restore must apply the same backfill or upgrade and restore disagree."""
    event_id, export = _pre_v9_result_export(8)
    coach.import_data(export, force=True)
    assert _pre_result_status(event_id) == "upcoming"

    result = coach.record_race_result(event_id, clear=["finish_time"])
    assert result["stored"]["status"] == "upcoming"
    assert "status_reverted_note" in result
    assert "status_kept_note" not in result
    assert coach.list_events()["next_a_event"]["id"] == event_id


def test_restoring_a_v9_export_keeps_its_nulls_meaningful():
    """Just outside: a v9 export's NULL already means "no recorded pre-result
    status" (a hand completion, say) and must not be re-attributed."""
    event_id, export = _pre_v9_result_export(9)
    coach.import_data(export, force=True)
    assert _pre_result_status(event_id) is None

    result = coach.record_race_result(event_id, clear=["finish_time"])
    assert result["stored"]["status"] == "completed"
    assert "status_kept_note" in result
    assert "status_reverted_note" not in result
    assert coach.list_events()["next_a_event"] is None


def test_restoring_an_export_with_no_schema_version_is_backfilled():
    event_id, export = _pre_v9_result_export(None)
    coach.import_data(export, force=True)
    assert _pre_result_status(event_id) == "upcoming"


def test_restoring_a_pre_v9_export_leaves_a_past_date_default_unattributed():
    """Just outside the date boundary: an event dated before its creation date
    is the past-date default or a hand write, neither revertible."""
    event_id, export = _pre_v9_result_export(8, event_date="2020-01-01")
    coach.import_data(export, force=True)
    assert _pre_result_status(event_id) is None

    result = coach.record_race_result(event_id, clear=["finish_time"])
    assert result["stored"]["status"] == "completed"
    assert "status_kept_note" in result


# --- review round 12, finding 4b: import_activity_laps projected after the commit ---


def _lap_count(activity_id: int) -> int:
    import sqlite3

    conn = sqlite3.connect(store.db_path())
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM activity_laps WHERE activity_id = ?", (activity_id,)
        ).fetchone()[0]
    finally:
        conn.close()


def test_import_activity_laps_on_an_infinite_ride_duration_reports_no_usable_duration():
    """A restored `inf` duration must read as unknown, not raise out of `round()` after the
    laps were already committed."""
    coach.import_activities([RIDE])
    activity_id = coach.list_activities()["activities"][0]["id"]
    _set_stored_duration(activity_id, float("inf"))

    result = coach.import_activity_laps(LAPS, garmin_activity_id="5001")
    assert "carries no usable duration" in result["duration_check"]
    assert "warning" not in result
    assert result["stored_laps"] == 8
    assert result["lap_total_seconds"] == 4200
    assert isinstance(result["lap_total_seconds"], int)


@pytest.mark.parametrize("failing", ["_lap_out", "_plural"])
def test_a_failed_lap_projection_rolls_the_replace_back(monkeypatch, failing):
    """`_lap_out` projects the stored rows; `_plural` builds the `duration_check` text, which
    ran after the transaction closed — a failure there reported a refusal for laps the
    database already held (or, under `replace`, had already lost)."""
    coach.import_activities([RIDE])
    activity_id = coach.list_activities()["activities"][0]["id"]
    coach.import_activity_laps({"lapDTOs": LAPS["lapDTOs"][:2]}, garmin_activity_id="5001")
    assert _lap_count(activity_id) == 2

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    with monkeypatch.context() as patch:
        patch.setattr(coach, failing, boom)
        with pytest.raises(RuntimeError, match="boom"):
            coach.import_activity_laps(
                {"lapDTOs": LAPS["lapDTOs"][:3]}, garmin_activity_id="5001", replace=True
            )
    # The DELETE and the three INSERTs went back together: the earlier two laps survive.
    assert _lap_count(activity_id) == 2

    result = coach.import_activity_laps(
        {"lapDTOs": LAPS["lapDTOs"][:3]}, garmin_activity_id="5001", replace=True
    )
    assert result["stored_laps"] == 3
    assert _lap_count(activity_id) == 3
