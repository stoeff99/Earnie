# App API (`/api/v1`)

Read-only JSON API for companion apps such as a phone app. The daemon (`main.py`) serves it on its HTTP port (default **8541**), next to the EHAL push endpoints. Code: `integrations/app_api.py`, wired in `integrations/ehal_request_http.py`. Operator setup (German): [Betrieb](../einrichtung/betrieb.md#app-schnittstelle-nur-lesen).

All answers come from files the daemon already writes. A request reads no hub, starts no optimization and writes nothing. The values are therefore as old as the last optimizer run (normally up to 15 minutes); `completed_at` and `age_seconds` say how old.

## Access

- `Authorization: Bearer <EARNIE_API_TOKEN>` on every request. The token is separate from `EARNIE_PUSH_TOKEN`.
- Without `EARNIE_API_TOKEN` the API is off (`403 api_disabled`).
- The token is not accepted in the URL, where it would end up in logs.
- The port speaks plain HTTP. Use it in the LAN or through a VPN only.

## Conventions

- Within v1, fields are only added, never renamed or removed. Clients ignore unknown fields.
- Timestamps are ISO 8601 with UTC offset, in the planning timezone (`timezone`).
- Power is kW. `battery_kw` > 0 = charging, `grid_kw` > 0 = import. The live dict and EHAL use the opposite battery sign; the API converts.
- Amounts are in `currency` (`EUR` / `CHF`); `…_ct_kwh` prices are in its hundredths (cent / Rappen).
- `null` means not known. It is never replaced by 0.

Errors are `{"error": code, "message": text}`:

| Status | `error` | Meaning |
|--------|---------|---------|
| 400 | `bad_date` | `date` missing, malformed or in the future |
| 401 | `unauthorized` | Missing or wrong token |
| 403 | `api_disabled` | `EARNIE_API_TOKEN` is not set |
| 404 | `not_found` / `no_plan` | Unknown path / the optimizer has not saved a plan yet |
| 500 | `internal` | Failure, details in `earnie.log` |

## `GET /api/v1/summary`

| Field | Content |
|-------|---------|
| `api_version`, `earnie_version`, `server_time`, `timezone`, `currency` | Server information |
| `daemon` | `heartbeat_at`, `heartbeat_fresh` (not older than 180 s) |
| `last_run` | `null` before the first run, else the fields below |
| `last_run.completed_at`, `.age_seconds`, `.trigger`, `.silent_mode` | When and why the run started |
| `last_run.battery` | `soc_percent`, `soc_percent_by_id`, `mode` (0–3), `mode_key` (`auto`, `force_charge`, `hold`, `force_discharge`), `target_power_kw`, `target_soc_percent`, `plan_kw` |
| `last_run.price` | `import_ct_kwh`, `feed_in_ct_kwh` |
| `last_run.power` | Measured `pv_kw`, `house_kw`, `baseload_kw`, `grid_kw`, `battery_kw`, `consumers[]` (`id`, `name`, `kw`); `null` without valid telemetry |
| `savings` | Lifetime savings as on the Monitor: `status`, `since`, `days`, `incomplete_days`, `total` |

`savings.status`: `ok`, `no_data` (nothing booked yet), `not_started` (no ledger yet, or a new calculation version has not started counting) or `unreadable`. `total` is `null` unless the status is `ok`.

## `GET /api/v1/plan`

The last saved optimizer plan: `completed_at`, `age_seconds`, `slot_minutes`, `forecast` (`cost`, `baseline_cost`, `savings` over the whole horizon) and `slots[]`:

`start`, `import_ct_kwh`, `feed_in_ct_kwh`, `price_extrapolated`, `pv_forecast_kw`, `baseload_kw`, `grid_kw`, `battery_kw`, `soc_percent` (at slot start), `consumers_kw` (name → kW, names as in the Monitor chart).

## `GET /api/v1/history?date=YYYY-MM-DD`

One calendar day from the production log; today ends before the running slot. Each slot has `start`, `present`, `import_ct_kwh`, `feed_in_ct_kwh`, `pv_kw` (measured), `pv_forecast_kw`, `baseload_kw`, `grid_kw`, `battery_kw` (measured), `battery_plan_kw`, `soc_percent` and `consumers_kw`. Slots without a log entry have `present: false` and `null` values; `missing_slots` counts them.

Daylight saving time: the skipped hour in spring has no slots (92 that day). The log stores local time without an offset, so the repeated hour in autumn appears once (96 slots).
