"""Heat pump boost / lock in slots without a dynamic price (EKZ flat fallback, unpublished)."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from data import external_prices as ext
from optimizer import heat_control
from optimizer.heat_control import BoostRule, control_bands

_T0 = datetime(2026, 12, 9, 9, 0)


def _bands(prices, *, dynamic, on=None, surplus=None, without_prices=False):
    n = len(prices)
    return control_bands(
        on if on is not None else [False] * n,
        prices,
        surplus if surplus is not None else [0.0] * n,
        nominal_kw=3.0,
        margin_cent=5.0,
        max_lock=8,
        rule=BoostRule(without_prices=without_prices),
        dynamic=dynamic,
    )


def test_flat_prices_without_flags_boost_every_slot():
    """The bug: a flat EKZ day keeps every slot within the grid margin → Comfort all day."""
    assert _bands([24.4] * 4, dynamic=None).boost == [1, 1, 1, 1]


def test_without_dynamic_price_unticked_boosts_only_on_pv_surplus():
    bands = _bands([24.4] * 3, dynamic=[False] * 3, surplus=[0.0, 5.0, 1.0])
    assert bands.boost == [0, 1, 0]
    assert bands.enable == [1, 1, 1]


def test_without_dynamic_price_ticked_is_comfort():
    bands = _bands([24.4] * 3, dynamic=[False] * 3, without_prices=True)
    assert bands.boost == [1, 1, 1]


def test_no_lock_in_slots_without_dynamic_price():
    # Plan heats in the cheap real slot; the expensive estimated slots must not lock.
    bands = _bands(
        [10.0, 50.0, 50.0], dynamic=[True, False, False], on=[True, False, False]
    )
    assert bands.enable == [1, 1, 1]
    real = _bands([10.0, 50.0, 50.0], dynamic=[True, True, True], on=[True, False, False])
    assert real.enable == [1, 0, 0]


def test_cheapest_price_comes_from_real_slots_only():
    # An estimated 5 Rp slot must not make the real 20 Rp slots look expensive.
    bands = _bands([20.0, 21.0, 5.0], dynamic=[True, True, False])
    assert bands.boost == [1, 1, 0]


def test_flags_must_match_prices():
    with pytest.raises(ValueError, match="gleich lang"):
        _bands([20.0, 21.0], dynamic=[True])


def test_boost_rule_reads_the_checkbox():
    assert heat_control.boost_rule({}).without_prices is False
    assert heat_control.boost_rule({"heat_boost_without_prices": True}).without_prices is True


# --- feed flags / live ---------------------------------------------------------------------


@pytest.fixture
def feed(tmp_path, monkeypatch):
    path = tmp_path / ext.STORE_FILENAME
    monkeypatch.setattr(ext, "_store_path", lambda: str(path))
    monkeypatch.setattr(ext, "external_tariff_id", lambda: "ekz_dynamic")
    monkeypatch.setattr(heat_control, "_state_path", lambda: str(tmp_path / "hc.json"))
    monkeypatch.setattr("config.get_planning_timezone", lambda: "Europe/Zurich")

    def publish(local_starts: list[datetime], value: float = 20.0) -> None:
        zone = ZoneInfo("Europe/Zurich")
        slots = {
            start.replace(tzinfo=zone).astimezone(UTC).isoformat(): value for start in local_starts
        }
        path.write_text(json.dumps({"slots": slots, "pairs": {}}), encoding="utf-8")

    return publish


def test_published_price_flags(feed):
    feed([_T0])
    flags = ext.published_price_flags([_T0, _T0 + timedelta(minutes=15)], "Europe/Zurich")
    assert flags == [True, False]


def test_no_feed_means_every_price_is_real(monkeypatch):
    monkeypatch.setattr(ext, "external_tariff_id", lambda: "")
    assert ext.published_price_flags([_T0], "Europe/Zurich") is None


def _matrix(prices):
    return [
        {
            "slot_datetime": _T0 + timedelta(minutes=15 * i),
            "k_act": price,
            "expected_p_pv": 0.0,
            "expected_p_act": 0.5,
        }
        for i, price in enumerate(prices)
    ]


def _wp(**extra):
    return {
        "id": "waermepumpe",
        "type": "thermal_annual",
        "nominal_power_kw": 3.0,
        "min_off_quarterhours": 4,
        **extra,
    }


def test_live_flat_day_follows_the_checkbox(feed):
    feed([])  # EKZ sent only its flat fallback: nothing published for today
    kws = {"waermepumpe": [0.0] * 4}
    eco = heat_control.live_heat_controls([_wp()], kws, _matrix([24.4] * 4))
    assert eco["waermepumpe"] == {"boost": 0, "enable": 1}
    comfort = heat_control.live_heat_controls(
        [_wp(heat_boost_without_prices=True)], kws, _matrix([24.4] * 4)
    )
    assert comfort["waermepumpe"] == {"boost": 1, "enable": 1}


def test_live_with_published_price_uses_the_price_rules(feed):
    feed([_T0 + timedelta(minutes=15 * i) for i in range(4)])
    kws = {"waermepumpe": [0.0] * 4}
    out = heat_control.live_heat_controls([_wp()], kws, _matrix([20.0, 30.0, 30.0, 30.0]))
    assert out["waermepumpe"]["boost"] == 1  # cheapest real slot


def test_checkbox_survives_save_and_milp_conversion():
    from house_config.planning_flex_bridge import planning_thermal_to_milp
    from tests.heatpump_fixtures import save_roundtrip

    saved, again = save_roundtrip(min_off_quarterhours=4, heat_boost_without_prices=True)
    assert saved["heat_boost_without_prices"] is True
    assert heat_control.boost_rule(planning_thermal_to_milp(again)).without_prices is True
