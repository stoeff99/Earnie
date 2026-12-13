"""Read-only app API (``GET /api/v1/…``): auth, payloads and the HTTP wiring."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from integrations import app_api
from integrations import ehal_request_http as http_mod
from runtime_store import optimization_history, run_state, savings_ledger_store
from runtime_store.daemon_heartbeat import touch_daemon_heartbeat
from runtime_store.live_optimization_debug import save_debug_snapshot

TZ = ZoneInfo("Europe/Vienna")
TOKEN = "test-app-token"
AUTH = f"Bearer {TOKEN}"
NOW = datetime(2026, 6, 15, 10, 20, tzinfo=TZ)


@pytest.fixture(autouse=True)
def api_env(tmp_path, monkeypatch):
    monkeypatch.setenv("EARNIE_RUNTIME_PATH", str(tmp_path))
    monkeypatch.setenv(app_api.API_TOKEN_ENV, TOKEN)
    monkeypatch.setattr(optimization_history, "HISTORY_FILE", str(tmp_path / "history.jsonl"))
    http_mod.stop_ehal_request_http()
    yield tmp_path
    http_mod.stop_ehal_request_http()


def _run(completed: datetime, **extra) -> dict:
    return {
        "completed_at": completed.replace(tzinfo=None).isoformat(timespec="seconds"),
        "success": True,
        "run_trigger": "quarter_hour",
        "silent_mode": False,
        "soc_percent": 55.5,
        "soc_percent_by_ess": {"ess1": 55.5},
        "mode": 1,
        "target_power_kw": 2.0,
        "target_soc_percent": 80.0,
        "battery_plan_kw": 2.0,
        "market_price_cent": 21.5,
        "k_push_act": 6.2,
        "forecast_pv_kw": 3.0,
        "forecast_consumption_kw": 0.8,
        "consumer_powers_kw": {},
        "consumer_pv_follow": {},
        "consumption_snapshot": {
            "house_kw": 1.5,
            "baseload_kw": 0.5,
            "flex_kw": {"unknown_device": 1.0},
            "flex_sum_kw": 1.0,
            "pv_kw": 4.0,
            "grid_kw": -0.5,
            "battery_kw": -2.0,  # live sign: - = charging
        },
        **extra,
    }


def _plan_row(start: datetime, **extra) -> dict:
    return {
        "slot_datetime": start.isoformat(),
        "Uhrzeit": "x",
        "Strompreis (Cent/kWh)": 20.0,
        "Einspeisevergütung (Cent/kWh)": 6.0,
        "Preis extrapoliert": False,
        "PV-Prognose (kW)": 3.0,
        "Verbrauch-Prognose (kW)": 0.7,
        "Geplante Batterie-Aktion (kW)": 1.5,
        "Netzbezug (kW)": -0.8,
        "Simulierter SoC (%)": 60.0,
        "Steuerbefehl": "Automatikbetrieb",
        "Wallbox (kW)": 1.1,
        "Wallbox pv_follow": 1,
        **extra,
    }


def _save_plan(rows: list[dict]) -> None:
    save_debug_snapshot(
        {
            "completed_at": "2026-06-15T10:15:20",
            "savings": {
                "optimized_cost_euro": 1.2,
                "matched_baseline_cost_euro": 2.0,
                "savings_matched_euro": 0.8,
            },
            "simulation_rows": rows,
        }
    )


def _get(path: str, authorization: str | None = AUTH) -> tuple[int, dict]:
    status, body = app_api.handle_get(path, authorization)
    return status, json.loads(body)


@pytest.mark.parametrize(
    "header", [None, "", "Bearer", "Bearer wrong", f"Basic {TOKEN}", TOKEN, "Bearer tökén"]
)
def test_wrong_or_missing_token_is_rejected(header):
    status, body = _get("/api/v1/summary", header)
    assert (status, body["error"]) == (401, "unauthorized")


@pytest.mark.parametrize("value", [None, "", "  "])
def test_api_is_off_without_a_token(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(app_api.API_TOKEN_ENV)
    else:
        monkeypatch.setenv(app_api.API_TOKEN_ENV, value)
    for header in (None, "Bearer", "Bearer ", AUTH):
        status, body = _get("/api/v1/summary", header)
        assert (status, body["error"]) == (403, "api_disabled")


def test_push_token_does_not_open_the_api(monkeypatch):
    monkeypatch.setenv(http_mod.PUSH_TOKEN_ENV, "push")
    assert _get("/api/v1/summary", "Bearer push")[0] == 401


def test_summary_before_the_first_run():
    body = app_api.build_summary(NOW)
    assert body["last_run"] is None
    assert body["daemon"] == {"heartbeat_at": None, "heartbeat_fresh": False}
    assert body["savings"]["status"] == "not_started"
    assert body["savings"]["total"] is None


def test_summary_reports_last_run_and_heartbeat(api_env):
    run_state.save_run_state(_run(NOW - timedelta(minutes=5)))
    touch_daemon_heartbeat(now_ts=(NOW - timedelta(seconds=30)).timestamp())
    body = app_api.build_summary(NOW)
    assert body["server_time"] == "2026-06-15T10:20:00+02:00"
    assert body["currency"] == "EUR"
    assert body["daemon"]["heartbeat_fresh"] is True
    run = body["last_run"]
    assert run["completed_at"] == "2026-06-15T10:15:00+02:00"
    assert run["age_seconds"] == 300
    assert run["battery"]["soc_percent"] == 55.5
    assert run["battery"]["mode_key"] == "force_charge"
    assert run["price"] == {"import_ct_kwh": 21.5, "feed_in_ct_kwh": 6.2}
    assert run["power"]["grid_kw"] == -0.5
    assert run["power"]["battery_kw"] == 2.0  # API sign: + = charging, as in plan and history
    assert run["power"]["consumers"] == [
        {"id": "unknown_device", "name": "unknown_device", "kw": 1.0}
    ]


def test_summary_stale_heartbeat_and_missing_measurement():
    run_state.save_run_state(_run(NOW, consumption_snapshot=None))
    touch_daemon_heartbeat(now_ts=(NOW - timedelta(minutes=10)).timestamp())
    body = app_api.build_summary(NOW)
    assert body["daemon"]["heartbeat_fresh"] is False
    assert body["last_run"]["power"] is None


def test_summary_savings_total_and_unreadable_ledger(monkeypatch):
    from tests.test_ledger_kpi import _row, _state

    state = _state()
    monkeypatch.setattr(
        savings_ledger_store, "peek_state", lambda: savings_ledger_store.LoadedState(state, None)
    )
    monkeypatch.setattr(
        savings_ledger_store, "read_rows", lambda: [_row(1.25), _row(0.5, incomplete=True)]
    )
    savings = app_api.build_summary(NOW)["savings"]
    assert savings == {
        "status": "ok",
        "since": "2026-09-16T15:45:00+02:00",
        "days": 2,
        "incomplete_days": 1,
        "total": 1.75,
    }

    def _broken():
        raise ValueError("broken row")

    monkeypatch.setattr(savings_ledger_store, "read_rows", _broken)
    savings = app_api.build_summary(NOW)["savings"]
    assert (savings["status"], savings["total"]) == ("unreadable", None)


def test_plan_without_snapshot_is_404():
    status, body = _get("/api/v1/plan")
    assert (status, body["error"]) == (404, "no_plan")


def test_plan_maps_rows():
    start = datetime(2026, 6, 15, 10, 15, tzinfo=TZ)
    _save_plan([_plan_row(start), _plan_row(start + timedelta(minutes=15))])
    body = app_api.build_plan(NOW)
    assert body["completed_at"] == "2026-06-15T10:15:20+02:00"
    assert body["forecast"] == {"cost": 1.2, "baseline_cost": 2.0, "savings": 0.8}
    assert len(body["slots"]) == 2
    assert body["slots"][0] == {
        "start": "2026-06-15T10:15:00+02:00",
        "import_ct_kwh": 20.0,
        "feed_in_ct_kwh": 6.0,
        "pv_forecast_kw": 3.0,
        "baseload_kw": 0.7,
        "grid_kw": -0.8,
        "soc_percent": 60.0,
        "consumers_kw": {"Wallbox": 1.1},
        "price_extrapolated": False,
        "battery_kw": 1.5,
    }


def test_nan_is_an_error_not_invalid_json():
    _save_plan([_plan_row(NOW, **{"Netzbezug (kW)": float("nan")})])
    status, body = _get("/api/v1/plan")
    assert (status, body["error"]) == (500, "internal")


def _write_history(entries: list[dict]) -> None:
    with open(optimization_history.HISTORY_FILE, "w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry) + "\n")


def test_history_today_ends_before_the_running_slot():
    _write_history([_run(datetime(2026, 6, 15, 8, 0, tzinfo=TZ))])
    body = app_api.build_history(date(2026, 6, 15), NOW)
    assert body["slots"][0]["start"] == "2026-06-15T00:00:00+02:00"
    assert body["slots"][-1]["start"] == "2026-06-15T10:00:00+02:00"
    assert body["missing_slots"] == len(body["slots"]) - 1
    present = [slot for slot in body["slots"] if slot["present"]]
    assert [slot["start"] for slot in present] == ["2026-06-15T08:00:00+02:00"]
    assert present[0]["pv_kw"] == 4.0
    assert present[0]["battery_kw"] == 2.0
    assert "Ist Batterie-Leistung" not in present[0]["consumers_kw"]
    missing = body["slots"][0]
    assert missing["soc_percent"] is None and missing["grid_kw"] is None


def test_history_full_day_and_start_of_today():
    assert len(app_api.build_history(date(2026, 6, 14), NOW)["slots"]) == 96
    midnight = datetime(2026, 6, 15, 0, 5, tzinfo=TZ)
    assert app_api.build_history(date(2026, 6, 15), midnight)["slots"] == []


def test_history_skips_the_hour_lost_to_daylight_saving():
    slots = app_api.build_history(date(2026, 3, 29), NOW)["slots"]
    instants = [datetime.fromisoformat(slot["start"]) for slot in slots]
    assert len(slots) == 92
    assert all(b - a == timedelta(minutes=15) for a, b in zip(instants, instants[1:]))


@pytest.mark.parametrize(
    "query", ["", "?date=", "?date=15.06.2026", "?date=2026-02-30", "?date=2999-01-01",
              "?date=2026-06-14&date=2026-06-15"]
)
def test_history_rejects_bad_dates(query):
    status, body = _get("/api/v1/history" + query)
    assert (status, body["error"]) == (400, "bad_date")


def test_http_wiring(api_env):
    run_state.save_run_state(_run(NOW))
    before = sorted(os.listdir(api_env))
    server = http_mod.start_ehal_request_http(0)
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def fetch(path: str, token: str | None = TOKEN, method: str = "GET"):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return urllib.request.urlopen(
            urllib.request.Request(base + path, headers=headers, method=method), timeout=5
        )

    with fetch("/api/v1/summary") as resp:
        assert resp.headers["Cache-Control"] == "no-store"
        assert json.load(resp)["last_run"]["battery"]["soc_percent"] == 55.5
    for path, token, method, code in (
        ("/api/v1/summary", None, "GET", 401),
        ("/api/v1/nope", TOKEN, "GET", 404),
        ("/api/v1/nope", None, "GET", 401),
        (f"/t/{TOKEN}/api/v1/summary", None, "GET", 404),
        ("/api/v1/summary", TOKEN, "POST", 404),
    ):
        with pytest.raises(urllib.error.HTTPError) as exc:
            fetch(path, token, method)
        assert exc.value.code == code, path
    # Read-only: no request may touch the runtime directory.
    assert sorted(os.listdir(api_env)) == before


_IMPORT_PROBE = """
import json, sys
from pathlib import Path
from integrations import app_api, ehal_request_http as http_mod

http_mod.start_ehal_request_http(0, host="127.0.0.1")
before = set(sys.modules)
auth = "Bearer " + app_api.api_token()
statuses = [
    app_api.handle_get(path, auth)[0]
    for path in ("/api/v1/summary", "/api/v1/plan", "/api/v1/history?date=2026-06-14")
]
root = Path.cwd()
late = sorted(
    name
    for name in set(sys.modules) - before
    if (file := getattr(sys.modules[name], "__file__", None)) and Path(file).is_relative_to(root)
    and "site-packages" not in file
)
print(json.dumps({"statuses": statuses, "late": late}))
http_mod.stop_ehal_request_http()
"""


def test_requests_import_no_project_module_after_server_start(api_env):
    """Regression: summary and plan requested together right after a start deadlocked on
    module locks (500), because both threads imported the same circular packages."""
    run_state.save_run_state(_run(NOW))
    _save_plan([_plan_row(NOW)])
    _write_history([_run(datetime(2026, 6, 14, 8, 0, tzinfo=TZ))])
    (api_env / "history.jsonl").rename(api_env / "optimization_history.jsonl")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    done = subprocess.run(
        [sys.executable, "-c", _IMPORT_PROBE],
        cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout.splitlines()[-1]) == {"statuses": [200, 200, 200], "late": []}
