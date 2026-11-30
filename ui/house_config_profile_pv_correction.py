"""House-profile section „PV-Nebelkorrektur“: intraday fog correction from the weather station.

The block ``pv_intraday_correction`` belongs to the house profile. Switching off keeps the
values (``enabled: false``); a profile that never had the block gets none.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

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


def _fog_status() -> tuple[dict, datetime]:
    import config
    from data.pv_fog_status import load_status
    from runtime_store.planning_clock import planning_now

    return load_status(), planning_now(ZoneInfo(config.get_planning_timezone()))


def render_fog_summary(existing: dict) -> None:
    """One line: which fog correction changes the PV forecast for which day."""
    from data.pv_fog_status import active_summary
    from data.pv_icon_fog_check import PROFILE_KEY as FOG_KEY

    blocks = [existing.get(key) if isinstance(existing, dict) else None for key in (PROFILE_KEY, FOG_KEY)]
    if not any(isinstance(block, dict) and block.get("enabled") for block in blocks):
        return
    status, now = _fog_status()
    st.info(active_summary(status, now))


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
        from data.pv_fog_status import intraday_line

        st.caption(intraday_line(*_fog_status()))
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


_LAYER_LABELS = {
    "low_mid": "tiefe oder mittlere Wolken (ohne dünne hohe Wolken)",
    "total": "Gesamtbewölkung",
}


def render_fog_check_section(existing: dict, *, session_scope: str) -> dict:
    """The profile's ``pv_icon_fog_check`` block from the form ({}: none)."""
    from data.pv_icon_fog_check import PROFILE_KEY as FOG_KEY
    from data.pv_icon_fog_check import PROPOSAL as FOG_PROPOSAL
    from ui.form_layout import labeled_selectbox

    stored = existing.get(FOG_KEY) if isinstance(existing, dict) else None
    stored = stored if isinstance(stored, dict) else {}
    enabled = bool(
        labeled_checkbox(
            "ICON-Nebelprüfung (Prognose)",
            value=bool(stored.get("enabled", False)),
            key=_key(session_scope, "fog_check_enabled"),
            help=(
                "Ein: In Stunden, in denen das Wettermodell von MeteoSwiss (ICON) Hochnebel "
                "erwartet, begrenzt Earnie die PV-Prognose (Solcast / forecast.solar) auf den "
                "Nebelwert von ICON. Wirkt auf die nächsten Tage; heute nur, solange die "
                "PV-Nebelkorrektur noch nicht misst. Nur Live-Planung."
            ),
        )
    )
    if not enabled:
        if not stored:
            return {}
        return {FOG_KEY: {**stored, "enabled": False}}
    with st.expander("ICON-Nebelprüfung", expanded=True):
        from data.pv_fog_status import icon_line

        st.caption(icon_line(*_fog_status()))
        layers = labeled_selectbox(
            "Nebel erkennen an",
            options=list(_LAYER_LABELS),
            format_func=lambda value: _LAYER_LABELS[value],
            index=list(_LAYER_LABELS).index(
                str(stored.get("cloud_layers", FOG_PROPOSAL["cloud_layers"]))
            ),
            key=_key(session_scope, "fog_check_layers"),
        )
        threshold = labeled_number_input(
            "Nebel ab Bewölkung (%)",
            min_value=0.0,
            max_value=100.0,
            step=5.0,
            format="%g",
            value=float(stored.get("fog_cloud_pct", FOG_PROPOSAL["fog_cloud_pct"])),
            key=_key(session_scope, "fog_check_pct"),
        )
        factor = labeled_number_input(
            "Nebelfaktor",
            min_value=0.0,
            max_value=1.0,
            step=0.05,
            format="%.2f",
            value=float(stored.get("fog_factor", FOG_PROPOSAL["fog_factor"])),
            key=_key(session_scope, "fog_check_factor"),
            help="PV in Nebelstunden höchstens: ICON-Einstrahlung / 1000 × kWp × Nebelfaktor.",
        )
        hold = labeled_checkbox(
            "Morgennebel gilt bis Tagesende",
            value=bool(stored.get("hold_rest_of_day", FOG_PROPOSAL["hold_rest_of_day"])),
            key=_key(session_scope, "fog_check_hold"),
            help=(
                "ICON löst Hochnebel oft zu früh auf. Ein: Erwartet ICON vor 12 Uhr Nebel, "
                "zählt der Rest des Tages ebenfalls als Nebel."
            ),
        )
    return {
        FOG_KEY: {
            "enabled": True,
            "fog_factor": float(factor),
            "fog_cloud_pct": float(threshold),
            "cloud_layers": str(layers),
            "hold_rest_of_day": bool(hold),
        }
    }
