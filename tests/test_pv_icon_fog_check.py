"""ICON fog check: cap the PV forecast in hours where MeteoSwiss ICON expects fog."""
from __future__ import annotations

from datetime import date, datetime

import pytest

from data import pv_icon_fog_check as fog

_SETTINGS = fog.FogCheckSettings(
    fog_factor=0.15, fog_cloud_pct=90.0, cloud_layers=fog.LAYERS_LOW_MID, hold_rest_of_day=True
)


def _h(day: int, hour: int) -> datetime:
    return datetime(2026, 11, day, hour) if day <= 30 else datetime(2026, 12, day - 30, hour)


def _hour(gti: float, low: float = 0.0, mid: float = 0.0, total: float | None = None):
    return fog.IconHour(gti, low, mid, max(low, mid) if total is None else total)


# --- profile fields -------------------------------------------------------------------------


def test_absent_block_means_no_check():
    assert fog.normalize_fog_check_fields({}, label="p") == {}
    assert fog.FogCheckSettings.from_profile({}) is None


def test_block_needs_every_value_and_valid_layers():
    block = {"enabled": True, **fog.PROPOSAL}
    assert fog.normalize_fog_check_fields({fog.PROFILE_KEY: block}, label="p")[fog.PROFILE_KEY][
        "cloud_layers"
    ] == "low_mid"
    with pytest.raises(ValueError, match="cloud_layers 'high' unbekannt"):
        fog.normalize_fog_check_fields({fog.PROFILE_KEY: {**block, "cloud_layers": "high"}}, label="p")
    with pytest.raises(ValueError, match="hold_rest_of_day fehlt"):
        fog.normalize_fog_check_fields(
            {fog.PROFILE_KEY: {k: v for k, v in block.items() if k != "hold_rest_of_day"}}, label="p"
        )


# --- payload --------------------------------------------------------------------------------


def test_hour_takes_gti_one_hour_later_and_mean_cloud_layers():
    payload = {
        "hourly": {
            "time": ["2026-11-29T08:00", "2026-11-29T09:00", "2026-11-29T10:00"],  # UTC
            fog.TILTED_VAR: [10.0, 100.0, None],
            fog.LOW_VAR: [100.0, 80.0, None],
            fog.MID_VAR: [0.0, 20.0, None],
            fog.TOTAL_VAR: [100.0, 90.0, None],
        }
    }
    hours = fog.hours_from_payload(payload, timezone="Europe/Zurich")
    assert hours == {datetime(2026, 11, 29, 9): fog.IconHour(100.0, 90.0, 10.0, 95.0)}


# --- fog hours ------------------------------------------------------------------------------


def test_low_or_mid_cloud_counts_but_high_cloud_alone_does_not():
    hours = {
        _h(29, 10): _hour(100.0, low=95.0),
        _h(29, 13): _hour(300.0, mid=100.0),  # 29.11. afternoon: low 0 %, mid 100 %
        _h(30, 13): _hour(300.0, total=100.0),  # thin cirrus only
    }
    no_hold = fog.FogCheckSettings(0.15, 90.0, fog.LAYERS_LOW_MID, False)
    assert fog.fog_hours(hours, no_hold) == {_h(29, 10), _h(29, 13)}
    total = fog.FogCheckSettings(0.15, 90.0, fog.LAYERS_TOTAL, False)
    assert _h(30, 13) in fog.fog_hours(hours, total)


def test_morning_fog_holds_until_sunset_when_icon_clears_too_early():
    hours = {
        _h(29, 9): _hour(60.0, low=100.0),
        _h(29, 12): _hour(400.0, low=0.0),
        _h(29, 15): _hour(100.0, low=0.0),
        _h(29, 17): _hour(0.0, low=0.0),  # night: never a fog hour
        _h(30, 13): _hour(300.0, low=60.0),  # mixed day without morning fog
    }
    assert fog.fog_hours(hours, _SETTINGS) == {_h(29, 9), _h(29, 12), _h(29, 15)}


def test_afternoon_fog_alone_does_not_extend():
    hours = {_h(30, 13): _hour(200.0, low=95.0), _h(30, 14): _hour(150.0, low=50.0)}
    assert fog.fog_hours(hours, _SETTINGS) == {_h(30, 13)}


# --- cap ------------------------------------------------------------------------------------


def test_fog_hours_are_capped_at_the_icon_fog_value_and_never_raised():
    slots = [_h(30, 10), _h(30, 11), _h(30, 12), _h(30, 13)]
    hours = {
        _h(30, 10): _hour(200.0, low=100.0),  # cap 0.383 kW
        _h(30, 11): _hour(400.0, low=100.0),  # cap 0.766 > forecast 0.5 → stays
        _h(30, 12): _hour(400.0, low=10.0),  # clear hour, no hold (fog starts at 10)
        _h(30, 13): _hour(400.0, low=10.0),
    }
    no_hold = fog.FogCheckSettings(0.15, 90.0, fog.LAYERS_LOW_MID, False)
    days: dict[date, fog.DayCheck] = {}
    out = fog.cap_series(
        [2.5, 0.5, 3.0, 3.0],
        slots,
        [1.0] * 4,
        hours_map=hours,
        fog=fog.fog_hours(hours, no_hold),
        kwp=12.76,
        fog_factor=0.15,
        skip_day=None,
        days=days,
    )
    assert out == [0.383, 0.5, 3.0, 3.0]
    assert days[date(2026, 11, 30)].fog_hours == 2
    assert days[date(2026, 11, 30)].kwh_after == pytest.approx(6.883)


def test_today_is_left_to_the_measurement_and_hours_past_icon_stay():
    slots = [_h(29, 13), _h(30, 13), _h(35, 13)]  # 5.12. beyond ICON's reach
    hours = {_h(29, 13): _hour(300.0, low=100.0), _h(30, 13): _hour(300.0, low=100.0)}
    out = fog.cap_series(
        [3.0, 3.0, 3.0],
        slots,
        [1.0] * 3,
        hours_map=hours,
        fog=fog.fog_hours(hours, _SETTINGS),
        kwp=10.0,
        fog_factor=0.15,
        skip_day=date(2026, 11, 29),
        days={},
    )
    assert out == [3.0, 0.45, 3.0]


def test_quarter_hour_slots_count_one_fog_hour():
    slots = [datetime(2026, 11, 30, 10, m) for m in (0, 15, 30, 45)]
    hours = {_h(30, 10): _hour(200.0, low=100.0)}
    days: dict[date, fog.DayCheck] = {}
    fog.cap_series(
        [2.0] * 4, slots, [0.25] * 4, hours_map=hours, fog={_h(30, 10)}, kwp=10.0,
        fog_factor=0.15, skip_day=None, days=days,
    )
    assert days[date(2026, 11, 30)].fog_hours == 1
    assert days[date(2026, 11, 30)].kwh_after == pytest.approx(0.3)
