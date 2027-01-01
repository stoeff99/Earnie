"""External import and feed-in prices from an MQTT feed (EKZ dynamic tariff, 15-min intervals).

The feed replaces the EPEX market price of exactly one user spot tariff
(``ehal.mqtt.price_tariff_id``); Earnie-TarEd still applies that tariff's markup, fee and VAT.
The EKZ series already contains grid use and levies, so that tariff gets no
``netznutzung`` on top (see :mod:`data.tared_slot_prices`).

Slots the feed has not published yet are estimated from EPEX with a linear fit
``external ≈ a + b · EPEX`` over stored (EPEX, external) pairs of the same slots. Too few
pairs is an error, never a guess.

A message with one price for every interval is EKZ's fallback without a dynamic tariff. Its
price is the tariff of those slots (store key ``flat_slots``), but it is no dynamic price:
heat pumps treat the slots as "ohne dynamische Preise" and the EPEX fit ignores them. The
newest message wins per slot (a later dynamic message replaces flat slots and vice versa).

The same message may carry the feed-in price (``feed_in_chf_per_kwh``). It replaces the
EPEX market price of one user spot export tariff (``ehal.mqtt.price_export_tariff_id``),
with its own store keys and its own EPEX fit.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

STORE_FILENAME = "external_import_prices.json"
KEEP_DAYS = 21
MIN_FIT_PAIRS = 24
# The EKZ LoxBerry plugin copies the last published value into every unpublished slot.
FORWARD_FILL_MIN_RUN = 4
_SLOT = timedelta(minutes=15)
IMPORT = "import"
EXPORT = "export"
# Direction → store keys (published, flat, EPEX pairs).
_STORE_KEYS = {
    IMPORT: ("slots", "flat_slots", "pairs"),
    EXPORT: ("export_slots", "flat_export_slots", "export_pairs"),
}
_ALL_KEYS = tuple(key for keys in _STORE_KEYS.values() for key in keys)
_lock = threading.Lock()


@dataclass(frozen=True)
class ParsedFeed:
    """Published slots (UTC slot start → Rp/kWh) of one feed message."""

    slots: dict[datetime, float]
    publication: datetime | None
    dropped_forward_fill: int
    # Every interval had the same price: EKZ sent no dynamic tariff (fallback price).
    flat: bool = False
    # Feed-in prices of the same slots; empty when the message carries none.
    export_slots: dict[datetime, float] = field(default_factory=dict)


@dataclass(frozen=True)
class ExternalMarket:
    """Market input for the external tariff: published values plus estimated gaps."""

    market: dict[datetime, float]
    estimated: int
    fit: tuple[float, float] | None


def _parse_ts(raw: object, where: str) -> datetime:
    try:
        stamp = datetime.fromisoformat(str(raw))
    except ValueError as exc:
        raise ValueError(f"Externe Preise: ungültiger Zeitstempel {raw!r} ({where}).") from exc
    if stamp.tzinfo is None:
        raise ValueError(f"Externe Preise: Zeitstempel ohne Zeitzone {raw!r} ({where}).")
    return stamp.astimezone(UTC)


def parse_ekz_intervals(payload: bytes | str) -> ParsedFeed:
    """``ekz/ems/tariffs/intervals`` JSON → published 15-min slots in Rp/kWh.

    Uses ``chf_per_kwh_sum`` (energy, grid use and levies, without VAT). ``total_chf`` adds a
    per-hour fee to a per-kWh price and is ignored. A trailing run of identical values is the
    plugin's copy of the last published slot: only its first slot counts. A message whose
    intervals all carry the same price is EKZ's fallback without dynamic prices: every slot
    keeps that price, with ``flat`` set.

    ``feed_in_chf_per_kwh`` is optional per interval and goes to ``export_slots``; the
    copied tail is cut at the same slot as the import price.
    """
    text = payload.decode("utf-8") if isinstance(payload, bytes) else str(payload)
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Externe Preise: kein gültiges JSON ({exc}).") from exc
    intervals = doc.get("intervals") if isinstance(doc, dict) else None
    if not isinstance(intervals, list):
        raise ValueError("Externe Preise: Feld 'intervals' (Liste) fehlt.")
    rows: list[tuple[datetime, float]] = []
    feed_in: dict[datetime, float] = {}
    for index, item in enumerate(intervals):
        where = f"intervals[{index}]"
        if not isinstance(item, dict):
            raise ValueError(f"Externe Preise: {where} ist kein Objekt.")
        start = _parse_ts(item.get("start_timestamp"), where)
        end = _parse_ts(item.get("end_timestamp"), where)
        if end - start != _SLOT:
            raise ValueError(f"Externe Preise: {where} ist kein 15-Minuten-Intervall.")
        try:
            chf = float(item["chf_per_kwh_sum"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Externe Preise: {where} ohne gültiges chf_per_kwh_sum.") from exc
        rows.append((start, chf * 100.0))
        if item.get("feed_in_chf_per_kwh") is not None:
            try:
                feed_in[start] = float(item["feed_in_chf_per_kwh"]) * 100.0
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Externe Preise: {where} mit ungültigem feed_in_chf_per_kwh."
                ) from exc
    rows.sort()
    run = 1
    while run < len(rows) and rows[-run - 1][1] == rows[-1][1]:
        run += 1
    flat = run >= FORWARD_FILL_MIN_RUN and run == len(rows)
    dropped = run - 1 if run >= FORWARD_FILL_MIN_RUN and not flat else 0
    kept = rows[: len(rows) - dropped]
    publication = doc.get("publication_timestamp")
    return ParsedFeed(
        slots=dict(kept),
        publication=_parse_ts(publication, "publication_timestamp") if publication else None,
        dropped_forward_fill=dropped,
        flat=flat,
        export_slots={slot: feed_in[slot] for slot, _ in kept if slot in feed_in},
    )


# --- store (runtime file, shared by daemon and UI) ------------------------------------------


def _store_path() -> str:
    from runtime_store.persist_paths import runtime_path

    return runtime_path(STORE_FILENAME)


def load_store() -> dict[str, Any]:
    try:
        with open(_store_path(), encoding="utf-8") as handle:
            doc = json.load(handle)
    except FileNotFoundError:
        return {key: {} for key in _ALL_KEYS}
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Externe Preise: {STORE_FILENAME} nicht lesbar ({exc}).") from exc
    for key in _ALL_KEYS:
        doc.setdefault(key, {})
    return doc


def _save_store(doc: dict[str, Any]) -> None:
    path = _store_path()
    tmp = f"{path}.tmp"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(doc, handle, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _prune(entries: dict[str, Any], now: datetime) -> dict[str, Any]:
    cutoff = now - timedelta(days=KEEP_DAYS)
    return {key: value for key, value in entries.items() if datetime.fromisoformat(key) >= cutoff}


def ingest_ekz_payload(payload: bytes | str, *, now: datetime | None = None) -> ParsedFeed:
    """Parse one feed message and merge its published slots into the store."""
    feed = parse_ekz_intervals(payload)
    stamp = now or datetime.now(UTC)
    with _lock:
        doc = load_store()
        for direction, values in ((IMPORT, feed.slots), (EXPORT, feed.export_slots)):
            published_key, flat_key, pairs_key = _STORE_KEYS[direction]
            incoming = {slot.isoformat(): value for slot, value in values.items()}
            target, other = (
                (flat_key, published_key) if feed.flat else (published_key, flat_key)
            )
            updated = {**doc[target], **incoming}
            remaining = {key: v for key, v in doc[other].items() if key not in incoming}
            doc[target] = _prune(updated, stamp)
            doc[other] = _prune(remaining, stamp)
            doc[pairs_key] = _prune(dict(doc[pairs_key]), stamp)
        doc["received_at"] = stamp.isoformat()
        if feed.publication is not None:
            doc["publication"] = feed.publication.isoformat()
        _save_store(doc)
    if feed.flat:
        logger.warning(
            "External prices: EKZ sent %d slots all at %.2f Rp/kWh — no dynamic prices; "
            "stored as flat tariff (heat pumps follow 'Ohne dynamische Preise')",
            len(feed.slots),
            next(iter(feed.slots.values())),
        )
        return feed
    last = max(feed.slots) if feed.slots else None
    logger.info(
        "External prices: %d slots (%d with feed-in) stored up to %s (%d copied slots ignored)",
        len(feed.slots),
        len(feed.export_slots),
        last.isoformat() if last else "-",
        feed.dropped_forward_fill,
    )
    return feed


def published_price_flags(slot_starts: Sequence[datetime], timezone_name: str) -> list[bool] | None:
    """Per slot: True when the feed published a dynamic price for it (flat slots: False).

    ``None`` without a configured price feed (``ehal.mqtt.price_tariff_id``): every price is
    then a real tariff price. Naive slot starts are local time in ``timezone_name``.
    """
    from zoneinfo import ZoneInfo

    if not external_tariff_id():
        return None
    zone = ZoneInfo(timezone_name)
    published = {datetime.fromisoformat(key) for key in load_store()["slots"]}
    flags: list[bool] = []
    for start in slot_starts:
        local = start if start.tzinfo is not None else start.replace(tzinfo=zone)
        flags.append(local.astimezone(UTC) in published)
    return flags


def store_summary() -> dict[str, Any]:
    """For the UI: number of slots, last published slot end, last receive time.

    ``slots`` / ``until`` count dynamic and flat slots; ``flat`` the flat ones alone,
    ``export_slots`` the slots with a feed-in price.
    """
    doc = load_store()
    slots = sorted(datetime.fromisoformat(key) for key in {**doc["slots"], **doc["flat_slots"]})
    return {
        "slots": len(slots),
        "flat": len(doc["flat_slots"]),
        "until": (slots[-1] + _SLOT).isoformat() if slots else None,
        "received_at": doc.get("received_at"),
        "publication": doc.get("publication"),
        "pairs": len(doc["pairs"]),
        "export_slots": len({**doc["export_slots"], **doc["flat_export_slots"]}),
        "export_pairs": len(doc["export_pairs"]),
    }


# --- pricing -------------------------------------------------------------------------------


def fit_epex(pairs: Sequence[tuple[float, float]]) -> tuple[float, float]:
    """Least squares ``external = a + b · epex``; too few or flat pairs is an error."""
    if len(pairs) < MIN_FIT_PAIRS:
        raise ValueError(
            f"Externe Preise: nur {len(pairs)} Viertelstunden mit externem Preis und EPEX "
            f"(mindestens {MIN_FIT_PAIRS}) – fehlende Slots lassen sich noch nicht aus EPEX "
            "schätzen. Den Preis-Feed (Smarthome-Backend → MQTT-Broker) prüfen."
        )
    xs = [epex for epex, _ in pairs]
    ys = [value for _, value in pairs]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    var_x = sum((x - mean_x) ** 2 for x in xs)
    if var_x <= 1e-9:
        raise ValueError("Externe Preise: EPEX ohne Schwankung – keine Schätzung möglich.")
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / var_x
    return mean_y - slope * mean_x, slope


def external_market(
    utc_slots: Sequence[datetime],
    epex: Mapping[datetime, float],
    *,
    now: datetime | None = None,
    direction: str = IMPORT,
) -> ExternalMarket:
    """Market input for the external tariff on ``utc_slots`` (UTC slot starts).

    Records new (EPEX, external) pairs for the fit, then estimates unpublished slots.
    ``now`` is the reference time for pruning old pairs (default: the wall clock).
    """
    published_key, flat_key, pairs_key = _STORE_KEYS[direction]
    with _lock:
        doc = load_store()
        published = {datetime.fromisoformat(key): float(v) for key, v in doc[published_key].items()}
        flat = {datetime.fromisoformat(key): float(v) for key, v in doc[flat_key].items()}
        pairs = {datetime.fromisoformat(key): tuple(v) for key, v in doc[pairs_key].items()}
        new_pairs = {
            slot: (float(epex[slot]), published[slot])
            for slot in utc_slots
            if slot in published and slot in epex and pairs.get(slot) != (float(epex[slot]), published[slot])
        }
        if new_pairs:
            pairs.update(new_pairs)
            doc[pairs_key] = _prune(
                {slot.isoformat(): list(pair) for slot, pair in pairs.items()},
                now or datetime.now(UTC),
            )
            _save_store(doc)
    known = {**flat, **published}
    market = {slot: known[slot] for slot in utc_slots if slot in known}
    missing = [slot for slot in utc_slots if slot not in known]
    if not missing:
        return ExternalMarket(market=market, estimated=0, fit=None)
    a, b = fit_epex(list(pairs.values()))
    for slot in missing:
        if slot not in epex:
            raise ValueError(
                f"Externe Preise: Slot {slot.isoformat()} hat weder einen externen Preis "
                "noch einen EPEX-Preis für die Schätzung."
            )
        market[slot] = a + b * float(epex[slot])
    return ExternalMarket(market=market, estimated=len(missing), fit=(a, b))


def external_tariff_id(direction: str = IMPORT) -> str:
    """User tariff of one direction priced from the feed; empty = none.

    ``ehal.mqtt.price_tariff_id`` (import) / ``price_export_tariff_id`` (export).
    """
    import config

    key = {
        IMPORT: "EHAL_MQTT_PRICE_TARIFF_ID",
        EXPORT: "EHAL_MQTT_PRICE_EXPORT_TARIFF_ID",
    }[direction]
    return str(config.get(key) or "").strip()
