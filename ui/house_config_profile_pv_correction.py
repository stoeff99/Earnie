"""House-profile section „PV-Nebelkorrektur“: intraday fog correction from the weather station.

The block ``pv_intraday_correction`` belongs to the house profile. Switching off keeps the
values (``enabled: false``); a profile that never had the block gets none.
"""
from __future__ import annotations

import streamlit as st

from data.pv_intraday_correction import PROFILE_KEY, PROPOSAL, RADIATION_EHAL_ID
from ui.form_layout import labeled_checkbox, labeled_number_input
from ui.house_config_profile_session import _scoped_key


def _key(session_scope: str, name: str) -> str:
    return _scoped_key(session_scope, f"house_pv_correction_{name}")


def _radiation_status() -> str:
    from runtime_store.ehal_push_inbox import load_inbox

    row = load_inbox().get(RADIATION_EHAL_ID) or {}
    if row.get("last_ts"):
        return f"Letzter Wert von `{RADIATION_EHAL_ID}`: {row.get('raw')} W/m² um {row.get('last_ts')}."
    return (
        f"Noch kein Wert für `{RADIATION_EHAL_ID}` empfangen. In **EHAL-Com → MQTT** das Topic "
        "der Wetterstation (z. B. `Weather/cur/sr`) diesem Signal zuordnen."
    )


def render_pv_correction_section(existing: dict, *, session_scope: str) -> dict:
    """The profile's ``pv_intraday_correction`` block from the form ({}: none)."""
    stored = existing.get(PROFILE_KEY) if isinstance(existing, dict) else None
    stored = stored if isinstance(stored, dict) else {}
    enabled = bool(
        labeled_checkbox(
            "PV-Nebelkorrektur (Wetterstation)",
            value=bool(stored.get("enabled", False)),
            key=_key(session_scope, "enabled"),
            help=(
                "Ein: Zeigt die Globalstrahlung der Wetterstation Hochnebel, senkt Earnie die "
                "PV-Prognose für den Rest des Tages auf das gemessene Verhältnis und lässt sie "
                "über die Rückkehrzeit wieder zur Prognose steigen. Nur Live-Planung."
            ),
        )
    )
    if not enabled:
        if not stored:
            return {}
        return {PROFILE_KEY: {**stored, "enabled": False}}
    values: dict[str, float] = {}
    with st.expander("PV-Nebelkorrektur", expanded=True):
        st.caption(_radiation_status())
        values["fog_clearness_max"] = float(
            labeled_number_input(
                "Nebel unter Klarheitsindex",
                min_value=0.05,
                max_value=0.9,
                step=0.05,
                format="%.2f",
                value=float(stored.get("fog_clearness_max", PROPOSAL["fog_clearness_max"])),
                key=_key(session_scope, "fog_clearness_max"),
                help="Gemessene / theoretische Strahlung bei klarem Himmel. Hochnebel ≈ 0,1–0,3.",
            )
        )
        values["fade_hours"] = float(
            labeled_number_input(
                "Rückkehr zur Prognose (h)",
                min_value=0.5,
                max_value=24.0,
                step=0.5,
                format="%g",
                value=float(stored.get("fade_hours", PROPOSAL["fade_hours"])),
                key=_key(session_scope, "fade_hours"),
            )
        )
        values["min_factor"] = float(
            labeled_number_input(
                "Mindestfaktor",
                min_value=0.0,
                max_value=1.0,
                step=0.05,
                format="%.2f",
                value=float(stored.get("min_factor", PROPOSAL["min_factor"])),
                key=_key(session_scope, "min_factor"),
            )
        )
        values["max_sensor_age_min"] = float(
            labeled_number_input(
                "Strahlungswert höchstens (min) alt",
                min_value=1.0,
                max_value=120.0,
                step=1.0,
                format="%g",
                value=float(stored.get("max_sensor_age_min", PROPOSAL["max_sensor_age_min"])),
                key=_key(session_scope, "max_sensor_age_min"),
            )
        )
    return {PROFILE_KEY: {"enabled": True, **values}}
