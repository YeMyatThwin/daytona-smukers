"""Streamlit + pydeck Community Club operator dashboard (F1, F6)."""
from __future__ import annotations

import os

import httpx
import pandas as pd
import pydeck as pdk
import streamlit as st

API_BASE = os.getenv("API_BASE_URL", "http://localhost:8000").rstrip("/")

st.set_page_config(
    page_title="Heatwave Alert Router — Marine Parade CC",
    page_icon="🌡️",
    layout="wide",
)


def api_get(path: str):
    with httpx.Client(timeout=15.0) as client:
        r = client.get(f"{API_BASE}{path}")
        r.raise_for_status()
        return r.json()


def api_post(path: str, payload: dict):
    with httpx.Client(timeout=30.0) as client:
        r = client.post(f"{API_BASE}{path}", json=payload)
        r.raise_for_status()
        return r.json()


st.title("🌡️ Heatwave Alert Router — Marine Parade CC")
st.caption("Block-level heat risk map (NO unit numbers shown), escalation board, and Daytona-sandboxed operator copilot. Medical emergencies: always call **995**.")

try:
    stats = api_get("/stats")
    risk_data = api_get("/risk")
    places_data = api_get("/cooling-places")
except Exception as exc:
    st.error(f"Could not reach API at {API_BASE}. Start it with `uvicorn app.main:app --reload`. ({exc})")
    st.stop()

# KPI row
c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("Enrolled Residents", stats["enrolled_residents"], f"{stats['high_vulnerability_residents']} high-vuln")
c2.metric("Alerts Sent", stats["alerts_total"], f"{stats['reply_rate_pct']}% replied")
c3.metric("Non-Replies", stats["alerts_non_replies"])
c4.metric("Open Tasks", stats["tasks_open"], f"{stats['duty_officer_alerts']} duty officer")
c5.metric("AI Spend (est.)", f"${stats['costs']['total_cost_usd']:.4f}", f"{stats['costs']['total_tokens']} tokens")

# Sidebar controls
with st.sidebar:
    st.header("Pilot Controls")
    if st.button("Refresh Forecasts (NEA + Open-Meteo)", use_container_width=True):
        res = api_post("/risk/refresh", {})
        st.success(f"Peak WBGT: {res['peak_wbgt_c']}°C")
        st.rerun()

    if st.button("Simulate Hot Afternoon & Trigger Alerts", type="primary", use_container_width=True):
        res = api_post("/alerts/trigger", {"force_hot_peak_c": 35.0, "use_ai_writer": True})
        st.success(f"Created {res['alerts_created']} alert(s)")
        st.rerun()

    if st.button("Advance Escalation Clock (+31m)", use_container_width=True):
        res = api_post("/escalations/tick", {"advance_minutes": 31})
        st.info(f"Reminders: {res['reminders_sent']}, Dispatched: {res['tasks_dispatched']}")
        st.rerun()

    if st.button("Advance Escalation Clock (+46m)", use_container_width=True):
        res = api_post("/escalations/tick", {"advance_minutes": 46})
        st.info(f"Dispatched: {res['tasks_dispatched']}, Duty Officer: {res['duty_officer_alerts']}")
        st.rerun()

    st.divider()
    st.subheader("Map Layers (F1)")
    show_heat_layer = st.checkbox("Heat risk & resident counts", value=True)
    show_cool_layer = st.checkbox("Cooling places", value=True)
    show_vol_layer = st.checkbox("Vetted volunteers (by home block)", value=True)
    show_task_layer = st.checkbox("Open escalation tasks", value=True)

    st.divider()
    st.caption("Privacy guard: Maps & copilot operate on block-level counts only.")

tab_map, tab_tasks, tab_copilot, tab_broadcasts = st.tabs(
    ["🗺️ Geo-Thermal Map", "📋 Alerts & Tasks", "🤖 Operator Copilot (Daytona)", "📣 Broadcast Approvals"]
)

with tab_map:
    blocks = risk_data["blocks"]
    places = places_data["cooling_places"]

    def band_color(band: str) -> list[int]:
        if band == "high":
            return [229, 57, 53, 210]
        if band == "moderate":
            return [251, 140, 0, 200]
        return [46, 125, 50, 185]

    block_rows = [
        {
            "name": b["name"],
            "block_id": b["block_id"],
            "lat": b["lat"],
            "lon": b["lon"],
            "peak_wbgt_c": b["peak_wbgt_c"] or 0.0,
            "band": b["peak_band"],
            "heat_offset_c": b["heat_offset_c"],
            "residents": b["resident_count"],
            "non_replies": b["non_reply_count"],
            "volunteers": b["volunteer_count"],
            "radius": 28 + b["resident_count"] * 12,
            "color": band_color(b["peak_band"]),
        }
        for b in blocks
    ]
    place_rows = [
        {
            "name": p["name"],
            "category": p["category"],
            "lat": p["lat"],
            "lon": p["lon"],
            "hours": f"{p['open_hour']:02d}:00–{p['close_hour']:02d}:00",
        }
        for p in places
    ]

    vol_rows = [
        {
            "name": f"Volunteers @ {b['name']}",
            "lat": b["lat"] + 0.00018,
            "lon": b["lon"] + 0.00018,
            "peak_wbgt_c": b["peak_wbgt_c"] or 0.0,
            "band": f"{b['volunteer_count']} vetted volunteer(s)",
            "residents": b["resident_count"],
            "non_replies": b["non_reply_count"],
            "radius": 18 + b["volunteer_count"] * 10,
        }
        for b in blocks
        if b["volunteer_count"] > 0
    ]
    task_rows = [
        {
            "name": f"Open Tasks @ {b['name']}",
            "lat": b["lat"] - 0.00018,
            "lon": b["lon"] - 0.00018,
            "peak_wbgt_c": b["peak_wbgt_c"] or 0.0,
            "band": f"{b['open_task_count']} open task(s)",
            "residents": b["resident_count"],
            "non_replies": b["non_reply_count"],
            "radius": 24 + b["open_task_count"] * 12,
        }
        for b in blocks
        if b["open_task_count"] > 0
    ]

    view_state = pdk.ViewState(latitude=1.3032, longitude=103.9095, zoom=14.6, pitch=38)
    layers = []
    if show_heat_layer:
        layers.append(
            pdk.Layer(
                "ScatterplotLayer",
                data=block_rows,
                get_position="[lon, lat]",
                get_radius="radius",
                get_fill_color="color",
                pickable=True,
            )
        )
    if show_cool_layer:
        layers.append(
            pdk.Layer(
                "ScatterplotLayer",
                data=place_rows,
                get_position="[lon, lat]",
                get_radius=32,
                get_fill_color=[2, 136, 209, 220],
                pickable=True,
            )
        )
    if show_vol_layer and vol_rows:
        layers.append(
            pdk.Layer(
                "ScatterplotLayer",
                data=vol_rows,
                get_position="[lon, lat]",
                get_radius="radius",
                get_fill_color=[124, 58, 237, 220],
                pickable=True,
            )
        )
    if show_task_layer and task_rows:
        layers.append(
            pdk.Layer(
                "ScatterplotLayer",
                data=task_rows,
                get_position="[lon, lat]",
                get_radius="radius",
                get_fill_color=[220, 38, 38, 240],
                stroked=True,
                get_line_color=[255, 255, 255, 255],
                line_width_min_pixels=2,
                pickable=True,
            )
        )
    st.pydeck_chart(
        pdk.Deck(
            layers=layers,
            initial_view_state=view_state,
            tooltip={"text": "{name}\nPeak WBGT: {peak_wbgt_c}°C ({band})\nResidents: {residents} | Non-replies: {non_replies}"},
        )
    )
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Block": b["name"],
                    "Peak WBGT (°C)": b["peak_wbgt_c"],
                    "Band": b["peak_band"].upper(),
                    "Offset (°C)": f"+{b['heat_offset_c']:.2f}",
                    "Residents": b["resident_count"],
                    "High-Vuln": b["high_vulnerability_count"],
                    "Volunteers": b["volunteer_count"],
                    "Non-replies": b["non_reply_count"],
                    "Low Conf": "⚠️" if b["low_confidence"] else "OK",
                }
                for b in blocks
            ]
        ),
        use_container_width=True,
        hide_index=True,
    )

with tab_tasks:
    alerts = api_get("/alerts")["alerts"]
    tasks = api_get("/tasks")["tasks"]
    st.subheader("Volunteer Tasks (F5)")
    if tasks:
        st.dataframe(pd.DataFrame(tasks), use_container_width=True, hide_index=True)
    else:
        st.info("No volunteer tasks open yet.")

    st.subheader("Resident Alerts (F2)")
    if alerts:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "ID": a["id"],
                        "Block": a["block_name"],
                        "WBGT": a["forecast_wbgt_c"],
                        "Lang": a["language"].upper(),
                        "Tier": a["vulnerability_tier"],
                        "Status": a["status"],
                        "Caregiver": "Yes" if a["caregiver_notified"] else "No",
                        "Cool Place": a["cool_place_name"],
                    }
                    for a in alerts
                ]
            ),
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.info("No alerts sent yet. Click **Simulate Hot Afternoon & Trigger Alerts** in the sidebar.")

with tab_copilot:
    st.subheader("Ask the Operations Copilot (Anonymised DB in Daytona Sandbox)")
    question = st.text_input(
        "Question",
        value="Which blocks have the most non-replies today?",
        placeholder="e.g., Which blocks are hottest and have the most high-vulnerability residents?",
    )
    if st.button("Ask Copilot", type="primary"):
        with st.spinner("Generating read-only SQL and running on anonymised block snapshot..."):
            ans = api_post("/copilot/ask", {"question": question, "prefer_daytona": True})
        st.markdown(f"**Answer:** {ans['answer']}")
        st.caption(f"Execution mode: `{ans['execution_mode']}` | Rows: `{ans['row_count']}`")
        with st.expander("Executed Read-Only SQL", expanded=True):
            st.code(ans["sql"], language="sql")
        if ans["rows"]:
            st.dataframe(pd.DataFrame(ans["rows"]), use_container_width=True, hide_index=True)

    st.divider()
    st.subheader("Daily Heatwave Event Summary (qwen-flash)")
    if st.button("Generate Daily Summary"):
        with st.spinner("Summarizing aggregate event metrics (zero PII)..."):
            daily = api_get("/copilot/summary")
        st.info(daily["summary"])
        st.caption(f"Model: `{daily.get('model', 'qwen-flash')}` | Reply rate: `{daily['reply_rate_pct']}%` | Fallback: `{daily.get('fallback_used')}`")

with tab_broadcasts:
    st.subheader("Human-Approved Broadcast Queue")
    drafts = api_get("/broadcasts")["broadcasts"]
    if not drafts:
        st.info("No broadcast drafts queued. Ask the copilot to 'draft a broadcast for tomorrow's heatwave'.")
    for d in drafts:
        with st.container(border=True):
            st.markdown(f"**#{d['id']} {d['title']}** — `{d['status']}`")
            st.write(d["body_text"])
            if d["status"] == "pending_approval":
                col1, col2 = st.columns(2)
                if col1.button(f"Approve #{d['id']}", key=f"app_{d['id']}"):
                    api_post(f"/broadcasts/{d['id']}/approve", {"approved_by": "CC Duty Officer", "approve": True})
                    st.rerun()
                if col2.button(f"Reject #{d['id']}", key=f"rej_{d['id']}"):
                    api_post(f"/broadcasts/{d['id']}/approve", {"approved_by": "CC Duty Officer", "approve": False})
                    st.rerun()
