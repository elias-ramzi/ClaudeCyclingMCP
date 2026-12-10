"""Cuisine, the web UI: its routes, its guard, and the plate preview it is built on.

Offline and hermetic like the rest of the suite: Starlette's TestClient on a
scratch database, and a stub in place of the Agent SDK.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

pytest.importorskip("starlette")
pytest.importorskip("httpx")

from starlette.testclient import TestClient

from cycling_mcp import coach, nutrition, server, store
from cycling_mcp.web import auth
from cycling_mcp.web.app import CSP, OPERATIONS, Settings, create_app
from cycling_mcp.web.chat import (
    ALLOWED_TOOLS,
    WRITE_TOOLS,
    build_options,
    system_prompt,
    tool_result_event,
)

DAY = "2026-08-24"
HEADERS = {"x-cuisine": "1"}
SKYR = {
    "name": "skyr",
    "kcal_100g": 63,
    "protein_100g": 11,
    "fiber_100g": 0,
    "default_portion_g": 150,
}
RICE = {"name": "riz cuit", "kcal_100g": 130, "protein_100g": 2.7, "fiber_100g": 0.4}


@pytest.fixture(autouse=True)
def database(tmp_path, monkeypatch):
    monkeypatch.setenv(store.ENV_DB_PATH, str(tmp_path / "coach.db"))
    return tmp_path / "coach.db"


@pytest.fixture
def athlete():
    coach.update_profile(height_cm=178, birth_year=1995, gender="male")
    coach.log_weight(value_kg=72.0, effective_date="2026-08-01")
    nutrition.add_ingredients([SKYR, RICE])


@pytest.fixture
def client():
    return TestClient(create_app(), base_url="http://127.0.0.1")


def op(client, operation, /, **body):
    response = client.post(f"/api/{operation}", json=body, headers=HEADERS)
    return response.status_code, response.json()


# ---- estimate_items -------------------------------------------------------


def test_estimate_items_previews_without_writing(athlete):
    preview = nutrition.estimate_items(
        [{"ingredient": "skyr", "portions": 1}, {"ingredient": "riz cuit", "grams": 200}]
    )
    assert preview["stored"] is False
    assert [item["grams"] for item in preview["items"]] == [150.0, 200.0]
    assert preview["totals"]["kcal"] == round(63 * 1.5 + 130 * 2, 1)
    assert nutrition.day_summary(DAY)["entry_count"] == 0


def test_estimate_items_agrees_with_what_log_food_stores(athlete):
    entries = [{"ingredient": "riz cuit", "grams": 175}, {"label": "tarte", "kcal": 320}]
    preview = nutrition.estimate_items(entries, date_str=DAY)
    logged = nutrition.log_food(entries, log_date=DAY, slot="dinner")
    assert preview["totals"]["kcal"] == logged["day"]["totals"]["kcal"]
    assert [i["kcal"] for i in preview["items"]] == [e["kcal"] for e in logged["entries"]]


def test_estimate_items_reports_a_refused_item_and_totals_the_rest(athlete):
    preview = nutrition.estimate_items(
        [{"ingredient": "riz cuit", "grams": 100}, {"ingredient": "pâtes", "grams": 100}]
    )
    assert [item["index"] for item in preview["items"]] == [0]
    assert preview["unresolved"][0]["index"] == 1
    assert "pâtes" in preview["unresolved"][0]["error"]
    assert preview["totals"]["kcal"] == 130.0


def test_estimate_items_gives_the_subtraction_when_targets_exist(athlete):
    nutrition.confirm_targets(date_str=DAY, kcal=2400, protein_g=150, fiber_g=30)
    nutrition.log_food([{"ingredient": "skyr", "grams": 300}], log_date=DAY, slot="breakfast")
    preview = nutrition.estimate_items([{"ingredient": "riz cuit", "grams": 200}], date_str=DAY)
    before, after = preview["remaining_before"], preview["remaining_after"]
    assert before["kcal"] == (2400 - 189)
    assert after["kcal"] == round(before["kcal"] - 260, 1)
    assert after["protein_g"] == round(before["protein_g"] - 5.4, 1)


def test_estimate_items_without_targets_says_so_rather_than_inventing_a_remainder(athlete):
    preview = nutrition.estimate_items([{"ingredient": "riz cuit", "grams": 200}], date_str=DAY)
    assert preview["remaining_before"] is None
    assert preview["remaining_after"] is None


def test_estimate_items_refuses_a_non_list():
    with pytest.raises(nutrition.NutritionError):
        nutrition.estimate_items({"ingredient": "riz cuit"})


def test_the_estimate_meal_tool_wraps_estimate_items(athlete):
    out = json.loads(server.estimate_meal(items=[{"ingredient": "riz cuit", "grams": 100}]))
    assert out["ok"] is True and out["totals"]["kcal"] == 130.0


# ---- routes ---------------------------------------------------------------


def test_every_operation_reaches_its_function(client, athlete):
    status, day = op(client, "day_summary", date_str=DAY)
    assert status == 200 and day["ok"] and day["date"] == DAY
    status, logged = op(
        client, "log_food", entries=[{"ingredient": "skyr", "portions": 2}], log_date=DAY
    )
    assert logged["ok"] and logged["logged"] == 1
    _, edited = op(client, "edit_log_entry", entry_id=logged["entries"][0]["id"], grams=100)
    assert edited["ok"]
    _, found = op(client, "search_ingredients", query="sky")
    assert found["matches"][0]["name"] == "skyr"
    _, weight = op(client, "log_weight", value_kg=71.5, effective_date=DAY)
    assert weight["ok"] and weight["stored"]["value_kg"] == 71.5


def test_a_refusal_comes_back_in_the_mcp_shape(client, athlete):
    _, result = op(client, "edit_log_entry", entry_id=999_999, grams=10)
    assert result["ok"] is False and result["error"]


def test_the_page_cannot_choose_the_athlete(client, athlete):
    status, result = op(client, "day_summary", athlete_id=2)
    assert status == 400 and "athlete_id" in result["error"]


def test_an_unknown_argument_is_refused_by_name_not_a_crash(client):
    status, result = op(client, "day_summary", dat="2026-08-24")
    assert status == 400 and "dat" in result["error"]


def test_update_ingredient_keeps_its_open_keyword_set(client, athlete):
    _, result = op(client, "update_ingredient", name="skyr", fiber_100g=0.5)
    assert result["ok"], result


def test_an_unknown_operation_is_404(client):
    status, _ = op(client, "export_data")
    assert status == 404


def test_no_operation_restores_or_exports_the_database():
    assert not {"import_data", "export_data"} & set(OPERATIONS)


def test_a_write_without_the_custom_header_is_refused(client):
    # A cross-site form or text/plain fetch cannot set it without a preflight.
    response = client.post("/api/day_summary", content="{}")
    assert response.status_code == 403


def test_a_foreign_host_header_is_refused_on_localhost(client):
    response = client.get("/", headers={"host": "attacker.example"})
    assert response.status_code == 400


def test_security_headers_are_on_every_response(client):
    response = client.get("/")
    assert response.headers["content-security-policy"] == CSP
    assert "'unsafe-inline'" not in CSP
    assert response.headers["x-content-type-options"] == "nosniff"


def test_assets_are_revalidated_so_an_update_reaches_the_browser(client):
    # Without a Cache-Control, a browser guesses a freshness lifetime from
    # Last-Modified and keeps running yesterday's JS after an update.
    for path in ("/js/ui.js", "/app.css", "/sw.js"):
        assert client.get(path).headers["cache-control"] == "no-cache", path
    # A response that sets its own policy keeps it, not a second header beside it.
    assert client.get("/").headers.get_list("cache-control") == ["no-cache"]


def test_the_page_and_its_assets_are_served(client):
    assert "Cuisine" in client.get("/").text
    assert client.get("/js/main.js").status_code == 200
    assert client.get("/app.css").status_code == 200


# ---- LAN token ------------------------------------------------------------


@pytest.fixture
def lan_client():
    return TestClient(
        create_app(Settings(token="s3cret", allowed_hosts=("*",))),
        base_url="http://192.168.1.20",
        follow_redirects=False,
    )


def test_on_the_lan_nothing_is_served_without_the_token(lan_client):
    assert lan_client.get("/").status_code == 401
    assert lan_client.get("/js/main.js").status_code == 401
    assert lan_client.post("/api/day_summary", json={}, headers=HEADERS).status_code == 401


def test_a_wrong_token_is_refused(lan_client):
    assert lan_client.get("/?t=nope").status_code == 401


def test_the_token_is_traded_for_a_cookie_and_dropped_from_the_url(lan_client):
    response = lan_client.get("/?t=s3cret")
    assert response.status_code == 303
    assert "t=" not in response.headers["location"]
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie
    assert "s3cret" not in cookie
    lan_client.cookies.set(auth.COOKIE, auth.session_value("s3cret"))
    assert lan_client.get("/").status_code == 200
    assert lan_client.post("/api/day_summary", json={}, headers=HEADERS).status_code == 200


def test_the_token_file_is_owner_only_and_stable(tmp_path):
    path = tmp_path / "web-token"
    first = auth.load_or_create_token(path)
    assert auth.load_or_create_token(path) == first
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


# ---- chat -----------------------------------------------------------------


class StubChat:
    def __init__(self, events):
        self.events = events
        self.calls = []

    async def stream(self, message, session_id, today):
        self.calls.append((message, session_id, today))
        for event in self.events:
            yield event


def sse_events(response):
    return [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ]


def test_the_chat_streams_the_backend_events_as_sse():
    stub = StubChat([{"type": "text", "text": "Il reste "}, {"type": "done", "session_id": "abc"}])
    client = TestClient(create_app(Settings(chat=stub)), base_url="http://127.0.0.1")
    response = client.post(
        "/chat", json={"message": "Et ce soir ?", "today": DAY, "session_id": "s1"}, headers=HEADERS
    )
    assert response.headers["content-type"].startswith("text/event-stream")
    assert sse_events(response) == stub.events
    assert stub.calls == [("Et ce soir ?", "s1", DAY)]


def test_a_failing_chat_backend_becomes_an_error_event():
    class Broken:
        async def stream(self, message, session_id, today):
            raise RuntimeError("Failed to authenticate: run claude auth login")
            yield  # pragma: no cover

    client = TestClient(create_app(Settings(chat=Broken())), base_url="http://127.0.0.1")
    events = sse_events(client.post("/chat", json={"message": "x", "today": DAY}, headers=HEADERS))
    assert events[0]["type"] == "error"
    assert "claude auth login" in events[0]["message"]


def test_the_chat_needs_a_message_and_the_athletes_date():
    client = TestClient(create_app(Settings(chat=StubChat([]))), base_url="http://127.0.0.1")
    assert client.post("/chat", json={"message": "x"}, headers=HEADERS).status_code == 400


def test_the_chat_may_only_use_this_servers_nutrition_tools():
    assert all(tool.startswith("mcp__cycling__") for tool in ALLOWED_TOOLS)
    names = {tool.removeprefix("mcp__cycling__") for tool in ALLOWED_TOOLS}
    assert not names & {"import_data", "export_data", "delete_ingredient", "delete_meal"}
    registered = getattr(server.app, "_tool_manager", None)
    if registered is not None:
        assert names <= {tool.name for tool in registered.list_tools()}


def test_the_chat_runs_this_copy_of_the_package(tmp_path, monkeypatch):
    # The page and the coach must agree, so the coach's server cannot be whichever
    # cycling_mcp happens to be installed. Asked from another directory, with the
    # relative PYTHONPATH a checkout is run with.
    pytest.importorskip("claude_agent_sdk")
    monkeypatch.setenv("PYTHONPATH", "src")
    spec = build_options(None, "2026-08-24").mcp_servers["cycling"]
    found = subprocess.run(
        [spec["command"], "-c", "import cycling_mcp; print(cycling_mcp.__file__)"],
        env={**os.environ, **spec["env"]},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert Path(found.stdout.strip()) == Path(server.__file__).with_name("__init__.py")


def test_the_shell_the_service_worker_caches_is_the_shell_there_is():
    # A listed file that is gone makes the install fail, silently; one missing
    # from the list makes the app open offline without it.
    static = Path(server.__file__).parent / "web" / "static"
    listed = set(re.findall(r'"(js/[^"]+\.js)"', (static / "sw.js").read_text()))
    assert listed == {str(path.relative_to(static)) for path in static.glob("js/**/*.js")}


def test_the_chat_prompt_is_the_nutrition_skill_plus_the_date():
    prompt = system_prompt(DAY)
    assert "Can I eat X?" in prompt or "can I eat" in prompt.lower()
    assert DAY in prompt and "français" in prompt


def test_a_successful_write_asks_the_page_to_refresh():
    assert tool_result_event("log_food", '{"ok": true}', False)["refresh"] is True
    assert "refresh" not in tool_result_event("day_summary", '{"ok": true}', False)
    refused = tool_result_event("log_food", '{"ok": false, "error": "no"}', False)
    assert refused["ok"] is False and "refresh" not in refused
    assert set(WRITE_TOOLS) >= {"log_food", "log_meal", "delete_log_entry"}


def test_a_tool_result_wrapped_as_structured_output_is_read_through():
    """What the CLI actually delivers: the tool's JSON string inside `{"result": ...}`,
    escaped, so a substring search for `"ok": true` never matched and every tool
    call was shown as failed."""
    inner = json.dumps({"ok": True, "logged": 1}, indent=2)
    wrapped = json.dumps({"result": inner})
    assert tool_result_event("log_food", wrapped, False) == {
        "type": "tool_result",
        "name": "log_food",
        "ok": True,
        "refresh": True,
    }
    refused = json.dumps({"result": json.dumps({"ok": False, "error": "no"})})
    assert tool_result_event("log_food", refused, False)["ok"] is False
    as_blocks = [{"type": "text", "text": wrapped}]
    assert tool_result_event("day_summary", as_blocks, False)["ok"] is True
    assert tool_result_event("day_summary", "not json", False)["ok"] is False
