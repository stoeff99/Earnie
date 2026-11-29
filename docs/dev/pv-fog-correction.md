# PV fog correction

Fork feature (stoeff99/Earnie). Step 1 (**intraday correction from the weather station**)
is implemented; step 2 (**ICON fog check for tomorrow**) is planned.

## Problem

In winter the Mittelland often lies under high fog (Hochnebel) for days. The PV forecasts
miss it, and the live plan holds battery energy back for PV that never arrives.

Reference plant (12.76 kWp, 36°, −20°), daily PV energy:

| Day | Solcast | MeteoSwiss ICON (GTI/1000 × kWp) | Measured |
|---|---|---|---|
| 26.11. (fog) | 2.8 kWh | 5.7 kWh | 0.3 kWh |
| 27.11. (fog) | 17.6 kWh | 13.3 kWh | 1.6 kWh |
| 28.11. (sunny) | 15.3 kWh | 32.3 kWh | 21.6 kWh |

ICON places the fog in its low cloud layer (92–100 % on the fog days) but lets too much
radiation through, and on 29.11. it dissolved the fog at 12:00 (low cloud 0 %, mid/high
100 %) while it held all afternoon: weather station 74 W/m² at 11:50 (clear sky ≈ 335),
PV 1.24 kW. **No forecast reliably says when the fog ends; only measurement does.**

## Step 1: intraday correction (implemented)

`data/pv_intraday_correction.py`, called in `data/live_planning_matrix.assemble_live_planning_rows`
right after `get_hourly_pv_forecast_by_system_for_hours` — live planning only (Scenario
Explorer and backtesting do not pass there; off in shadow mode because it reads live values).

### Inputs

| Signal | Source | Role |
|---|---|---|
| `sens_solar_radiation` (W/m²) | Weather station, e.g. Weather4Lox `Weather/cur/sr` via EHAL-Com → MQTT topic map (plant-level read, added to `PLANT_HOUSE_LIVE_READ_FIELDS`) | **Regime**: fog or not. Independent of the plant state (curtailment, full battery). |
| Measured PV (kW) | `ehal_live.read_live_power_kw()["pv"]` | **Magnitude** of the correction, in the plant's own units. |
| Forecast PV (kW) | per system, any source | The series being corrected. |

### Model

1. Clearness `k = GHI_measured / GHI_clearsky`; clear sky by Haurwitz
   (`1098 · sin h · exp(−0.057 / sin h)`) at the configured location; mean over 30 min
   (samples in `runtime/pv_intraday_correction.json`, one per cycle).
2. `k < fog_clearness_max` ⇒ fog. Then `f = PV_measured / PV_forecast(now)`, clamped to
   `[min_factor, 1]` — only downward.
3. Today's slots: `PV · (f + (1 − f) · min(1, hours_ahead / fade_hours))`. Tomorrow untouched.
   Each cycle recomputes; a clearing sky ends the correction within one cycle.

Why the PV ratio and not a clear-sky PV model: in fog the plant is far below any
curtailment, so measured / forecast PV needs no calibration (no loss factor, no horizon
model). The radiation sensor decides *whether* to trust that ratio — on a sunny day with a
full battery the ratio would be wrong, but then `k` is high and nothing is corrected.

### Guards

- Sun below 8°: no correction (info).
- Radiation missing or older than `max_sensor_age_min`, or no measured PV: forecast
  unchanged, **WARNING** (no silent fallback, no substitute signal).
- Forecast for now below 0.1 kW: no ratio (dawn/dusk).

### Configuration

House profile block `pv_intraday_correction` (Hauskonfigurator → Standort, below the horizon):
`enabled`, `fog_clearness_max` (0.35), `fade_hours` (4), `min_factor` (0.05),
`max_sensor_age_min` (15). Every value is required when the block exists; the configurator
proposes them. User docs: `docs/konfiguration/batterie-pv.md#pv-nebelkorrektur`.

### Decisions on the earlier open questions

1. Missing radiation: raw forecast + WARNING.
2. Forecast clearness: replaced by the measured PV ratio (no `k_fc` needed).
3. Upward correction: no.
4. `Weather/cur/sr` is local: it tracks the plant (54 W/m² ↔ 0.8 kW, 74 W/m² ↔ 1.24 kW).

### Visibility

One log line per cycle (applied: factor, kWh rest of today before → after; not applied:
reason). Not yet: raw vs corrected PV in the Monitor chart.

## Step 2: ICON fog check for tomorrow (planned)

Day-ahead the expensive decision is the night grid charge. Proposal (discussion 29.11.):
keep Solcast / forecast.solar; in hours where MeteoSwiss ICON (`meteoswiss_icon_seamless`)
has **max(low, mid) cloud ≥ 90 %** (total cover minus high cloud — thin cirrus alone lets
much light through), cap the forecast at ICON's fog value. Do not trust ICON's hour of fog
*end*: a day with forecast morning fog counts as at risk for the whole day; step 1 lifts it
when the sun actually breaks through. The cloud layer choice stays configurable until the
comparison logger has data. Branch `feat/pv-meteoswiss-icon` has reusable ICON
fetch/parse/horizon code.

## Later

- Show raw vs corrected PV in the Monitor chart.
- Learn `fade_hours` from recorded `k` (how long fog holds on a given morning).
