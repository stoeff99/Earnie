"""External import prices (EKZ via MQTT): parser, store, EPEX fit and the import seam."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from data import external_prices as ext
from data.tared_slot_prices import pricing_reference, price_points

_SLOT = timedelta(minutes=15)
_CET = timezone(timedelta(hours=1))
_DAY = datetime(2026, 11, 1, tzinfo=_CET).astimezone(UTC)


def _interval(start: datetime, chf: float) -> dict:
    local = start.astimezone(_CET)
    return {
        "start_timestamp": local.isoformat(),
        "end_timestamp": (local + _SLOT).isoformat(),
        "chf_per_kwh_sum": chf,
        "chf_m_per_hour": 0.0111,
        "total_chf": chf + 0.0111,
        "month_hours_used": 720,
    }


def _payload(values: list[float], *, start: datetime = _DAY) -> str:
    intervals = [_interval(start + _SLOT * i, v) for i, v in enumerate(values)]
    return json.dumps(
        {
            "interval_count": len(intervals),
            "intervals": intervals,
            "publication_timestamp": "2026-11-01T06:13:03+01:00",
        }
    )


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / ext.STORE_FILENAME
    monkeypatch.setattr(ext, "_store_path", lambda: str(path))
    return path


# --- parser --------------------------------------------------------------------------------


def test_parser_uses_chf_per_kwh_sum_in_rappen():
    feed = ext.parse_ekz_intervals(_payload([0.22364, 0.21731]))
    assert list(feed.slots.values()) == pytest.approx([22.364, 21.731])
    assert min(feed.slots) == _DAY
    assert feed.publication == datetime(2026, 11, 1, 5, 13, 3, tzinfo=UTC)


def test_parser_drops_the_copied_tail_of_unpublished_slots():
    # Real EKZ message of 2026-11-01: the next day repeats the last published value 96 times.
    published = [0.21, 0.22, 0.23, 0.21221]
    feed = ext.parse_ekz_intervals(_payload(published + [0.21221] * 96))
    assert len(feed.slots) == len(published)
    assert feed.dropped_forward_fill == 96
    assert max(feed.slots) == _DAY + _SLOT * 3


def test_parser_keeps_an_all_flat_message_as_flat_prices():
    # EKZ fallback (2026-12-09): one price for every slot of the day.
    feed = ext.parse_ekz_intervals(_payload([0.2444] * 96))
    assert feed.flat
    assert len(feed.slots) == 96
    assert list(feed.slots.values()) == pytest.approx([24.44] * 96)
    assert feed.dropped_forward_fill == 0


def test_flat_message_is_stored_as_flat_and_warns(store, caplog):
    ext.ingest_ekz_payload(_payload([0.21, 0.22], start=_DAY - _SLOT * 2), now=_DAY)
    with caplog.at_level("WARNING", logger=ext.__name__):
        feed = ext.ingest_ekz_payload(_payload([0.2444] * 8), now=_DAY)
    assert feed.flat
    doc = ext.load_store()
    assert len(doc["slots"]) == 2 and len(doc["flat_slots"]) == 8
    summary = ext.store_summary()
    assert (summary["slots"], summary["flat"]) == (10, 8)
    assert "no dynamic prices" in caplog.text and "24.44" in caplog.text


def test_newest_message_wins_between_flat_and_dynamic(store):
    ext.ingest_ekz_payload(_payload([0.2444] * 8), now=_DAY)
    ext.ingest_ekz_payload(_payload([0.20, 0.21]), now=_DAY)  # EKZ publishes after all
    doc = ext.load_store()
    assert len(doc["slots"]) == 2 and len(doc["flat_slots"]) == 6
    ext.ingest_ekz_payload(_payload([0.2444] * 8), now=_DAY)  # and falls back again
    doc = ext.load_store()
    assert doc["slots"] == {} and len(doc["flat_slots"]) == 8


def test_market_uses_the_flat_price_without_estimate_or_fit(store):
    slots = [_DAY + _SLOT * i for i in range(8)]
    epex = {slot: 10.0 + i for i, slot in enumerate(slots)}
    ext.ingest_ekz_payload(_payload([0.2444] * 8), now=_DAY)
    result = ext.external_market(slots, epex, now=_DAY)
    assert result.estimated == 0 and result.fit is None
    assert list(result.market.values()) == pytest.approx([24.44] * 8)
    assert ext.store_summary()["pairs"] == 0  # flat prices never enter the EPEX fit


def test_flat_slots_are_not_dynamic(store, monkeypatch):
    monkeypatch.setattr(ext, "external_tariff_id", lambda: "ekz")
    ext.ingest_ekz_payload(_payload([0.2444] * 4), now=_DAY)
    ext.ingest_ekz_payload(_payload([0.20, 0.21], start=_DAY + _SLOT * 4), now=_DAY)
    starts = [_DAY + _SLOT * i for i in range(6)]
    assert ext.published_price_flags(starts, "UTC") == [False] * 4 + [True] * 2


def test_parser_keeps_a_short_run_of_equal_prices():
    feed = ext.parse_ekz_intervals(_payload([0.20, 0.21, 0.21, 0.21]))
    assert len(feed.slots) == 4
    assert feed.dropped_forward_fill == 0


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ("not json", "kein gültiges JSON"),
        (json.dumps({"hourly": []}), "'intervals'"),
        (
            json.dumps(
                {
                    "intervals": [
                        {
                            "start_timestamp": "2026-11-01T00:00:00+01:00",
                            "end_timestamp": "2026-11-01T01:00:00+01:00",
                            "chf_per_kwh_sum": 0.2,
                        }
                    ]
                }
            ),
            "15-Minuten",
        ),
        (
            json.dumps(
                {
                    "intervals": [
                        {
                            "start_timestamp": "2026-11-01T00:00:00",
                            "end_timestamp": "2026-11-01T00:15:00",
                            "chf_per_kwh_sum": 0.2,
                        }
                    ]
                }
            ),
            "ohne Zeitzone",
        ),
    ],
)
def test_parser_rejects_bad_messages(payload, message):
    with pytest.raises(ValueError, match=message):
        ext.parse_ekz_intervals(payload)


# --- store ---------------------------------------------------------------------------------


def test_ingest_merges_messages_and_reports_the_horizon(store):
    now = _DAY + timedelta(hours=7)
    ext.ingest_ekz_payload(_payload([0.20] + [0.21] * 3, start=_DAY), now=now)
    ext.ingest_ekz_payload(_payload([0.25, 0.26], start=_DAY + _SLOT * 4), now=now)
    summary = ext.store_summary()
    assert summary["slots"] == 6
    assert summary["until"] == (_DAY + _SLOT * 6).isoformat()
    assert summary["publication"] == "2026-11-01T05:13:03+00:00"


def test_ingest_prunes_old_slots(store):
    old = _DAY - timedelta(days=ext.KEEP_DAYS + 1)
    ext.ingest_ekz_payload(_payload([0.30, 0.31], start=old), now=old)
    ext.ingest_ekz_payload(_payload([0.20, 0.21]), now=_DAY)
    assert ext.store_summary()["slots"] == 2


# --- fit and market ------------------------------------------------------------------------


def test_fit_recovers_a_linear_relation():
    pairs = [(x, 3.0 + 0.8 * x) for x in range(30)]
    a, b = ext.fit_epex(pairs)
    assert (a, b) == (pytest.approx(3.0), pytest.approx(0.8))


def test_fit_needs_enough_pairs():
    with pytest.raises(ValueError, match="mindestens 24"):
        ext.fit_epex([(1.0, 2.0)] * 5)


def test_market_uses_published_values_and_estimates_the_rest(store):
    slots = [_DAY + _SLOT * i for i in range(40)]
    epex = {slot: 10.0 + i for i, slot in enumerate(slots)}
    # 32 published slots follow external = 2 + 1.5 · EPEX exactly; 8 are missing.
    published = [(2.0 + 1.5 * epex[slot]) / 100 for slot in slots[:32]]
    ext.ingest_ekz_payload(_payload(published), now=_DAY)

    result = ext.external_market(slots, epex, now=_DAY)

    assert result.estimated == 8
    assert result.fit == (pytest.approx(2.0), pytest.approx(1.5))
    assert result.market[slots[0]] == pytest.approx(2.0 + 1.5 * 10.0)
    assert result.market[slots[-1]] == pytest.approx(2.0 + 1.5 * epex[slots[-1]])
    assert ext.store_summary()["pairs"] == 32


def test_market_prunes_pairs_against_the_given_now(store):
    slots = [_DAY + _SLOT * i for i in range(40)]
    epex = {slot: 10.0 + i for i, slot in enumerate(slots)}
    published = [(2.0 + 1.5 * epex[slot]) / 100 for slot in slots[:32]]
    ext.ingest_ekz_payload(_payload(published), now=_DAY)

    later = _DAY + timedelta(days=ext.KEEP_DAYS + 1)
    ext.external_market(slots, epex, now=later)
    assert ext.store_summary()["pairs"] == 0


def test_market_without_pairs_is_an_error(store):
    slots = [_DAY + _SLOT * i for i in range(4)]
    with pytest.raises(ValueError, match="noch nicht aus EPEX"):
        ext.external_market(slots, {slot: 10.0 for slot in slots})


def test_market_gap_without_epex_is_an_error(store):
    slots = [_DAY + _SLOT * i for i in range(30)]
    ext.ingest_ekz_payload(_payload([(5.0 + i) / 100 for i in range(29)]), now=_DAY)
    epex = {slot: float(i) for i, slot in enumerate(slots[:29])}
    with pytest.raises(ValueError, match="weder einen externen Preis"):
        ext.external_market(slots, epex, now=_DAY)


# --- import seam ---------------------------------------------------------------------------


def _tariffs(tmp_path, **overrides) -> str:
    tariff = {
        "id": "ekz_dyn", "label": "EKZ dynamisch", "type": "spot_hourly", "land": "CH",
        "supplier_id": "ekz", "prices_include_vat": False, "vat_percent": 8.1,
        "markup_percent": 0.0, "settlement_fee_cent_kwh": 0.0, "settlement_mtu": "15min",
        **overrides,
    }
    path = tmp_path / "tariffs.json"
    path.write_text(
        json.dumps({"tariff_format": 1, "import_tariffs": [tariff], "export_tariffs": []}),
        encoding="utf-8",
    )
    return str(path)


def _ref(tariffs_path: str) -> dict:
    return pricing_reference(
        tariffs_path=tariffs_path, grid_fees_path=None, import_tariff_id="ekz_dyn",
        export_tariff_id=None, timezone_name="Europe/Zurich", profile={"land": "CH"},
    )


def test_import_seam_prices_the_external_tariff_from_the_feed(store, tmp_path, monkeypatch):
    monkeypatch.setattr(ext, "external_tariff_id", lambda direction="import": "ekz_dyn" if direction == "import" else "")
    ext.ingest_ekz_payload(_payload([0.22364, 0.21731]), now=_DAY)
    slots = [datetime(2026, 11, 1, 0, 0), datetime(2026, 11, 1, 0, 15)]  # naive = house time

    points = price_points("import", slots, [30.0, 30.0], _ref(_tariffs(tmp_path)))

    # EKZ value + 8.1 % VAT; the EPEX value 30.0 is not used.
    assert [p.cent for p in points] == pytest.approx([22.364 * 1.081, 21.731 * 1.081])


def test_other_tariffs_keep_pricing_from_epex(store, tmp_path, monkeypatch):
    monkeypatch.setattr(ext, "external_tariff_id", lambda direction="import": "some_other_tariff")
    ext.ingest_ekz_payload(_payload([0.22364]), now=_DAY)
    points = price_points(
        "import", [datetime(2026, 11, 1, 0, 0)], [30.0], _ref(_tariffs(tmp_path))
    )
    assert points[0].cent == pytest.approx(30.0 * 1.081)


def test_external_tariff_must_settle_per_quarter_hour(store, tmp_path, monkeypatch):
    monkeypatch.setattr(ext, "external_tariff_id", lambda direction="import": "ekz_dyn" if direction == "import" else "")
    ext.ingest_ekz_payload(_payload([0.22364]), now=_DAY)
    ref = _ref(_tariffs(tmp_path, settlement_mtu="60min"))
    with pytest.raises(ValueError, match="settlement_mtu 15min"):
        price_points("import", [datetime(2026, 11, 1, 0, 0)], [30.0], ref)


def test_estimated_slots_are_reported(store, tmp_path, monkeypatch):
    monkeypatch.setattr(ext, "external_tariff_id", lambda direction="import": "ekz_dyn" if direction == "import" else "")
    slots_utc = [_DAY + _SLOT * i for i in range(28)]
    epex = [10.0 + i for i in range(28)]
    ext.ingest_ekz_payload(_payload([(1.0 + e) / 100 for e in epex[:26]]), now=_DAY)
    local = [s.astimezone(ZoneInfo("Europe/Zurich")).replace(tzinfo=None) for s in slots_utc]
    warnings: list[str] = []

    points = price_points("import", local, epex, _ref(_tariffs(tmp_path)), warnings_out=warnings)

    assert len(points) == 28
    assert points[-1].cent == pytest.approx((1.0 + epex[-1]) * 1.081)
    assert any("2 Viertelstunden ohne externen Preis aus EPEX geschätzt" in w for w in warnings)


# --- feed-in -------------------------------------------------------------------------------


def _feed_in_payload(
    pairs: list[tuple[float, float | None]], *, start: datetime = _DAY
) -> str:
    doc = json.loads(_payload([imp for imp, _ in pairs], start=start))
    for item, (_, feed_in) in zip(doc["intervals"], pairs):
        if feed_in is not None:
            item["feed_in_chf_per_kwh"] = feed_in
    return json.dumps(doc)


def test_parser_reads_feed_in_and_cuts_the_copied_tail_with_the_import_price():
    published = [(0.21, 0.08), (0.22, 0.09), (0.23, 0.10)]
    feed = ext.parse_ekz_intervals(_feed_in_payload(published + [(0.24, 0.11)] * 8))
    assert list(feed.export_slots.values()) == pytest.approx([8.0, 9.0, 10.0, 11.0])
    assert set(feed.export_slots) == set(feed.slots)


def test_parser_rejects_an_invalid_feed_in_value():
    with pytest.raises(ValueError, match="ungültigem feed_in_chf_per_kwh"):
        ext.parse_ekz_intervals(_feed_in_payload([(0.2, "x")]))


def test_export_market_has_its_own_values_and_fit(store):
    slots = [_DAY + _SLOT * i for i in range(30)]
    epex = {slot: 10.0 + i for i, slot in enumerate(slots)}
    rows = [((2.0 + e) / 100, (1.0 + 0.5 * e) / 100) for e in list(epex.values())[:26]]
    ext.ingest_ekz_payload(_feed_in_payload(rows), now=_DAY)

    result = ext.external_market(slots, epex, now=_DAY, direction=ext.EXPORT)

    assert result.estimated == 4
    assert result.market[slots[0]] == pytest.approx(1.0 + 0.5 * 10.0)
    assert result.market[slots[-1]] == pytest.approx(1.0 + 0.5 * epex[slots[-1]])
    summary = ext.store_summary()
    assert (summary["export_slots"], summary["export_pairs"], summary["pairs"]) == (26, 26, 0)


def test_export_seam_prices_the_external_tariff_from_the_feed(store, tmp_path, monkeypatch):
    monkeypatch.setattr(
        ext, "external_tariff_id", lambda direction="import": "ekz_in" if direction == "export" else ""
    )
    ext.ingest_ekz_payload(_feed_in_payload([(0.22, 0.08313), (0.23, 0.05)]), now=_DAY)
    tariff = {
        "id": "ekz_in", "label": "EKZ Einspeisung", "type": "spot_hourly", "land": "CH",
        "supplier_id": "ekz", "prices_include_vat": False, "vat_percent": 0.0,
        "settlement_fee_cent_kwh": 0.0, "settlement_mtu": "15min",
    }
    path = tmp_path / "tariffs.json"
    path.write_text(
        json.dumps({"tariff_format": 1, "import_tariffs": [], "export_tariffs": [tariff]}),
        encoding="utf-8",
    )
    ref = pricing_reference(
        tariffs_path=str(path), grid_fees_path=None, import_tariff_id=None,
        export_tariff_id="ekz_in", timezone_name="Europe/Zurich", profile={"land": "CH"},
    )
    slots = [datetime(2026, 11, 1, 0, 0), datetime(2026, 11, 1, 0, 15)]

    points = price_points("export", slots, [30.0, 30.0], ref)

    assert [p.cent for p in points] == pytest.approx([8.313, 5.0])


@pytest.mark.parametrize("section", ["import_tariffs", "export_tariffs"])
def test_tariff_pickers_offer_only_quarter_hour_spot_tariffs(monkeypatch, section):
    from house_config.tariffs_store import ORIGIN_KEY, ORIGIN_USER
    from ui import ehal_mqtt_form

    spot = {ORIGIN_KEY: ORIGIN_USER, "type": "spot_hourly"}
    tariffs = {
        "default": dict(spot),
        "quarter": {**spot, "settlement_mtu": "15min"},
        "hourly": {**spot, "settlement_mtu": "60min"},
    }
    monkeypatch.setattr("ui.house_config_io.load_tariffs", lambda: {section: tariffs})
    options = (
        ehal_mqtt_form.price_tariff_options
        if section == "import_tariffs"
        else ehal_mqtt_form.price_export_tariff_options
    )
    assert options() == ["default", "quarter"]
