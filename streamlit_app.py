"""Dive planner web interface."""

import base64
import datetime
import importlib.metadata
import json
import os
import sys

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dive_plan import (  # noqa: E402
    ASCENT_RATE,
    BACK_GAS,
    BACK_GAS_PRESSURE,
    BACK_GAS_VOL,
    DECO_50_PRESSURE,
    DECO_50_VOL,
    DECO_O2_PRESSURE,
    DECO_O2_VOL,
    DESCENT_RATE,
    FILL_TEMP_C,
    GF_HIGH,
    GF_LOW,
    SAC_BOTTOM,
    SAC_DECO,
    SURFACE_PRESSURE,
    WATER_TEMP_C,
    _gas_density_gl,
    calc_travel_gas_min,
    calculate_best_mix,
    find_max_bottom_time,
    run_scenario,
)
from gas_planning import calc_switch_depth  # noqa: E402
from sticker import (  # noqa: E402
    LEAN,
    RICH,
    STICKER_DPI,
    STICKER_H,
    STICKER_W,
    TitleItem,
    build_grid,
    lost_set,
    png_bytes,
    render_back_gas_sticker,
    render_deco_gas_stickers,
    render_neck_sticker,
    render_sticker,
)

st.set_page_config(
    page_title="Dive Planner",
    page_icon="🤿",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ─── URL query param helpers ──────────────────────────────────────────────────
_qp = st.query_params


def _qpi(key, default):
    try:
        return int(_qp[key])
    except:
        return default


def _qpf(key, default):
    try:
        return float(_qp[key])
    except:
        return default


def _qpb(key, default):
    try:
        return _qp[key].lower() in ("1", "true", "yes")
    except:
        return default


# ─── Units (display-only — every internal calculation stays metric) ───────────
M_PER_FT = 0.3048


def to_display_depth(m, unit):
    """Convert a metric depth [m] to the active display unit."""
    return m / M_PER_FT if unit == "imperial" else m


def from_display_depth(v, unit):
    """Convert a value in the active display unit back to metres."""
    return v * M_PER_FT if unit == "imperial" else v


def depth_unit_label(unit):
    return "ft" if unit == "imperial" else "m"


def fmt_depth(m, unit, decimals=0):
    return f"{to_display_depth(m, unit):.{decimals}f}{depth_unit_label(unit)}"


def fmt_time(minutes, decimals=0):
    """Always 'N min' — never a bare quote mark, which reads as feet to anyone
    from an imperial-diving background."""
    return f"{minutes:.{decimals}f} min"


# ─── Scenario definitions ─────────────────────────────────────────────────────
from scenario_helpers import (  # noqa: E402
    _SCENARIO_COLS,
    _STICKER_COLS,
    _default_short,
    _EMERGENCY_ASCENT_RATE,
    _default_scenario_rows,
    _parse_dim,
    _resolve_lost,
    _row_to_call_kwargs,
    _build_contingency_specs,
    _scenarios_to_b64,
    _b64_to_scenarios_df,
)

with st.sidebar:
    st.title("🤿 Dive Planner")

    # Plan name + date — printed on the sticker. Both persist in the URL so a
    # bookmarked plan keeps them.
    plan_name = st.text_input(
        "Plan name", value=_qp.get("name", ""), placeholder="e.g. Cave Dive 3", max_chars=40
    )
    try:
        _plan_date_default = datetime.date.fromisoformat(_qp.get("date", ""))
    except ValueError:
        _plan_date_default = datetime.date.today()
    plan_date = st.date_input("Dive date", value=_plan_date_default, format="DD/MM/YYYY")

    # Actual widget lives in the Settings expander below; read the persisted value
    # here (same early-read pattern as o2_narcotic) since several widgets above
    # Settings need it for their unit-converted min/max/value.
    depth_unit = _qp.get("units", "metric")

    st.subheader("Depth & Time")
    _depth_default_m = _qpi("depth", 40)
    depth = round(
        from_display_depth(
            st.number_input(
                f"Depth ({depth_unit_label(depth_unit)})",
                min_value=int(round(to_display_depth(10, depth_unit))),
                max_value=int(round(to_display_depth(200, depth_unit))),
                value=int(round(to_display_depth(_depth_default_m, depth_unit))),
                step=1,
            ),
            depth_unit,
        )
    )
    auto_time = st.checkbox(
        "Auto bottom time",
        value=_qpb("auto_time", True),
        help="Find max bottom time where all contingency scenarios (deeper, longer, lost deco gas) have gas remaining",
    )
    manual_bt_val = None
    if not auto_time:
        manual_bt_val = int(
            st.number_input(
                "Bottom time (min)",
                min_value=5,
                max_value=120,
                value=_qpi("manual_bt", 31),
                step=1,
            )
        )

    st.subheader("Gases & Cylinders")
    _bm_o2 = st.session_state.pop("_bm_apply_o2", None)
    _bm_he = st.session_state.pop("_bm_apply_he", None)
    _h2_mode = st.session_state.get("_h2_mode", False)
    _travel_mode = st.session_state.get("_travel_mode", False)

    _col_lean_on, _col_rich_on = st.columns(2)
    lean_enabled = _col_lean_on.checkbox("Lean gas", value=_qpb("lean_on", True))
    rich_enabled = _col_rich_on.checkbox("Rich gas", value=_qpb("rich_on", True))

    # Travel row prepended when back gas is hypoxic (O2% < 18)
    _bi = 1 if _travel_mode else 0  # back-gas row index
    _labels = (
        (["Travel"] if _travel_mode else [])
        + ["Back"]
        + (["Lean"] if lean_enabled else [])
        + (["Rich"] if rich_enabled else [])
    )
    _tv = [_qpi("tv_o2", 21)] if _travel_mode else []
    _th = [_qpi("tv_he", 0)] if _travel_mode else []
    _tb = [_qpi("tv_bar", 230)] if _travel_mode else []
    _tvol = [_qpf("tv_vol", 24.4)] if _travel_mode else []

    _o2_row = [_bm_o2 if _bm_o2 is not None else _qpi("o2", 21)]
    _he_row = [_bm_he if _bm_he is not None else _qpi("he", 0)]
    _bar_row = [_qpi("bgp", 230)]
    _vol_row = [_qpf("bgv", 24.4)]
    if lean_enabled:
        _o2_row.append(_qpi("lo2", 50))
        _he_row.append(_qpi("lhe", 0))
        _bar_row.append(_qpi("lp", 200))
        _vol_row.append(_qpf("lv", 11.1))
    if rich_enabled:
        _o2_row.append(_qpi("ro2", 100))
        _he_row.append(_qpi("rhe", 0))
        _bar_row.append(_qpi("rp", 200))
        _vol_row.append(_qpf("rv", 11.1))

    _gas_defaults_data = {
        "Gas": _labels,
        "O2%": _tv + _o2_row,
        "He%": _th + _he_row,
    }
    if _h2_mode:
        _trailing_zeros = [0] * (int(lean_enabled) + int(rich_enabled))
        _gas_defaults_data["H2%"] = (
            ([0] if _travel_mode else []) + [_qpi("h2_bg", 0)] + _trailing_zeros
        )
    _gas_defaults_data["Bar"] = _tb + _bar_row
    _gas_defaults_data["Litres"] = _tvol + _vol_row

    _col_config_gas = {
        "Gas": st.column_config.TextColumn(disabled=True, width="small"),
        "O2%": st.column_config.NumberColumn(
            min_value=1,
            max_value=100,
            step=1,
            format="%d",
            width="small",
            help="Back gas O2% < 18% adds a Travel row. ≤ 4% enables 🧪 H₂ mode.",
        ),
        "He%": st.column_config.NumberColumn(
            min_value=0, max_value=90, step=1, format="%d", width="small"
        ),
        "Bar": st.column_config.NumberColumn(
            min_value=50, max_value=300, step=5, format="%d", width="small"
        ),
        "Litres": st.column_config.NumberColumn(
            min_value=3.0, max_value=30.0, step=0.1, format="%.1f", width="small"
        ),
    }
    if _h2_mode:
        _col_config_gas["H2%"] = st.column_config.NumberColumn(
            min_value=0, max_value=95, step=1, format="%d", width="small"
        )
    _gas_table = st.data_editor(
        pd.DataFrame(_gas_defaults_data),
        column_config=_col_config_gas,
        hide_index=True,
        width="stretch",
        key=f"gas_table_{int(_travel_mode)}_{int(lean_enabled)}_{int(rich_enabled)}_{int(_h2_mode)}",
        num_rows="fixed",
    )
    o2 = int(_gas_table.iloc[_bi]["O2%"])
    he = int(_gas_table.iloc[_bi]["He%"])
    h2 = (
        int(_gas_table.iloc[_bi]["H2%"])
        if (_h2_mode and "H2%" in _gas_table.columns)
        else 0
    )
    st.session_state["_h2_mode"] = o2 <= 4
    st.session_state["_travel_mode"] = o2 < 18
    back_gas_pressure = int(_gas_table.iloc[_bi]["Bar"])
    back_gas_vol = float(_gas_table.iloc[_bi]["Litres"])

    _next_row = _bi + 1
    if lean_enabled:
        lean_o2 = int(_gas_table.iloc[_next_row]["O2%"])
        lean_he = int(_gas_table.iloc[_next_row]["He%"])
        lean_switch = int(calc_switch_depth(lean_o2 / 100.0))
        deco_50_pressure = int(_gas_table.iloc[_next_row]["Bar"])
        deco_50_vol = float(_gas_table.iloc[_next_row]["Litres"])
        _next_row += 1
    else:
        lean_o2 = lean_he = lean_switch = None
        deco_50_pressure = _qpi("lp", 200)
        deco_50_vol = _qpf("lv", 11.1)

    if rich_enabled:
        rich_o2 = int(_gas_table.iloc[_next_row]["O2%"])
        rich_he = int(_gas_table.iloc[_next_row]["He%"])
        rich_switch = int(calc_switch_depth(rich_o2 / 100.0))
        deco_o2_pressure = int(_gas_table.iloc[_next_row]["Bar"])
        deco_o2_vol = float(_gas_table.iloc[_next_row]["Litres"])
    else:
        rich_o2 = rich_he = rich_switch = None
        deco_o2_pressure = _qpi("rp", 200)
        deco_o2_vol = _qpf("rv", 11.1)

    back_gas = (o2, he, h2)

    if _travel_mode:
        travel_o2 = int(_gas_table.iloc[0]["O2%"])
        travel_he = int(_gas_table.iloc[0]["He%"])
        travel_bar = int(_gas_table.iloc[0]["Bar"])
        travel_vol = float(_gas_table.iloc[0]["Litres"])
        _unit_lbl = depth_unit_label(depth_unit)
        _sw_label = (
            f"Switch to H2 gas at ({_unit_lbl})"
            if _h2_mode
            else f"Switch to back gas at ({_unit_lbl})"
        )
        _sw_help = (
            "Depth where you switch from travel gas to H2 back gas (~40 m typical)."
            if _h2_mode
            else "Depth where you switch from travel gas to back gas."
        )
        _h2_sd_default_m = _qpi("h2_sd", 40)
        h2_switch = round(
            from_display_depth(
                st.number_input(
                    _sw_label,
                    min_value=int(round(to_display_depth(0, depth_unit))),
                    max_value=int(round(to_display_depth(60, depth_unit))),
                    value=int(round(to_display_depth(_h2_sd_default_m, depth_unit))),
                    step=5,
                    help=_sw_help,
                    key="h2_sd_inp",
                ),
                depth_unit,
            )
        )
    else:
        travel_o2, travel_he, h2_switch = 21, 0, 40
        travel_bar, travel_vol = 230, 24.4

    st.subheader("Deco Model")
    col1, col2 = st.columns(2)
    gf_low = (
        col1.number_input(
            "GF low %", min_value=10, max_value=100, value=_qpi("gfl", 50), step=5
        )
        / 100
    )
    gf_high = (
        col2.number_input(
            "GF high %", min_value=10, max_value=100, value=_qpi("gfh", 80), step=5
        )
        / 100
    )

    st.subheader("Rates")
    col1, col2 = st.columns(2)
    descent_rate = int(
        col1.number_input(
            "Descent (m/min)", min_value=5, max_value=40, value=_qpi("dr", 20), step=1
        )
    )
    ascent_rate = int(
        col2.number_input(
            "Ascent deep (m/min)",
            min_value=3,
            max_value=20,
            value=_qpi("ar", 10),
            step=1,
            help="Ascent rate from depth to 6m.",
        )
    )
    col1, col2 = st.columns(2)
    _ar_s_default = _qpf("ar_s", 3.0)
    ascent_rate_shallow = col1.number_input(
        "Ascent shallow (m/min)",
        min_value=0.5,
        max_value=10.0,
        value=_ar_s_default,
        step=0.5,
        format="%.1f",
        help="Ascent rate from 6m to surface.",
    )
    # Build segmented ascent profile: fast to 6m, slow 6m→surface
    if ascent_rate_shallow != ascent_rate:
        ascent_rate_profile = [(6, float(ascent_rate)), (0, float(ascent_rate_shallow))]
    else:
        ascent_rate_profile = float(ascent_rate)

    st.subheader("Extra stops")
    enable_stop = st.checkbox(
        "S-drill on descent",
        value=_qpb("sdrill", False),
        help="A planned stop on the way down, e.g. a shallow S-drill / bubble check.",
    )
    descent_stops_tuple = None
    s_depth = _qpi("sd", 5)
    s_time = _qpi("st", 1)
    if enable_stop:
        col1, col2 = st.columns(2)
        s_depth = round(
            from_display_depth(
                col1.number_input(
                    f"Depth ({depth_unit_label(depth_unit)})",
                    min_value=int(round(to_display_depth(3, depth_unit))),
                    max_value=int(round(to_display_depth(20, depth_unit))),
                    value=int(round(to_display_depth(s_depth, depth_unit))),
                    step=1,
                ),
                depth_unit,
            )
        )
        s_time = int(
            col2.number_input(
                "Duration (min)", min_value=1, max_value=30, value=s_time, step=1
            )
        )
        descent_stops_tuple = ((s_depth, s_time),)

    # Ascent gas switches: a minimum stop, shown in the table. URL: gs_time=0 means off.
    # Older URLs may carry a fractional value (the input used to step by 0.5).
    _gs_url = max(0, int(round(_qpf("gs_time", 1.0))))
    switch_stop_on = st.checkbox(
        "Minimum stop at gas switches",
        value=_gs_url > 0,
        help=(
            "Stop for at least this long at each gas switch on the way up, to get "
            "the switch done calmly. If deco needs a longer stop there, the longer "
            "time is used. A switch between the 3 m stops (e.g. EAN80 at 10 m) gets "
            "its own stop; the deco stops stay on the 3 m grid."
        ),
    )
    gs_time = 0
    if switch_stop_on:
        gs_time = int(
            st.number_input(
                "Minimum switch stop (min)",
                min_value=1,
                max_value=10,
                value=max(1, _gs_url),
                step=1,
                key="gs_time_input",
            )
        )

    # Descent gas switches only exist with a travel gas (H2 mode). URL: gs_desc=0 means off.
    _gs_desc_url = max(0, _qpi("gs_desc", 0))
    gs_desc_time = 0
    if _travel_mode:
        desc_switch_on = st.checkbox(
            "Pause at gas switches on descent",
            value=_gs_desc_url > 0,
            help="Off = switch on the fly on the way down.",
        )
        if desc_switch_on:
            gs_desc_time = int(
                st.number_input(
                    "Descent switch pause (min)",
                    min_value=1,
                    max_value=10,
                    value=max(1, _gs_desc_url),
                    step=1,
                    key="gs_desc_input",
                )
            )
    else:
        gs_desc_time = _gs_desc_url  # keep the URL value while the option is hidden

    st.subheader("Gas Consumption")
    col1, col2 = st.columns(2)
    sac_bottom = int(
        col1.number_input(
            "SAC bottom (L/min)",
            min_value=10,
            max_value=40,
            value=_qpi("sac_bot", 20),
            step=1,
        )
    )
    sac_deco = int(
        col2.number_input(
            "SAC deco (L/min)",
            min_value=10,
            max_value=30,
            value=_qpi("sac_dec", 17),
            step=1,
        )
    )

    # Read o2_narcotic early so Best Mix Calculator can use it; checkbox defined in Settings below.
    o2_narcotic = _qpb("o2_narc", False)
    with st.expander("🧪 Best Mix Calculator", expanded=False):
        # Deepest contingency: scan enabled scenario rows for the worst-case depth.
        # We can't use `results` here (sidebar runs before compute), so parse the df directly.
        _scen_rows_bm = st.session_state.get("scenarios_df")
        if _scen_rows_bm is not None:
            _enabled_rows = _scen_rows_bm[_scen_rows_bm["enabled"].astype(bool)]
            _candidate_depths = [
                _parse_dim(str(r["depth"]), depth) for _, r in _enabled_rows.iterrows()
            ]
            _bm_depth = max(_candidate_depths) if _candidate_depths else depth + 3
        else:
            _bm_depth = depth + 3
        if _bm_depth == depth:
            st.caption(
                f"Calculated for {fmt_depth(_bm_depth, depth_unit)} (no deeper contingency scenario enabled)"
            )
        else:
            st.caption(
                f"Calculated for {fmt_depth(_bm_depth, depth_unit)} (deepest enabled scenario) — safe at worst case"
            )
        bm_end = round(
            from_display_depth(
                st.number_input(
                    f"Target END ({depth_unit_label(depth_unit)})",
                    min_value=int(round(to_display_depth(10, depth_unit))),
                    max_value=int(round(to_display_depth(40, depth_unit))),
                    value=int(round(to_display_depth(30, depth_unit))),
                    step=1,
                    help="Equivalent Narcotic Depth. 30m is a common default. Set lower for a more conservative mix.",
                ),
                depth_unit,
            )
        )
        bm_po2 = st.number_input(
            "Max ppO₂ at depth (bar)",
            min_value=1.0,
            max_value=1.6,
            value=1.4,
            step=0.05,
            format="%.2f",
            help=f"O₂ fraction is set so ppO₂ exactly equals this at {fmt_depth(_bm_depth, depth_unit)} (the contingency depth).",
        )
        _bm = calculate_best_mix(
            _bm_depth, target_end=bm_end, max_po2_bottom=bm_po2, o2_narcotic=o2_narcotic
        )
        st.markdown(
            f"**Tx {_bm['o2']}/{_bm['he']}** &nbsp;·&nbsp; "
            f"ppO₂ {_bm['po2_at_depth']:.2f} bar at {fmt_depth(_bm_depth, depth_unit)} &nbsp;·&nbsp; "
            f"END {fmt_depth(_bm['end'], depth_unit)}"
        )
        if st.button("Apply to back gas ↑", key="apply_best_mix"):
            st.session_state["_bm_apply_o2"] = _bm["o2"]
            st.session_state["_bm_apply_he"] = _bm["he"]
            st.rerun()

    with st.expander("⚙️ Settings", expanded=False):
        depth_unit = st.radio(
            "Units",
            ["metric", "imperial"],
            index=0 if depth_unit != "imperial" else 1,
            horizontal=True,
            format_func=lambda u: "Metric (m)" if u == "metric" else "Imperial (ft)",
            key="units_radio",
        )
        st.caption("Warning thresholds")
        ppo2_bottom = st.number_input(
            "ppO₂ bottom limit (bar)",
            min_value=1.0,
            max_value=1.6,
            value=_qpf("ppo2_bot", 1.4),
            step=0.05,
            format="%.2f",
            help="Back gas ppO₂ above this triggers a warning on the main dive and standard scenarios. Default: 1.4 bar.",
        )
        ppo2_contingency_tol = st.number_input(
            "Contingency ppO₂ tolerance (bar)",
            min_value=0.0,
            max_value=0.3,
            value=_qpf("ppo2_ctol", 0.02),
            step=0.01,
            format="%.2f",
            help=(
                f"Extra headroom added to the bottom limit for contingency scenarios (Deeper / Longer / D&L). "
                "At defaults: contingency limit = "
                f"{_qpf('ppo2_bot', 1.4):.2f} + {_qpf('ppo2_ctol', 0.02):.2f} = "
                f"{_qpf('ppo2_bot', 1.4) + _qpf('ppo2_ctol', 0.02):.2f} bar."
            ),
        )
        density_limit = st.number_input(
            "Gas density limit (g/L)",
            min_value=4.0,
            max_value=10.0,
            value=_qpf("dens_lim", 6.2),
            step=0.1,
            format="%.1f",
            help="Warn if back gas density exceeds this value. 6.2 g/L is a common limit; above this CNS risk increases.",
        )
        cns_warn = st.number_input(
            "CNS warn threshold (%)",
            min_value=50,
            max_value=100,
            value=_qpi("cns_warn", 80),
            step=5,
            help="Warn if CNS oxygen toxicity reaches this percentage in any scenario. Single-dive limit is 80%; NOAA allows 100% for working divers.",
        )
        min_gas_reserve = st.number_input(
            "Minimum gas reserve (bar)",
            min_value=0,
            max_value=50,
            value=_qpi("min_res", 10),
            step=1,
            help=(
                "No cylinder may go below this pressure in any scenario, including the worst-case contingency. "
                "10 bar is a practical floor — it's not usable gas but confirms the cylinder isn't empty. "
                "This is a low pressure, but you are unlikely go anywhere near it if you have the other contingencies in place first."
            ),
        )
        o2_narcotic = st.checkbox(
            "O₂ is narcotic",
            value=o2_narcotic,
            key="o2_narcotic_cb",
            help="If checked, O₂ counts towards narcosis in the END calculation. Default treats O₂ as non-narcotic.",
        )


# Write URL params — only update keys whose values have changed to avoid render-loop race conditions
def _qp_set(updates: dict):
    """Write only changed query params to prevent re-render races on fast typing."""
    changed = {
        k: str(v)
        for k, v in updates.items()
        if str(st.query_params.get(k, "")) != str(v)
    }
    if changed:
        st.query_params.update(changed)


_qp_updates = {
    "o2": o2,
    "he": he,
    "depth": depth,
    "h2_bg": h2,
    "auto_time": int(auto_time),
    "manual_bt": manual_bt_val or 31,
    "bgp": back_gas_pressure,
    "bgv": back_gas_vol,
    "lean_on": int(lean_enabled),
    "rich_on": int(rich_enabled),
    "units": depth_unit,
    "gfl": int(gf_low * 100),
    "gfh": int(gf_high * 100),
    "dr": descent_rate,
    "ar": ascent_rate,
    "ar_s": ascent_rate_shallow,
    "sdrill": int(enable_stop),
    "sd": s_depth if enable_stop else 5,
    "st": s_time if enable_stop else 1,
    "sac_bot": sac_bottom,
    "sac_dec": sac_deco,
    "gs_time": gs_time,
    "gs_desc": gs_desc_time,
    "ppo2_bot": ppo2_bottom,
    "ppo2_ctol": ppo2_contingency_tol,
    "dens_lim": density_limit,
    "cns_warn": cns_warn,
    "min_res": min_gas_reserve,
    "o2_narc": int(o2_narcotic),
    "name": plan_name,
    "date": plan_date.isoformat(),
}
if lean_enabled:
    _qp_updates.update(
        {"lp": deco_50_pressure, "lv": deco_50_vol, "lo2": lean_o2, "lhe": lean_he}
    )
if rich_enabled:
    _qp_updates.update(
        {"rp": deco_o2_pressure, "rv": deco_o2_vol, "ro2": rich_o2, "rhe": rich_he}
    )
_qp_set(_qp_updates)
if _travel_mode:
    _qp_set(
        {
            "tv_o2": travel_o2,
            "tv_he": travel_he,
            "h2_sd": h2_switch,
            "tv_bar": travel_bar,
            "tv_vol": travel_vol,
        }
    )


# ─── Compute ──────────────────────────────────────────────────────────────────
@st.cache_data
def _get_max_time(
    depth,
    back_gas,
    bgp,
    d50p,
    do2p,
    bgv,
    d50v,
    do2v,
    gfl,
    gfh,
    dr,
    ar,
    sb,
    sd,
    lean_gas,
    lean_switch,
    rich_gas,
    rich_switch,
    min_reserve=10,
    descent_stops=None,
    gas_switch_time=None,
    descent_gas_switch_time=None,
    contingency_scenarios=None,
    travel_gas_config=None,
    lean_enabled=True,
    rich_enabled=True,
):
    return find_max_bottom_time(
        depth,
        back_gas,
        back_gas_pressure=bgp,
        deco_50_pressure=d50p,
        deco_o2_pressure=do2p,
        back_gas_vol=bgv,
        deco_50_vol=d50v,
        deco_o2_vol=do2v,
        gf_low=gfl,
        gf_high=gfh,
        descent_rate=dr,
        ascent_rate=ar,
        sac_bottom=sb,
        sac_deco=sd,
        lean_gas=lean_gas,
        lean_switch=lean_switch,
        lean_enabled=lean_enabled,
        rich_gas=rich_gas,
        rich_switch=rich_switch,
        rich_enabled=rich_enabled,
        min_reserve=min_reserve,
        descent_stops=descent_stops,
        gas_switch_time=gas_switch_time,
        descent_gas_switch_time=descent_gas_switch_time,
        contingency_scenarios=[dict(s) for s in contingency_scenarios]
        if contingency_scenarios
        else None,
        travel_gas_config=travel_gas_config,
    )


@st.cache_data
def _compute_scenarios(
    back_gas,
    depth,
    T,
    bgp,
    d50p,
    do2p,
    bgv,
    d50v,
    do2v,
    gfl,
    gfh,
    dr,
    ar,
    sb,
    sd,
    dst,
    lean_gas,
    lean_switch,
    rich_gas,
    rich_switch,
    travel_gas_config=None,
    gas_switch_time=1.0,
    descent_gas_switch_time=0,
    scenario_rows=None,
    lean_enabled=True,
    rich_enabled=True,
):
    """Run all enabled scenarios. scenario_rows is a tuple-of-dicts (hashable) from the editor."""
    D = depth
    descent_stops = list(dst) if dst else None
    ar_val = (
        list(ar) if isinstance(ar, tuple) and ar and isinstance(ar[0], tuple) else ar
    )

    if scenario_rows:
        rows = [dict(r) for r in scenario_rows]  # each r is a tuple of (k,v) pairs
    else:
        rows = _default_scenario_rows(
            lean_gas[0], rich_gas[0], lean_enabled, rich_enabled
        )
    rows = [
        r for r in rows if r.get("enabled") is not False
    ]  # None/null defaults to enabled

    results = []
    scenario_defs = []  # kept for backward compat with auto-timer logic
    for row in rows:
        kw = _row_to_call_kwargs(row, D, T, gfl, gfh, ar_val, sb, sd)
        tag = row["name"]
        d, bt, lost = kw["depth"], kw["bottom_time"], kw["deco_gases_lost"]
        # Use per-row ascent rate (already resolved to numeric/list by _row_to_call_kwargs)
        row_ar = kw["ascent_rate"]

        try:
            r = run_scenario(
                tag,
                d,
                bt,
                deco_gases_lost=lost,
                back_gas=back_gas,
                back_gas_pressure=bgp,
                deco_50_pressure=d50p,
                deco_o2_pressure=do2p,
                back_gas_vol=bgv,
                deco_50_vol=d50v,
                deco_o2_vol=do2v,
                gf_low=kw["gf_low"],
                gf_high=kw["gf_high"],
                descent_rate=dr,
                ascent_rate=row_ar,
                sac_bottom=kw["sac_bottom"],
                sac_deco=kw["sac_deco"],
                lean_gas=lean_gas,
                lean_switch=lean_switch,
                lean_enabled=lean_enabled,
                rich_gas=rich_gas,
                rich_switch=rich_switch,
                rich_enabled=rich_enabled,
                descent_stops=descent_stops,
                travel_gas_config=travel_gas_config,
                gas_switch_time=gas_switch_time,
                descent_gas_switch_time=descent_gas_switch_time,
            )
            r["infeasible"] = False
            r["infeasible_reason"] = ""
        except Exception as exc:
            # Build a stub result so the table column still exists
            r = {
                "name": tag,
                "depth": d,
                "bottom_time": bt,
                "total_time": 0,
                "total_deco": 0,
                "deco_stops": [],
                "times": [],
                "depths": [],
                "deco_gases_lost": lost,
                "stop_runtimes": {},
                "otu": 0,
                "cns": 0,
                "gas_used": {},
                "back_remaining_bar": 0,
                "lean_remaining_bar": 0 if lean_enabled else None,
                "rich_remaining_bar": 0 if rich_enabled else None,
                "travel_remaining_bar": None,
                "lean_gas": lean_gas if lean_enabled else None,
                "rich_gas": rich_gas if rich_enabled else None,
                "lean_switch": lean_switch if lean_enabled else None,
                "rich_switch": rich_switch if rich_enabled else None,
                "min_gas": {
                    "bar_at_turn": 0,
                    "turn_pressure_bar": 0,
                    "can_start_before_140": False,
                    "has_enough_gas": False,
                    "min_gas_litres": 0,
                    "bar_used_bottom": 0,
                },
                "max_gas_density": 0,
                "icd_warnings": [],
                "ceiling_profile": [],
                "gas_pressure_profile": {},
                "infeasible": True,
                "infeasible_reason": str(exc),
            }
        r["leave_time"] = bt
        r["tag"] = tag
        results.append(r)
        scenario_defs.append((d, bt, lost, tag))

    return results, scenario_defs


# ─── Scenario editor state ───────────────────────────────────────────────────
_scen_b64 = _qp.get("scenarios", "")
if "scenarios_df" not in st.session_state:
    if _scen_b64:
        st.session_state["scenarios_df"] = _b64_to_scenarios_df(
            _scen_b64, lean_o2, rich_o2, lean_enabled, rich_enabled
        )
    else:
        st.session_state["scenarios_df"] = pd.DataFrame(
            _default_scenario_rows(lean_o2, rich_o2, lean_enabled, rich_enabled)
        )

# Convert profile to tuple for cache hashing
_ar_cache = (
    tuple(ascent_rate_profile)
    if isinstance(ascent_rate_profile, list)
    else ascent_rate_profile
)


# Convert scenarios df to a hashable tuple-of-frozensets for cache key.
# Sticker-only columns (print/short) are left out so toggling them doesn't
# re-run every scenario.
def _df_to_scenario_rows_tuple(df) -> tuple:
    return tuple(
        tuple(sorted((k, v) for k, v in row.items() if k not in _STICKER_COLS))
        for row in df.to_dict(orient="records")
    )


def _is_true(v, default=True):
    """Checkbox cell → bool; blank/NaN (e.g. a freshly added editor row) → default."""
    if v is None or (isinstance(v, float) and v != v):
        return default
    return bool(v)


_scenario_rows_cache = _df_to_scenario_rows_tuple(st.session_state["scenarios_df"])

# Sticker settings for each *enabled* row, in the same order _compute_scenarios
# returns its results.
_sticker_meta = []
for _row in st.session_state["scenarios_df"].to_dict(orient="records"):
    if _row.get("enabled") is False:
        continue
    _short = _row.get("short")
    if _short is None or (isinstance(_short, float) and _short != _short) or not str(_short).strip():
        _short = _default_short(_row.get("name", ""))
    _sticker_meta.append({"print": _is_true(_row.get("print")), "short": str(_short).strip()})

with st.spinner("Computing…"):
    _tv_config = (
        (travel_o2, travel_he, travel_bar, travel_vol, h2_switch)
        if _travel_mode
        else None
    )
    if auto_time:
        _scen_rows_list = (
            [dict(r) for r in _scenario_rows_cache] if _scenario_rows_cache else []
        )
        _contingency_specs = (
            tuple(
                tuple(sorted(s.items()))
                for s in _build_contingency_specs(
                    _scen_rows_list,
                    depth,
                    gf_low,
                    gf_high,
                    _ar_cache,
                    sac_bottom,
                    sac_deco,
                )
            )
            if _scen_rows_list
            else None
        )
        T = _get_max_time(
            depth,
            back_gas,
            back_gas_pressure,
            deco_50_pressure,
            deco_o2_pressure,
            back_gas_vol,
            deco_50_vol,
            deco_o2_vol,
            gf_low,
            gf_high,
            descent_rate,
            _ar_cache,
            sac_bottom,
            sac_deco,
            (lean_o2, lean_he),
            lean_switch,
            (rich_o2, rich_he),
            rich_switch,
            min_gas_reserve,
            descent_stops=descent_stops_tuple,
            gas_switch_time=gs_time,
            descent_gas_switch_time=gs_desc_time,
            contingency_scenarios=_contingency_specs,
            travel_gas_config=_tv_config,
            lean_enabled=lean_enabled,
            rich_enabled=rich_enabled,
        )
    else:
        T = manual_bt_val
    results, scenario_defs = _compute_scenarios(
        back_gas,
        depth,
        T,
        back_gas_pressure,
        deco_50_pressure,
        deco_o2_pressure,
        back_gas_vol,
        deco_50_vol,
        deco_o2_vol,
        gf_low,
        gf_high,
        descent_rate,
        _ar_cache,
        sac_bottom,
        sac_deco,
        descent_stops_tuple,
        (lean_o2, lean_he),
        lean_switch,
        (rich_o2, rich_he),
        rich_switch,
        travel_gas_config=_tv_config,
        gas_switch_time=gs_time,
        descent_gas_switch_time=gs_desc_time,
        scenario_rows=_scenario_rows_cache,
        lean_enabled=lean_enabled,
        rich_enabled=rich_enabled,
    )

if _h2_mode:
    st.warning(
        "🧪 **EXPERIMENTAL**: H2 (hydrogen) diving calculations use unvalidated coefficients "
        "derived from diffusion-theory scaling of He half-times. "
        "These results must **NOT** be used for actual dive planning.",
    )

# ─── Header ───────────────────────────────────────────────────────────────────
if _h2_mode and h2 > 0:
    _gas_str = f"Hydreliox {o2}/{he}/{h2}"
elif he > 0:
    _gas_str = f"Tx {o2}/{he}"
elif o2 == 21:
    _gas_str = "Air"
else:
    _gas_str = f"EAN{o2}"
st.title(
    f"🤿 {fmt_depth(depth, depth_unit)} | {_gas_str} | GF {int(gf_low * 100)}/{int(gf_high * 100)}"
)
st.caption(
    f"Max bottom time: **{fmt_time(T)}** | Descent: {descent_rate} m/min | "
    f"Ascent: {ascent_rate} m/min to 6m, {ascent_rate_shallow:.1f} m/min to surface | SAC: {sac_bottom}/{sac_deco} L/min"
    if ascent_rate_shallow != ascent_rate
    else f"Max bottom time: **{fmt_time(T)}** | Descent: {descent_rate} m/min | "
    f"Ascent: {ascent_rate} m/min | SAC: {sac_bottom}/{sac_deco} L/min"
)


# ─── Safety warnings + column header emojis ──────────────────────────────────
_CNS_WARN = float(cns_warn)
_DENSITY_WARN = float(density_limit)


# ppO2 limit: any scenario deeper than the planned depth gets the contingency tolerance
def _ppo2_limit_for(scenario_depth: int) -> float:
    if scenario_depth > depth:
        return float(ppo2_bottom) + float(ppo2_contingency_tol)
    return float(ppo2_bottom)


# Per-result warning strings (for expander) and emoji sets (for column headers)
_col_warnings: list[list[str]] = [[] for _ in results]
_icd_warnings_seen: set[str] = set()  # deduplicate ICD warnings across scenarios
for i, r in enumerate(results):
    tag = r["tag"].replace("\n", " ")
    if r["cns"] >= _CNS_WARN:
        _col_warnings[i].append(
            f"⚠️ **{tag}**: CNS {r['cns']:.0f}% (limit {int(_CNS_WARN)}%)"
        )
    if r["max_gas_density"] >= _DENSITY_WARN:
        _col_warnings[i].append(
            f"⚠️ **{tag}**: gas density {r['max_gas_density']:.2f} g/L"
        )
    # Back gas ppO2 at depth
    abs_p = SURFACE_PRESSURE + r["depth"] / 10.0
    ppo2 = (back_gas[0] / 100.0) * abs_p
    _limit = _ppo2_limit_for(r["depth"])
    if ppo2 > _limit:
        _col_warnings[i].append(
            f"⚠️ **{tag}**: back gas ppO₂ {ppo2:.2f} bar at {fmt_depth(r['depth'], depth_unit)} "
            f"(limit {_limit:.2f} bar)"
        )
    for w in r.get("icd_warnings", []):
        _icd_warnings_seen.add(w)

# Constraining scenario: all enabled (non-infeasible) results
_constraint_scenarios_idx = [
    i for i, r in enumerate(results) if not r.get("infeasible", False)
]


def _gas_margin(r):
    lost = r.get("deco_gases_lost", False)
    margins = [r["back_remaining_bar"]]
    if (
        r["lean_remaining_bar"] is not None
        and lost not in (True, "lean")
        and not isinstance(lost, list)
    ):
        margins.append(r["lean_remaining_bar"])
    if (
        r["rich_remaining_bar"] is not None
        and lost not in (True, "rich")
        and not isinstance(lost, list)
    ):
        margins.append(r["rich_remaining_bar"])
    return min(margins)


_constraint_idx = (
    min(_constraint_scenarios_idx, key=lambda i: _gas_margin(results[i]))
    if _constraint_scenarios_idx
    else -1
)

all_warnings = [w for ws in _col_warnings for w in ws]
if _icd_warnings_seen:
    with st.expander(
        f"🫧 {len(_icd_warnings_seen)} isobaric counterdiffusion warning(s)",
        expanded=True,
    ):
        st.markdown(
            "**ICD risk** occurs when switching to a gas with more N₂ while fast inert gases "
            "(He, H₂) are still in your tissues. This can cause bubble formation even without "
            "any pressure change. Consider a slower ascent rate, longer stops at the switch depth, "
            "or an intermediate gas to reduce the N₂ step change."
        )
        for w in sorted(_icd_warnings_seen):
            st.markdown(f"- {w}")
if all_warnings:
    with st.expander(f"⚠️ {len(all_warnings)} warning(s)", expanded=True):
        # Short one-liners lay out in columns to use the width; anything longer
        # falls back to one per line so it doesn't get cramped/wrapped.
        _n_cols = min(3, len(all_warnings)) if max(len(w) for w in all_warnings) <= 70 else 1
        if _n_cols > 1:
            _warn_cols = st.columns(_n_cols)
            for idx, w in enumerate(all_warnings):
                _warn_cols[idx % _n_cols].markdown(w)
        else:
            for w in all_warnings:
                st.markdown(w)

# Build column labels with warning emoji and constraining scenario marker
col_labels = []
for i, r in enumerate(results):
    if r.get("infeasible"):
        prefix = "🚫 "
    elif i == _constraint_idx:
        prefix = "🖐️ "
    elif _col_warnings[i]:
        prefix = "⚠️ "
    else:
        prefix = ""
    col_labels.append(
        f"{prefix}{fmt_time(r['leave_time'])}\n{fmt_depth(r['depth'], depth_unit)}\n{r['tag']}"
    )

# ─── Scenario editor ──────────────────────────────────────────────────────────
st.subheader("Planning Table")
with st.expander("✏️ Customise scenarios", expanded=False):
    st.caption(
        "depth/time: `+3` = D+3 or T+3 (relative), `45` = absolute. "
        "lost: blank, `lean`, `rich`, `lean,rich`. "
        "ascent_rate: blank = normal, `fast` = emergency, or a number (m/min). "
        "gf_low/gf_high: blank = use sidebar GF. sac_override: blank = use sidebar SAC."
    )
    _edited_df = st.data_editor(
        st.session_state["scenarios_df"],
        num_rows="dynamic",
        width="stretch",
        column_config={
            "enabled": st.column_config.CheckboxColumn("✓", width="small"),
            "print": st.column_config.CheckboxColumn(
                "🖨️", width="small", help="Include this scenario on the printed sticker"
            ),
            "name": st.column_config.TextColumn("Name", width="medium"),
            "short": st.column_config.TextColumn(
                "Short",
                width="small",
                help="Sticker column heading — keep it to ≈5 characters. Emoji are fine.",
            ),
            "depth": st.column_config.TextColumn(
                "Depth", width="small", help="+3 = D+3m, 45 = absolute 45m, blank = D"
            ),
            "time": st.column_config.TextColumn(
                "Time",
                width="small",
                help="+3 = T+3min, 10 = absolute 10min, blank = T",
            ),
            "lost": st.column_config.TextColumn(
                "Lost gas", width="small", help="blank, lean, rich, or lean,rich"
            ),
            "gf_low": st.column_config.TextColumn(
                "GF low", width="small", help="1–100, blank = sidebar value"
            ),
            "gf_high": st.column_config.TextColumn(
                "GF high", width="small", help="1–100, blank = sidebar value"
            ),
            "ascent_rate": st.column_config.TextColumn(
                "Ascent rate",
                width="small",
                help="blank = normal, fast = emergency, or m/min number",
            ),
            "sac_override": st.column_config.TextColumn(
                "SAC", width="small", help="L/min override, blank = sidebar SAC"
            ),
        },
        hide_index=True,
        key="scenario_editor",
    )
    _c1, _c2, _c3 = st.columns([1, 1, 4])
    if _c1.button("Apply", type="primary"):
        st.session_state["scenarios_df"] = _edited_df
        _qp_set({"scenarios": _scenarios_to_b64(_edited_df)})
        st.rerun()
    if _c2.button("Reset to defaults"):
        st.session_state["scenarios_df"] = pd.DataFrame(
            _default_scenario_rows(lean_o2, rich_o2, lean_enabled, rich_enabled)
        )
        _qp_set({"scenarios": ""})
        st.rerun()
    # Show infeasible reasons if any
    _infeasible_results = [r for r in results if r.get("infeasible")]
    if _infeasible_results:
        st.error("**🚫 Infeasible scenarios** — these could not be computed:")
        for r in _infeasible_results:
            st.markdown(f"- **{r['tag']}**: {r['infeasible_reason']}")


# Determine all deco stop depths across all scenarios
all_stop_depths = sorted({d for r in results for d, t in r["deco_stops"]}, reverse=True)

# Determine depth rows
depth_set = sorted({r["depth"] for r in results}, reverse=True)

# Map display label -> metric depth, for rows that are stop-depth rows (used by
# _color_cells below instead of parsing the depth back out of the label text,
# which would break once labels can read e.g. "69ft").
stop_depth_labels_metric = {fmt_depth(sd, depth_unit): sd for sd in all_stop_depths}
surface_label = fmt_depth(0, depth_unit)

table_rows = {}

# Depth rows (leave time)
for dd in depth_set:
    row = []
    for r in results:
        row.append(str(r["bottom_time"]) if r["depth"] == dd else "")
    table_rows[fmt_depth(dd, depth_unit)] = row

# Deco stop rows — clean labels without * or - prefix
for sd in all_stop_depths:
    label = fmt_depth(sd, depth_unit)
    row = []
    for r in results:
        st_val = next((t for dp, t in r["deco_stops"] if dp == sd), None)
        if st_val is None:
            row.append("")
        else:
            rt = r["stop_runtimes"].get(sd)
            row.append(
                f"{rt:.0f} ({st_val:.0f})" if rt is not None else f"({st_val:.0f})"
            )
    table_rows[label] = row

# Total time row
table_rows[surface_label] = [f"{r['total_time']:.0f}" for r in results]
table_rows[" "] = [""] * len(results)
table_rows["Total deco"] = [f"{r['total_deco']:.0f}" for r in results]
table_rows["Runtime"] = [f"{r['total_time']:.0f}" for r in results]
table_rows["Turn pressure"] = [f"{r['min_gas']['bar_at_turn']:.0f}" for r in results]
table_rows["  "] = [""] * len(results)
table_rows["OTU"] = [f"{r['otu']:.0f}" for r in results]
table_rows["CNS %"] = [f"{r['cns']:.0f}%" for r in results]
table_rows["END"] = [
    # O2 narcotic: (depth+10)*(1-fHe-fH2)-10
    # O2 non-narcotic (default): (depth+10)*(fN2/0.79)-10
    # H2 is excluded from the narcotic fraction in both models, same as He.
    fmt_depth(
        (r["depth"] + 10)
        * (
            1 - (back_gas[1] + back_gas[2]) / 100
            if o2_narcotic
            else (1 - back_gas[0] / 100 - back_gas[1] / 100 - back_gas[2] / 100) / 0.79
        )
        - 10,
        depth_unit,
    )
    for r in results
]
table_rows["PO2"] = [
    f"{(SURFACE_PRESSURE + r['depth'] / 10) * (back_gas[0] / 100):.2f}" for r in results
]
table_rows["Gas density"] = [
    f"{_gas_density_gl(back_gas[0], back_gas[1], r['depth'], h2_pct=h2):.2f} g/L"
    for r in results
]
table_rows["Gas Left (Used/Remaining)"] = [""] * len(results)
_back_label = (
    f"Back gas ({back_gas[0]}/{back_gas[1]})"
    if not (_h2_mode and h2 > 0)
    else f"H2 gas ({back_gas[0]}/{back_gas[1]}/{h2})"
)
table_rows[_back_label] = [
    f"{back_gas_pressure - r['back_remaining_bar']:.0f}/{r['back_remaining_bar']:.0f} bar"
    for r in results
]
if lean_enabled:
    table_rows[f"Lean ({lean_o2}/{lean_he})"] = [
        "--"
        if r["deco_gases_lost"] in (True, "lean")
        else f"{deco_50_pressure - r['lean_remaining_bar']:.0f}/{r['lean_remaining_bar']:.0f} bar"
        for r in results
    ]
if rich_enabled:
    table_rows[f"Rich ({rich_o2}/{rich_he})"] = [
        "--"
        if r["deco_gases_lost"] in (True, "rich")
        else f"{deco_o2_pressure - r['rich_remaining_bar']:.0f}/{r['rich_remaining_bar']:.0f} bar"
        for r in results
    ]
if _travel_mode:
    table_rows[f"Travel ({travel_o2}/{travel_he})"] = [
        f"{travel_bar - r['travel_remaining_bar']:.0f}/{r['travel_remaining_bar']:.0f} bar"
        if r.get("travel_remaining_bar") is not None
        else "--"
        for r in results
    ]
    _enabled_switches = ([lean_switch] if lean_enabled else []) + (
        [rich_switch] if rich_enabled else []
    )
    _final_ascent_switch = min(_enabled_switches) if _enabled_switches else 0
    _tg = calc_travel_gas_min(
        sac_bottom=sac_bottom,
        h2_switch_depth=h2_switch,
        final_gas_switch_depth=_final_ascent_switch,
        descent_rate=descent_rate,
        ascent_rate=float(ascent_rate),
        travel_vol=travel_vol,
        travel_bar=travel_bar,
    )
    table_rows["Travel min req."] = [f"{_tg['min_required_bar']:.0f} bar req."] * len(
        results
    )

df = pd.DataFrame(table_rows, index=col_labels).T
df = df.reset_index()
df = df.rename(columns={"index": ""})

col_to_lost = {label: r["deco_gases_lost"] for r, label in zip(results, col_labels)}

# Zone boundaries (shallowest first) from whichever deco gases are actually enabled.
_deco_zones = []
if rich_enabled:
    _deco_zones.append((rich_switch, "rich"))
if lean_enabled:
    _deco_zones.append((lean_switch, "lean"))
_deco_zones.sort()


def _zone_color(role, available):
    if role == "rich":
        return (
            "background-color: rgba(0,180,0,0.18)"
            if available
            else "background-color: rgba(200,200,0,0.18)"
        )
    return "background-color: rgba(200,200,0,0.18)" if available else ""


def _color_cells(data):
    styles = pd.DataFrame("", index=data.index, columns=data.columns)
    for i in range(len(data)):
        row_label = data.iloc[i, 0]
        # Surface/total-time row gets richest available gas color
        is_surface = row_label == surface_label
        if not is_surface and row_label not in stop_depth_labels_metric:
            continue
        row_depth = 0 if is_surface else stop_depth_labels_metric[row_label]
        zone_role = next((role for sd, role in _deco_zones if row_depth <= sd), None)
        if zone_role is None:
            continue
        for j, col_name in enumerate(data.columns):
            if j == 0:
                continue
            available = zone_role not in lost_set(col_to_lost.get(col_name, False))
            color = _zone_color(zone_role, available)
            if color:
                styles.iloc[i, j] = color
    return styles


styled_df = df.style.apply(_color_cells, axis=None)
_col_config = {"": st.column_config.TextColumn(width="medium")}
for i, lbl in enumerate(col_labels):
    help_parts = []
    if i == _constraint_idx:
        help_parts.append("🖐️ Constraining scenario — tightest gas margin")
    for w in _col_warnings[i]:
        # strip markdown bold for tooltip
        help_parts.append(w.replace("**", ""))
    _col_config[lbl] = st.column_config.TextColumn(
        width="small",
        help="\n\n".join(help_parts) if help_parts else None,
    )
st.dataframe(
    styled_df,
    column_config=_col_config,
    hide_index=True,
    width="stretch",
)

# ─── Scenario selector ────────────────────────────────────────────────────────
_feasible_results = [r for r in results if not r.get("infeasible")]
tags = [r["tag"] for r in _feasible_results]
selected_tag = st.radio(
    "Scenario (controls ceiling band + gas chart):",
    tags,
    horizontal=True,
    index=0,
)
sel = next(r for r in _feasible_results if r["tag"] == selected_tag)

# ─── Charts ───────────────────────────────────────────────────────────────────
st.subheader("Dive Profiles")

COLORS = [
    "#4c9be8",  # Main - blue
    "#56b84b",  # Longer - green
    "#f0922b",  # Deeper - orange
    "#ae79d4",  # D & L - purple
    "#e377c2",  # no 50% - pink
    "#d62728",  # no O2 - red
    "#f7b6d2",  # no 50% (D) - light pink
    "#ff9896",  # no O2 (D) - light red
    "#8c8c8c",  # Bounce - grey
    "#ff4444",  # Emergency - bright red
]


def _hex_to_rgba(hex_color: str, alpha: float = 0.15) -> str:
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return f"rgba({r}, {g}, {b}, {alpha})"


fig = make_subplots(
    rows=2,
    cols=1,
    shared_xaxes=True,
    subplot_titles=("Depth Profile", "Gas Pressure"),
    vertical_spacing=0.08,
    row_heights=[0.6, 0.4],
)

# ── Depth profile traces ──────────────────────────────────────────────────────
for i, r in enumerate(results):
    if r.get("infeasible"):
        continue
    is_sel = r["tag"] == selected_tag
    color = COLORS[i % len(COLORS)]
    fig.add_trace(
        go.Scatter(
            x=r["times"],
            y=[to_display_depth(d, depth_unit) for d in r["depths"]],
            mode="lines",
            name=r["tag"],
            line=dict(color=color, width=3 if is_sel else 1.5),
            opacity=1.0 if is_sel else 0.4,
            legendgroup=r["tag"],
            legendgrouptitle_text=None,
            showlegend=True,
            hovertemplate=(
                f"<b>{r['tag']}</b><br>"
                "T+%{x:.0f} min<br>"
                f"Depth: %{{y:.0f}}{depth_unit_label(depth_unit)}<extra></extra>"
            ),
        ),
        row=1,
        col=1,
    )

# ── Ceiling band for selected scenario ───────────────────────────────────────
cp = sel.get("ceiling_profile", [])
if cp:
    cp_deco = [(t, d, c) for t, d, c in cp if c > 0.5]
    if cp_deco:
        t_vals = [t for t, d, c in cp_deco]
        d_vals = [to_display_depth(d, depth_unit) for t, d, c in cp_deco]
        c_vals = [to_display_depth(c, depth_unit) for t, d, c in cp_deco]
        sel_color = COLORS[tags.index(selected_tag) % len(COLORS)]

        fig.add_trace(
            go.Scatter(
                x=t_vals,
                y=c_vals,
                mode="lines",
                name=f"Ceiling ({selected_tag})",
                line=dict(color=sel_color, width=1.5, dash="dash"),
                legendgroup=selected_tag,
                showlegend=True,
                hovertemplate=f"Ceiling: %{{y:.0f}}{depth_unit_label(depth_unit)} @ T+%{{x:.0f}}min<extra></extra>",
            ),
            row=1,
            col=1,
        )

        fig.add_trace(
            go.Scatter(
                x=t_vals + t_vals[::-1],
                y=c_vals + d_vals[::-1],
                fill="toself",
                fillcolor=_hex_to_rgba(sel_color, 0.15),
                line=dict(color="rgba(0,0,0,0)"),
                showlegend=False,
                hoverinfo="skip",
                name="_ceiling_fill",
            ),
            row=1,
            col=1,
        )

# ── Gas switch depth markers ──────────────────────────────────────────────────
if lean_enabled:
    fig.add_hline(
        y=to_display_depth(lean_switch, depth_unit),
        line=dict(color="#56b84b", width=1, dash="dot"),
        annotation_text=f"Lean {lean_o2}/{lean_he} @ {fmt_depth(lean_switch, depth_unit)}",
        annotation_position="top right",
        row=1,
        col=1,
    )
if _travel_mode:
    fig.add_hline(
        y=to_display_depth(h2_switch, depth_unit),
        line=dict(color="#ff8c00", width=1, dash="dot"),
        annotation_text=f"Travel → back gas @ {fmt_depth(h2_switch, depth_unit)}",
        annotation_position="top right",
        row=1,
        col=1,
    )
# Rich switch line — if at 6m and segmented ascent rate, include rate change label
_rich_at_6 = rich_enabled and rich_switch == 6
if rich_enabled:
    _rich_label = f"Rich {rich_o2}/{rich_he} @ {fmt_depth(rich_switch, depth_unit)}"
    if ascent_rate_shallow != ascent_rate and _rich_at_6:
        _rich_label += f"  |  ↑{ascent_rate_shallow:.1f} m/min  ↓{ascent_rate} m/min"
    fig.add_hline(
        y=to_display_depth(rich_switch, depth_unit),
        line=dict(color="#17becf", width=1, dash="dot"),
        annotation_text=_rich_label,
        annotation_position="top right",
        row=1,
        col=1,
    )
# If segmented ascent and no rich-gas switch line was drawn at 6m, add a separate rate-change line
if ascent_rate_shallow != ascent_rate and not _rich_at_6:
    fig.add_hline(
        y=to_display_depth(6, depth_unit),
        line=dict(color="#888888", width=1, dash="dot"),
        annotation_text=f"↑{ascent_rate_shallow:.1f} m/min  |  {ascent_rate} m/min↓",
        annotation_position="top right",
        row=1,
        col=1,
    )

# ── Gas pressure traces ───────────────────────────────────────────────────────
GAS_COLORS = {
    "back": "#4c9be8",
    "lean": "#56b84b",
    "rich": "#17becf",
    "travel": "#ff8c00",
}
GAS_LABELS = {
    "back": "Back gas",
    "lean": f"Lean ({lean_o2}/{lean_he})",
    "rich": f"Rich ({rich_o2}/{rich_he})",
    "travel": f"Travel ({travel_o2}/{travel_he})",
}

gpp = sel.get("gas_pressure_profile", {})
for gas_key, color in GAS_COLORS.items():
    if gas_key not in gpp:
        continue
    pts = gpp[gas_key]
    fig.add_trace(
        go.Scatter(
            x=[t for t, p in pts],
            y=[p for t, p in pts],
            mode="lines",
            name=GAS_LABELS[gas_key],
            line=dict(color=color, width=2),
            legendgroup=f"gas_{gas_key}",
            showlegend=True,
            hovertemplate=f"<b>{GAS_LABELS[gas_key]}</b>: %{{y:.0f}} bar @ T+%{{x:.0f}}min<extra></extra>",
        ),
        row=2,
        col=1,
    )

# Turn pressure reference line
turn_p = sel["min_gas"]["bar_at_turn"]
fig.add_hline(
    y=turn_p,
    line=dict(color="#d62728", width=1, dash="dash"),
    annotation_text=f"Turn: {turn_p:.0f} bar",
    annotation_position="top right",
    row=2,
    col=1,
)

# Rule of thirds — 1/3 of fill pressure is the turn-around point
thirds_p = back_gas_pressure / 3.0
fig.add_hline(
    y=thirds_p,
    line=dict(color="#f0922b", width=1, dash="dot"),
    annotation_text=f"⅓: {thirds_p:.0f} bar",
    annotation_position="bottom right",
    row=2,
    col=1,
)

# ── Layout ────────────────────────────────────────────────────────────────────
fig.update_layout(
    height=680,
    template="plotly_dark",
    margin=dict(l=60, r=80, t=60, b=40),
    legend=dict(
        orientation="h",
        yanchor="bottom",
        y=1.02,
        xanchor="right",
        x=1,
    ),
    hovermode="x",
)
fig.update_yaxes(
    autorange="reversed",
    title_text=f"Depth ({depth_unit_label(depth_unit)})",
    row=1,
    col=1,
)
fig.update_yaxes(title_text="Pressure (bar)", rangemode="tozero", row=2, col=1)
fig.update_xaxes(title_text="Time (min)", row=2, col=1)

st.plotly_chart(fig, width="stretch")


# ─── Printable sticker ────────────────────────────────────────────────────────
with st.expander("🏷️ Sticker (80×50 mm thermal label)", expanded=True):
    _printed = [
        dict(r, short=m["short"])
        for r, m in zip(results, _sticker_meta)
        if m["print"] and not r.get("infeasible")
    ]
    if not _printed:
        st.info("No scenarios ticked for printing — tick 🖨️ in ✏️ Customise scenarios.")
    else:

        def _gas_label(o2_pct, he_pct, h2_pct=0):
            if h2_pct:
                return f"{o2_pct}/{he_pct}/{h2_pct}"
            if he_pct:
                return f"{o2_pct}/{he_pct}"
            if o2_pct == 100:
                return "O2"
            return "Air" if o2_pct == 21 else f"{o2_pct}%"

        _turn_src = next((r for r in results if not r.get("infeasible")), None)
        _title = []
        if plan_name.strip():
            _title.append(TitleItem(plan_name.strip(), bold=True))
        _title.append(TitleItem(plan_date.strftime("%d/%m/%y")))
        _title.append(TitleItem(f"GF {int(gf_low * 100)}/{int(gf_high * 100)}"))
        _title.append(TitleItem(_gas_label(back_gas[0], back_gas[1], back_gas[2])))
        if lean_enabled:
            _title.append(TitleItem(_gas_label(lean_o2, lean_he), LEAN))
        if rich_enabled:
            _title.append(TitleItem(_gas_label(rich_o2, rich_he), RICH))
        if _turn_src is not None:
            _title.append(TitleItem(f"TP {_turn_src['min_gas']['bar_at_turn']:.0f}"))

        _headers, _grid = build_grid(
            _printed,
            # Metric keeps the "m" like a hand-made slate; feet drop the unit.
            lambda m: fmt_depth(m, depth_unit).removesuffix("ft"),
            lean_switch if lean_enabled else None,
            rich_switch if rich_enabled else None,
        )
        _img, _info = render_sticker(_title, _headers, _grid)
        for _w in _info["warnings"]:
            st.warning(_w)
        st.image(png_bytes(_img), width=STICKER_W)
        _slug = "".join(c if c.isalnum() else "-" for c in plan_name.strip()).strip("-")
        st.download_button(
            "⬇️ Download sticker PNG",
            data=png_bytes(_img),
            file_name=f"{_slug or 'dive-plan'}_{plan_date.isoformat()}.png",
            mime="image/png",
        )
        st.caption(
            f"{STICKER_W}×{STICKER_H} px at {STICKER_DPI} dpi, font {_info['font_size']} px. "
            "Lean gas is **bold + underlined**, rich gas is white on black."
        )

# ─── Cylinder stickers ────────────────────────────────────────────────────────
with st.expander("🏷️ Cylinder stickers (80×50 mm thermal labels)", expanded=True):
    diver_name = st.text_input(
        "Diver name", value=_qp.get("diver", ""), max_chars=30,
        help="Printed small on each cylinder sticker with the dive date. "
        "For a team, put the team name here.",
    )
    sticker_negative = st.checkbox(
        "Black background", value=_qpb("neg", False),
        help="Print white text on black. Easier to spot on some cylinders, "
        "but uses more of the thermal label.",
    )
    _qp_set({"diver": diver_name, "neg": int(sticker_negative)})
    _date_str = plan_date.strftime("%d/%m/%y")
    _file_base = "".join(c if c.isalnum() else "-" for c in diver_name.strip()).strip("-")
    _file_base = f"{_file_base or 'cylinder'}_{plan_date.isoformat()}"

    def _sticker_buttons(images, stem):
        cols = st.columns(len(images))
        for i, (col, img) in enumerate(zip(cols, images), start=1):
            data = png_bytes(img)
            col.image(data, width="stretch")
            suffix = f"_{i}" if len(images) > 1 else ""
            col.download_button(
                f"⬇️ {i}/{len(images)}" if len(images) > 1 else "⬇️ Download",
                data=data,
                file_name=f"{_file_base}_{stem}{suffix}.png",
                mime="image/png",
                key=f"dl_{stem}{suffix}",
            )

    def _stem(o2_, he_, h2_=0):
        parts = (o2_, he_, h2_)[: 3 if h2_ else 2 if he_ else 1]
        return "-".join(str(v) for v in parts)

    _single = []  # (heading, image, stem)
    if back_gas[0] > 0:
        _single.append((
            "Back gas",
            render_back_gas_sticker(
                back_gas[0], back_gas[1], back_gas[2],
                calc_switch_depth(back_gas[0] / 100.0, float(ppo2_bottom)), float(ppo2_bottom),
                diver_name, _date_str, negative=sticker_negative,
            ),
            f"back_{_stem(*back_gas)}",
        ))
    if _travel_mode:
        _single.append((
            "Travel gas",
            render_back_gas_sticker(
                travel_o2, travel_he, 0,
                calc_switch_depth(travel_o2 / 100.0, float(ppo2_bottom)), float(ppo2_bottom),
                diver_name, _date_str, negative=sticker_negative,
            ),
            f"travel_{_stem(travel_o2, travel_he)}",
        ))
    _single_cols = st.columns(3)
    for _col, (_heading, _img, _st) in zip(_single_cols, _single):
        with _col:
            st.markdown(f"**{_heading}**")
            _sticker_buttons([_img], _st)

    _deco_gases = [
        (_label, _go2, _ghe, _sw)
        for _label, _go2, _ghe, _sw, _on in (
            ("Lean gas", lean_o2, lean_he, lean_switch, lean_enabled),
            ("Rich gas", rich_o2, rich_he, rich_switch, rich_enabled),
        )
        if _on
    ]
    for _label, _go2, _ghe, _sw in _deco_gases:
        st.markdown(f"**{_label}** — stick side by side on the cylinder")
        _sticker_buttons(
            render_deco_gas_stickers(_go2, _ghe, _sw, 1.6, diver_name, _date_str,
                                     negative=sticker_negative),
            f"{_label.split()[0].lower()}_{_stem(_go2, _ghe)}",
        )

    if _deco_gases:
        st.markdown("**Neck stickers** — for the diver to read, near the cylinder valve")
        for _col, (_label, _go2, _ghe, _sw) in zip(st.columns(3), _deco_gases):
            with _col:
                st.markdown(f"*{_label}*")
                _sticker_buttons(
                    [render_neck_sticker(_go2, _ghe, _sw, 1.6, diver_name, _date_str,
                                         negative=sticker_negative)],
                    f"{_label.split()[0].lower()}_neck_{_stem(_go2, _ghe)}",
                )
    st.caption(
        f"{STICKER_W}×{STICKER_H} px at {STICKER_DPI} dpi each. Deco gas MOD at ppO₂ 1.6 "
        "(the switch depth); back/travel gas MOD at the bottom ppO₂ limit. "
        "A minimum depth is shown for mixes that are hypoxic at the surface."
    )


# ─── Fill cost calculator ─────────────────────────────────────────────────────
with st.expander("💰 Fill Cost Calculator", expanded=False):
    st.caption(
        "Estimate the cost to fill all cylinders for this dive (ignores any gas already in the tanks)"
    )
    fc1, fc2, fc3, fc4 = st.columns(4)
    cost_o2 = fc1.number_input(
        "O₂ per litre",
        min_value=0.0,
        value=_qpf("fc_o2", 0.05),
        step=0.01,
        format="%.2f",
        help="Cost per litre of O₂ gas (pure O₂, used in all cylinders)",
    )
    cost_he = fc2.number_input(
        "He per litre",
        min_value=0.0,
        value=_qpf("fc_he", 0.13),
        step=0.01,
        format="%.2f",
        help="Cost per litre of helium gas",
    )
    cost_tmix = fc3.number_input(
        "Trimix blend charge",
        min_value=0.0,
        value=_qpf("fc_tmix", 40.0),
        step=0.5,
        format="%.2f",
        help="Labour/equipment charge to blend a trimix cylinder",
    )
    cost_nit = fc4.number_input(
        "Nitrox blend charge",
        min_value=0.0,
        value=_qpf("fc_nit", 10.0),
        step=0.5,
        format="%.2f",
        help="Labour/equipment charge to blend a nitrox (EAN) cylinder",
    )

    def _fill_cost(
        o2_pct, he_pct, volume_l, pressure_bar, cost_o2, cost_he, cost_tmix, cost_nit
    ):
        """Cost to fill one cylinder from empty."""
        total_litres = volume_l * pressure_bar
        o2_frac = o2_pct / 100.0
        he_frac = he_pct / 100.0
        gas_cost = (o2_frac * cost_o2 + he_frac * cost_he) * total_litres
        blend_charge = cost_tmix if he_pct > 0 else (cost_nit if o2_pct != 21 else 0.0)
        return gas_cost + blend_charge

    _cylinders_for_cost = [
        ("Back gas", back_gas[0], back_gas[1], back_gas_vol, back_gas_pressure),
    ]
    if lean_enabled:
        _cylinders_for_cost.append(
            (
                f"Lean ({lean_o2}/{lean_he})",
                lean_o2,
                lean_he,
                deco_50_vol,
                deco_50_pressure,
            )
        )
    if rich_enabled:
        _cylinders_for_cost.append(
            (
                f"Rich ({rich_o2}/{rich_he})",
                rich_o2,
                rich_he,
                deco_o2_vol,
                deco_o2_pressure,
            )
        )
    total_cost = 0.0
    cost_rows = []
    for cyl_name, co2, che, cvol, cpres in _cylinders_for_cost:
        c = _fill_cost(co2, che, cvol, cpres, cost_o2, cost_he, cost_tmix, cost_nit)
        total_cost += c
        cost_rows.append(
            {
                "Cylinder": cyl_name,
                "O2%": co2,
                "He%": che,
                "Vol (L)": cvol,
                "Fill (bar)": cpres,
                "Cost": round(c, 2),
            }
        )
    cost_df = pd.DataFrame(cost_rows)
    st.dataframe(
        cost_df,
        hide_index=True,
        width="stretch",
        column_config={"Cost": st.column_config.NumberColumn(format="%.2f")},
    )
    st.markdown(f"**Total fill cost: {total_cost:.2f}**")

    _qp_set(
        {"fc_o2": cost_o2, "fc_he": cost_he, "fc_tmix": cost_tmix, "fc_nit": cost_nit}
    )

# ─── Documentation ────────────────────────────────────────────────────────────
with st.expander("📖 How to use this planner", expanded=False):
    st.markdown("""
### Quick start

Set depth, gas mix, and GF in the sidebar. With **Auto bottom time** enabled, the planner
finds the maximum bottom time where all contingency scenarios still have gas remaining.
To share a plan, copy the URL — all inputs are encoded in the query string.

---

### Reading the table

Each column is a scenario. Red and amber cells flag warnings: ppO₂ limit exceeded, CNS ≥ 80%,
or gas density above the configured limit.

The **Back gas left**, **Lean**, and **Rich** rows show pressure *remaining* after the dive, not
consumed. `--` means that gas was not carried in that scenario (lost gas contingency).
The Bounce column has no leave time shown, as it is not a planned dive.

---

### Reading the profile chart

Select a scenario with the radio buttons above the chart to show its ceiling band and gas
pressure trace. The dashed line and shaded band show your ceiling relative to your actual
depth — any overlap means you are inside your ceiling.

The emergency (GF 99/99) line shows the absolute minimum ascent obligation with no
conservatism applied.

---

### Gas planning

Turn pressure and min gas assume two divers ascending on back gas from depth, with one
minute of problem-solving time at the bottom. "Min gas" is the rock-bottom threshold;
turn pressure is when to head back on a planned penetration dive.

The rule-of-thirds line on the gas chart is a separate reference and does not account for
deco gas use.

---

### Gradient factors

GF Low controls first stop depth; GF High controls conservatism at the surface.
The planner uses Bühlmann ZHL-16C via [decodaitengu](https://github.com/notionparallax/decodaitengu).

---

### Why scenarios and how does auto bottom time work?

Dive planning is easy if you just look at the ideal profile, but if things change, and you're left with your runtimes, then you need some contingency planning. The process of doing those plans is long and often recursive, as a later contingency invalidates the main plan. This planner works out the longest bottom time where all the contingency plans still have gas left, so you can be confident (but do check this against another dive planner) that if something goes wrong, you can still get back safely.
                
The auto bottom time is found by running the main scenario with a long bottom time, then checking the gas left in each contingency scenario. If any scenario runs out of gas, the bottom time is reduced and the scenarios are re-run until all scenarios have gas left at the end. The constraining scenario (the one that runs out of gas first) is flagged in the table with a 🖐️ emoji.

### Caveats

Cross-check plans against Subsurface or your dive computer before use.

Gas switches happen at each gas's own switch depth, including on the way up to the first stop.
With **Minimum stop at gas switches** on, each switch is shown as a stop of at least that
long (longer if deco needs it), so a switch above the first deco stop or between the 3 m stops
(e.g. EAN80 at 10 m) appears as its own row in the table.

This tool is for planning and comparison only.
""")


# Version
try:
    _decotengu_version = importlib.metadata.version("decodaitengu")
except Exception:
    _decotengu_version = "unknown"
st.caption(f"decodaitengu v{_decotengu_version}")
