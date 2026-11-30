"""Latest PV fog correction results for the house configurator: record, read, display."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from data import pv_fog_status as status_mod
from data.pv_icon_fog_check import DayCheck
from data.pv_intraday_correction import CorrectionResult

TZ = ZoneInfo("Europe/Zurich")
NOW = datetime(2026, 11, 30, 11, 0, tzinfo=TZ)


@pytest.fixture(autouse=True)
def status_file(tmp_path, monkeypatch):
    path = tmp_path / "pv_fog_status.json"
    monkeypatch.setattr(status_mod, "_status_path", lambda: str(path))
    return path


def _fog_result() -> CorrectionResult:
    return CorrectionResult(
        True,
        "Nebel (74/335 W/m², k=0.22, Mittel 0.21), PV 1.24 / Prognose 6.80 kW",
        measured=True,
        factor=0.18,
        clearness=0.21,
        kwh_before=9.2,
        kwh_after=2.1,
    )


def _icon_days() -> dict[date, DayCheck]:
    return {
        date(2026, 11, 30): DayCheck(0, 6.7, 6.7),
        date(2026, 12, 1): DayCheck(9, 5.0, 2.1),
        date(2026, 12, 2): DayCheck(0, 0.0, 0.0),  # beyond the planning window: left out
    }


def test_both_results_are_kept_side_by_side():
    status_mod.record_intraday(NOW, _fog_result())
    status_mod.record_icon(NOW, today_measured=True, days=_icon_days(), errors=[])
    doc = status_mod.load_status()
    assert doc["intraday"]["applied"] is True and doc["intraday"]["factor"] == 0.18
    assert [day["date"] for day in doc["icon"]["days"]] == ["2026-11-30", "2026-12-01"]


def test_unreadable_file_is_reported_and_read_as_empty(status_file, caplog):
    status_file.write_text("{broken", encoding="utf-8")
    assert status_mod.load_status() == {}
    assert "nicht lesbar" in caplog.text


def test_active_lines_name_factor_and_energy():
    status_mod.record_intraday(NOW, _fog_result())
    status_mod.record_icon(NOW, today_measured=True, days=_icon_days(), errors=[])
    status = status_mod.load_status()
    assert status_mod.intraday_line(status, NOW).startswith(
        "**Aktiv** (Lauf 11:00): Faktor 0.18, Rest heute 9.2 → 2.1 kWh."
    )
    line = status_mod.icon_line(status, NOW)
    assert line.startswith("**Aktiv** (Lauf 11:00): 01.12. 9 Nebelstunde(n), 5.0 → 2.1 kWh.")
    assert "Heute gilt die Messung" in line
    assert status_mod.active_summary(status, NOW) == (
        "Korrektur der PV-Prognose: heute: PV-Nebelkorrektur (Messung, Faktor 0.18) · "
        "01.12.: ICON-Nebelprüfung (5.0 → 2.1 kWh)"
    )


def test_inactive_lines_give_the_reason_and_warn_on_missing_input():
    status_mod.record_intraday(
        NOW, CorrectionResult(False, "kein Wert für sens_solar_radiation", warn=True)
    )
    status_mod.record_icon(
        NOW,
        today_measured=False,
        days={date(2026, 12, 1): DayCheck(0, 20.0, 20.0)},
        errors=["dach_sued: ICON nicht verfügbar (timeout)"],
    )
    status = status_mod.load_status()
    assert status_mod.intraday_line(status, NOW) == (
        "⚠️ Nicht aktiv (Lauf 11:00): kein Wert für sens_solar_radiation."
    )
    assert status_mod.icon_line(status, NOW) == (
        "Nicht aktiv (Lauf 11:00): ICON erwartet bis 01.12. keinen Nebel. "
        "⚠️ dach_sued: ICON nicht verfügbar (timeout)."
    )
    assert "**keine aktiv**" in status_mod.active_summary(status, NOW)


def test_icon_capping_today_counts_for_today_while_nothing_is_measured():
    status_mod.record_icon(
        NOW, today_measured=False, days={date(2026, 11, 30): DayCheck(5, 6.7, 1.7)}, errors=[]
    )
    assert status_mod.active_summary(status_mod.load_status(), NOW) == (
        "Korrektur der PV-Prognose: heute: ICON-Nebelprüfung (6.7 → 1.7 kWh)"
    )


def test_old_results_are_flagged_and_not_counted_as_active():
    earlier = NOW - timedelta(hours=2)
    status_mod.record_intraday(earlier, _fog_result())
    status_mod.record_icon(earlier, today_measured=True, days=_icon_days(), errors=[])
    status = status_mod.load_status()
    assert "vor 120 min — läuft der Optimierer-Dienst?" in status_mod.intraday_line(status, NOW)
    assert "vor 120 min" in status_mod.icon_line(status, NOW)
    assert "**keine aktiv**" in status_mod.active_summary(status, NOW)


def test_yesterdays_intraday_correction_is_not_active_after_midnight():
    status_mod.record_intraday(datetime(2026, 11, 30, 23, 50, tzinfo=TZ), _fog_result())
    just_after = datetime(2026, 12, 1, 0, 10, tzinfo=TZ)  # fresh, but another day
    assert "**keine aktiv**" in status_mod.active_summary(status_mod.load_status(), just_after)


def test_no_run_yet():
    assert status_mod.intraday_line({}, NOW).startswith("Noch kein Lauf")
    assert status_mod.icon_line({}, NOW).startswith("Noch kein Lauf")
    assert status_mod.icon_line({"icon": {"ts": NOW.isoformat(), "days": []}}, NOW) == (
        "Nicht aktiv (Lauf 11:00): keine Prognosestunden geprüft."
    )
