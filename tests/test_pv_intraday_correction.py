"""PV fog correction from the weather station radiation (intraday, live only)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from data import pv_intraday_correction as corr

_TZ = ZoneInfo("Europe/Zurich")
_LAT, _LON = 47.2269, 8.5309
_SETTINGS = corr.CorrectionSettings(
    fog_clearness_max=0.35, fade_hours=4.0, min_factor=0.05, max_sensor_age_min=15.0
)


def _slots(start: datetime, count: int, step_min: int = 60) -> list[datetime]:
    return [start + timedelta(minutes=step_min * i) for i in range(count)]


def _run(by_system, slots, *, now, radiation=corr.Radiation(74.0, 30.0), measured=1.24):
    return corr.correct_forecast(
        by_system,
        slots,
        settings=_SETTINGS,
        now=now,
        latitude=_LAT,
        longitude=_LON,
        radiation=radiation,
        measured_pv_kw=measured,
        clearness_average=lambda _now, k: k,
    )


# --- profile fields -------------------------------------------------------------------------


def test_absent_block_means_no_correction():
    assert corr.normalize_correction_fields({}, label="p") == {}
    assert corr.CorrectionSettings.from_profile({}) is None


def test_block_needs_every_value():
    block = {"enabled": True, **corr.PROPOSAL}
    assert corr.normalize_correction_fields({corr.PROFILE_KEY: block}, label="p") == {
        corr.PROFILE_KEY: {"enabled": True, **corr.PROPOSAL}
    }
    del block["fade_hours"]
    with pytest.raises(ValueError, match="fade_hours fehlt"):
        corr.normalize_correction_fields({corr.PROFILE_KEY: block}, label="p")


def test_switched_off_block_is_kept_but_not_applied():
    profile = {corr.PROFILE_KEY: {"enabled": False, **corr.PROPOSAL}}
    assert corr.stored_correction_fields(profile) == profile
    assert corr.CorrectionSettings.from_profile(profile) is None


# --- physics --------------------------------------------------------------------------------


def test_clear_sky_at_noon_in_late_november():
    # 29.11. 11:50 at 47.2° N: sun ≈ 21°, clear sky ≈ 335 W/m²; 74 W/m² measured ⇒ k ≈ 0.22.
    assert corr.clearsky_ghi_wm2(21.0) == pytest.approx(335.0, abs=10.0)
    assert corr.clearsky_ghi_wm2(-1.0) == 0.0


def test_fade_goes_back_to_the_forecast():
    assert corr.fade_factor(0.25, 0.0, 4.0) == 0.25
    assert corr.fade_factor(0.25, 2.0, 4.0) == pytest.approx(0.625)
    assert corr.fade_factor(0.25, 6.0, 4.0) == 1.0


# --- correction -----------------------------------------------------------------------------


def test_fog_scales_the_rest_of_today_and_leaves_tomorrow():
    now = datetime(2026, 11, 29, 11, 50, tzinfo=_TZ)
    slots = _slots(datetime(2026, 11, 29, 11, 45, tzinfo=_TZ), 2) + [
        datetime(2026, 11, 30, 12, 0, tzinfo=_TZ)
    ]
    corrected, result = _run({"dach_sued": [4.8, 4.0, 3.0]}, slots, now=now)
    assert result.applied
    assert result.factor == pytest.approx(1.24 / 4.8, abs=1e-3)
    assert corrected["dach_sued"][0] == pytest.approx(4.8 * result.factor, abs=0.01)
    assert 4.0 * result.factor < corrected["dach_sued"][1] < 4.0  # fading back
    assert corrected["dach_sued"][2] == 3.0  # tomorrow untouched
    assert result.kwh_after < result.kwh_before


def test_several_systems_share_one_factor():
    now = datetime(2026, 11, 29, 11, 50, tzinfo=_TZ)
    slots = [datetime(2026, 11, 29, 11, 45, tzinfo=_TZ)]
    corrected, result = _run({"a": [3.0], "b": [1.0]}, slots, now=now, measured=1.0)
    assert result.factor == pytest.approx(0.25)
    assert corrected == {"a": [0.75], "b": [0.25]}


def test_clear_sky_leaves_the_forecast():
    now = datetime(2026, 11, 29, 11, 50, tzinfo=_TZ)
    slots = [datetime(2026, 11, 29, 11, 45, tzinfo=_TZ)]
    by_system = {"dach_sued": [4.8]}
    corrected, result = _run(by_system, slots, now=now, radiation=corr.Radiation(300.0, 30.0))
    assert not result.applied and "kein Nebel" in result.reason
    assert corrected is by_system


def test_low_sun_leaves_the_forecast():
    now = datetime(2026, 11, 29, 8, 0, tzinfo=_TZ)
    slots = [datetime(2026, 11, 29, 8, 0, tzinfo=_TZ)]
    _, result = _run({"x": [0.5]}, slots, now=now)
    assert not result.applied and "Sonne" in result.reason and not result.warn


@pytest.mark.parametrize(
    ("radiation", "measured", "reason"),
    [
        (None, 1.24, "kein Wert"),
        (corr.Radiation(74.0, 3600.0), 1.24, "60 min alt"),
        (corr.Radiation(74.0, 30.0), None, "keine gemessene PV"),
    ],
)
def test_missing_inputs_warn_and_leave_the_forecast(radiation, measured, reason):
    now = datetime(2026, 11, 29, 11, 50, tzinfo=_TZ)
    slots = [datetime(2026, 11, 29, 11, 45, tzinfo=_TZ)]
    by_system = {"dach_sued": [4.8]}
    corrected, result = _run(by_system, slots, now=now, radiation=radiation, measured=measured)
    assert corrected is by_system
    assert result.warn and reason in result.reason


def test_factor_never_raises_the_forecast():
    now = datetime(2026, 11, 29, 11, 50, tzinfo=_TZ)
    slots = [datetime(2026, 11, 29, 11, 45, tzinfo=_TZ)]
    corrected, result = _run({"x": [1.0]}, slots, now=now, measured=2.0)
    assert result.factor == 1.0 and corrected["x"] == [1.0]


def test_clearness_is_averaged_over_30_minutes(tmp_path, monkeypatch):
    monkeypatch.setattr(corr, "_state_path", lambda: str(tmp_path / "state.json"))
    t0 = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
    assert corr.averaged_clearness(t0, 0.6) == pytest.approx(0.6)
    assert corr.averaged_clearness(t0 + timedelta(minutes=15), 0.2) == pytest.approx(0.4)
    # 40 min later the first sample has left the window
    assert corr.averaged_clearness(t0 + timedelta(minutes=40), 0.1) == pytest.approx(0.15)


def test_a_measurement_decides_today_for_the_icon_fog_check():
    now = datetime(2026, 11, 29, 11, 50, tzinfo=_TZ)
    slots = [datetime(2026, 11, 29, 11, 45, tzinfo=_TZ)]
    assert _run({"x": [4.8]}, slots, now=now)[1].measured  # fog measured
    assert _run({"x": [4.8]}, slots, now=now, radiation=corr.Radiation(300.0, 30.0))[1].measured
    assert not _run({"x": [4.8]}, slots, now=now, radiation=None)[1].measured
    early = datetime(2026, 11, 29, 8, 0, tzinfo=_TZ)
    assert not _run({"x": [0.5]}, [early], now=early)[1].measured  # sun too low
