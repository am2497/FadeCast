"""Fadecast - the owner's dashboard and the Holt-Winters demand forecast."""

import warnings
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from logic import PACE_LIMITS, PACE_MIN_HAIRCUTS, mape, mase, open_days, seasonal_naive
import simulate

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
TEST_WEEKS = 4      # the last 4 weeks are held back to test the forecast
FUTURE_DAYS = 28    # how far ahead to forecast: 4 weeks (R10)
CUSTOMERS_PER_BARBER = 10  # the owner (interview, 30 Nov 2026): one barber can serve about 10 on a busy day


@st.cache_data(ttl=600, show_spinner="Running the forecast…")
def run_forecast(values, season, horizon_test, horizon_future):
    """Fit Holt-Winters on all but the last few weeks, test it against the simple baseline,
    then refit on everything and forecast ahead."""
    from statsmodels.tsa.holtwinters import ExponentialSmoothing

    y = np.asarray(values, dtype=float)
    train, test = y[:-horizon_test], y[-horizon_test:]

    def fit(data):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ExponentialSmoothing(data, trend="add", damped_trend=True, seasonal="add",
                                        seasonal_periods=season, initialization_method="estimated").fit()

    hw_test = fit(train).forecast(horizon_test)
    naive_test = seasonal_naive(train, horizon_test, season)
    final = fit(y)
    future = final.forecast(horizon_future)
    spread = float(np.std(final.resid)) if len(final.resid) else 0.0
    return {
        "hw_test": np.maximum(hw_test, 0).tolist(),
        "naive_test": naive_test.tolist(),
        "future": np.maximum(future, 0).tolist(),
        "spread": spread,
        "scores": {
            "Holt-Winters": (mase(test, hw_test, train, season), mape(test, hw_test)),
            "Same as last week (baseline)": (mase(test, naive_test, train, season), mape(test, naive_test)),
        },
    }


def fetch_all(build_query, page_size=1000):
    """Supabase sends at most 1,000 rows at a time, so ask page by page until everything has arrived."""
    rows, start = [], 0
    while True:
        chunk = build_query().range(start, start + page_size - 1).execute().data
        rows += chunk
        if len(chunk) < page_size:
            return rows
        start += page_size


def revenue_tab(db, tz, today):
    """R07: revenue per barber and customers per service for a chosen date range, with drill-down by day."""
    c1, c2 = st.columns(2)
    start = c1.date_input("From", value=today - timedelta(days=30), format="DD/MM/YYYY", key="rev_from")
    end = c2.date_input("To", value=today, format="DD/MM/YYYY", key="rev_to")
    if end < start:
        st.error("The 'To' date must be on or after the 'From' date.")
        return
    frm = datetime.combine(start, datetime.min.time(), tz)
    to = datetime.combine(end + timedelta(days=1), datetime.min.time(), tz)
    rows = fetch_all(lambda: db.table("bookings").select("start_time, services(name, price), barbers(name)")
                     .eq("status", "finished").gte("start_time", frm.isoformat())
                     .lt("start_time", to.isoformat()).order("start_time"))
    if not rows:
        st.caption("No finished appointments in these dates.")
        return
    df = pd.DataFrame([{
        "day": datetime.fromisoformat(r["start_time"]).astimezone(tz).date(),
        "Barber": (r["barbers"] or {}).get("name", "Any"),
        "Service": (r["services"] or {}).get("name"),
        "Revenue": float((r["services"] or {}).get("price") or 0),
    } for r in rows])

    k1, k2, k3 = st.columns(3)
    k1.metric("Revenue", f"£{df['Revenue'].sum():,.0f}")
    k2.metric("Customers served", len(df))
    k3.metric("Average per customer", f"£{df['Revenue'].mean():,.2f}")

    left, right = st.columns(2)
    per_barber = df.groupby("Barber", as_index=False).agg(Revenue=("Revenue", "sum"), Customers=("Revenue", "size"))
    fig = px.bar(per_barber, x="Barber", y="Revenue", text_auto=".0f", labels={"Revenue": "Revenue (£)"},
                 title="Revenue per barber")
    fig.update_layout(height=320, margin=dict(t=40, b=10))
    left.plotly_chart(fig, width="stretch")
    per_service = df.groupby("Service", as_index=False).agg(Customers=("Revenue", "size"), Revenue=("Revenue", "sum"))
    fig = px.bar(per_service, x="Service", y="Customers", text_auto=True, title="Customers per service")
    fig.update_layout(height=320, margin=dict(t=40, b=10))
    right.plotly_chart(fig, width="stretch")

    st.write("**Revenue by day**")
    by_day = df.groupby(["day", "Barber"], as_index=False)["Revenue"].sum()
    fig = px.bar(by_day, x="day", y="Revenue", color="Barber", labels={"day": "", "Revenue": "Revenue (£)"})
    fig.update_layout(height=320, margin=dict(t=10, b=10), legend_title_text="")
    st.plotly_chart(fig, width="stretch")

    days = sorted(df["day"].unique(), reverse=True)
    pick = st.selectbox("Look at one day", days, format_func=lambda d: d.strftime("%a %d %b %Y"))
    one = df[df["day"] == pick].groupby(["Barber", "Service"], as_index=False) \
        .agg(Customers=("Revenue", "size"), Revenue=("Revenue", "sum"))
    one["Revenue"] = one["Revenue"].map(lambda v: f"£{v:,.2f}")
    st.dataframe(one, hide_index=True, width="stretch")
    st.caption("Revenue uses each service's current price, for appointments marked finished.")


def dashboard(db, tz):
    st.header("Dashboard and forecast")
    daily = pd.DataFrame(db.rpc("daily_stats", {"p_days": 180}).execute().data)
    if daily.empty:
        st.info("No finished appointments yet. The dashboard fills up as customers are marked finished.")
        return
    daily["day"] = pd.to_datetime(daily["day"]).dt.date
    today = datetime.now(tz).date()

    # ---------- Headline numbers for the last 30 days
    last30 = daily[daily["day"] >= today - timedelta(days=30)]
    served, no_shows = int(last30["served"].sum()), int(last30["no_shows"].sum())
    online_total = int(last30["online"].sum()) + no_shows
    waits = pd.DataFrame(db.rpc("wait_accuracy", {"p_days": 30}).execute().data)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Customers (30 days)", served)
    c2.metric("Walk-ins", f"{(last30['walk_ins'].sum() / served * 100 if served else 0):.0f}%")
    c3.metric("No-show rate", f"{(no_shows / online_total * 100 if online_total else 0):.1f}%",
              help="Out of online bookings")
    if not waits.empty:
        err = (waits["actual_minutes"].astype(float) - waits["estimated_minutes"]).abs()
        c4.metric("Wait estimate error", f"±{err.mean():.1f} min", help="Average difference between the wait "
                  "shown to a walk-in and how long they really waited (RQ2)")
    else:
        c4.metric("Wait estimate error", "–")

    if not use_test_data(db):
        st.caption("Showing real data only: the made-up test data is switched off in Settings.")
    tab_trend, tab_revenue, tab_hours, tab_waits, tab_forecast, tab_fair, tab_sim = st.tabs(
        ["Customers per day", "Revenue and services", "Busiest times", "Wait estimates", "Forecast",
         "Priority fairness", "Priority test"])

    # ---------- RQ5 on recorded data: did customers with needs really wait less, and did others pay for it?
    with tab_fair:
        fairness_tab(db)

    # ---------- Simulation of the priority queue on made-up days (supervisor, 7 Dec: test on mock data first)
    with tab_sim:
        priority_test_tab(db)

    # ---------- Revenue per barber and bookings per service, for any date range (R07)
    with tab_revenue:
        revenue_tab(db, tz, today)

    # ---------- Customers per day
    with tab_trend:
        chart = daily.melt(id_vars="day", value_vars=["online", "walk_ins"], var_name="Type", value_name="Customers")
        chart["Type"] = chart["Type"].map({"online": "Booked online", "walk_ins": "Walk-in"})
        fig = px.bar(chart, x="day", y="Customers", color="Type", labels={"day": ""})
        fig.update_layout(height=360, margin=dict(t=10, b=10), legend_title_text="")
        st.plotly_chart(fig, width="stretch")

    # ---------- Busiest times (heatmap of weekday x hour)
    with tab_hours:
        hourly = pd.DataFrame(db.rpc("hourly_stats", {"p_days": 90}).execute().data)
        if hourly.empty:
            st.caption("Not enough data yet.")
        else:
            grid = hourly.pivot_table(index="day_of_week", columns="hour", values="served", aggfunc="sum").fillna(0)
            grid.index = [DAYS[i] for i in grid.index]
            fig = px.imshow(grid, aspect="auto", color_continuous_scale="Blues",
                            labels=dict(x="Hour of the day", y="", color="Customers"))
            fig.update_layout(height=320, margin=dict(t=10, b=10))
            st.plotly_chart(fig, width="stretch")
            st.caption("Customers served in the last 90 days, by day and hour. Darker means busier.")

    # ---------- Wait estimate accuracy
    with tab_waits:
        waits = pd.DataFrame(db.rpc("wait_accuracy", {"p_days": 90}).execute().data)
        if waits.empty:
            st.caption("No walk-ins with a recorded start time yet.")
        else:
            waits["actual_minutes"] = waits["actual_minutes"].astype(float)
            top = max(waits["estimated_minutes"].max(), waits["actual_minutes"].max()) + 5
            fig = px.scatter(waits, x="estimated_minutes", y="actual_minutes", opacity=0.6,
                             labels={"estimated_minutes": "Wait we showed (min)",
                                     "actual_minutes": "Real wait (min)"})
            fig.add_trace(go.Scatter(x=[0, top], y=[0, top], mode="lines", name="Perfect estimate",
                                     line=dict(dash="dash", color="grey")))
            fig.update_layout(height=360, margin=dict(t=10, b=10))
            st.plotly_chart(fig, width="stretch")
            err = waits["actual_minutes"] - waits["estimated_minutes"]
            st.caption(f"{len(waits)} walk-ins in the last 90 days. On average the estimate was off by "
                       f"{err.abs().mean():.1f} min; {(err.abs() <= 10).mean() * 100:.0f}% were within 10 minutes. "
                       "Dots on the dashed line were spot on.")
        pace_table(db)

    # ---------- Forecast (RQ3)
    with tab_forecast:
        hours = db.table("opening_hours").select("day_of_week, closed").execute().data
        closed = {h["day_of_week"] for h in hours if h["closed"]}
        season = 7 - len(closed)
        history_days = open_days(daily["day"].min(), today - timedelta(days=1), closed)
        counts = daily.set_index("day")["served"].reindex(history_days, fill_value=0)
        horizon_test = TEST_WEEKS * season
        if len(counts) < horizon_test + 3 * season:
            st.info(f"The forecast needs at least {horizon_test + 3 * season} open days of history "
                    f"(there are {len(counts)}).")
            return
        future_days = open_days(today, today + timedelta(days=FUTURE_DAYS - 1), closed)
        result = run_forecast(tuple(counts.tolist()), season, horizon_test, len(future_days))

        st.write("**How many customers to expect in the next four weeks**")
        future = pd.DataFrame({"day": future_days, "forecast": result["future"]})
        fig = go.Figure()
        recent = counts.iloc[-8 * season:]
        fig.add_trace(go.Scatter(x=list(recent.index), y=recent.values, name="Actual", mode="lines+markers",
                                 line=dict(color="#1f77b4")))
        test_days = list(counts.index[-horizon_test:])
        fig.add_trace(go.Scatter(x=test_days, y=result["hw_test"], name="Holt-Winters (test weeks)",
                                 line=dict(color="#ff7f0e", dash="dot")))
        fig.add_trace(go.Scatter(x=test_days, y=result["naive_test"], name="Baseline (test weeks)",
                                 line=dict(color="grey", dash="dot")))
        band = 1.28 * result["spread"]  # roughly an 80% range
        fig.add_trace(go.Scatter(x=future_days + future_days[::-1],
                                 y=[v + band for v in result["future"]] + [max(v - band, 0) for v in result["future"]][::-1],
                                 fill="toself", fillcolor="rgba(255,127,14,0.15)", line=dict(width=0),
                                 name="Likely range", hoverinfo="skip"))
        fig.add_trace(go.Scatter(x=future_days, y=result["future"], name="Forecast", mode="lines+markers",
                                 line=dict(color="#ff7f0e")))
        fig.update_layout(height=420, margin=dict(t=10, b=10), yaxis_title="Customers per day",
                          legend=dict(orientation="h", y=-0.2))
        st.plotly_chart(fig, width="stretch")

        future["Day"] = [d.strftime("%a %d %b") for d in future["day"]]
        future["Expected customers"] = future["forecast"].round().astype(int)
        # Based on the rounded number shown, so the two columns always agree
        future["Suggested barbers"] = np.clip(np.ceil(future["Expected customers"] / CUSTOMERS_PER_BARBER), 1, None).astype(int)
        st.dataframe(future[["Day", "Expected customers", "Suggested barbers"]], hide_index=True,
                     width="stretch")
        st.caption(f"Suggested barbers assumes each barber can see about {CUSTOMERS_PER_BARBER} customers on a busy day "
                   "(the owner's figure from the interview).")

        st.write("**How accurate is it?** Tested on the last 4 weeks, which the model did not see.")
        scores = pd.DataFrame([{"Model": k, "MASE": round(v[0], 2), "MAPE": f"{v[1]:.1f}%"}
                               for k, v in result["scores"].items()])
        st.dataframe(scores, hide_index=True, width="stretch")
        st.caption("MASE below 1 means better than simply guessing 'same as last week'. "
                   "MAPE is how far off the daily forecast was on average, in percent.")


def use_test_data(db):
    try:
        return bool(db.rpc("use_test_data", {}).execute().data)
    except Exception:
        return True


def pace_table(db):
    """How long each barber really takes compared with the planned length (learned haircut times, RQ2)."""
    try:
        rows = db.rpc("barber_pace", {"p_days": 60}).execute().data
        names = {b["id"]: b["name"] for b in db.table("barbers").select("id, name").execute().data}
    except Exception:
        return
    if not rows:
        return
    st.write("**How long each barber really takes** (last 60 days)")
    st.dataframe(pd.DataFrame([{
        "Barber": names.get(r["barber_id"], "?"),
        "Finished haircuts": r["haircuts"],
        "Compared with the planned length": f"{(float(r['pace']) - 1) * 100:+.0f}%",
        "Used for wait estimates": "Yes" if r["haircuts"] >= PACE_MIN_HAIRCUTS and
                                   PACE_LIMITS[0] <= float(r["pace"]) <= PACE_LIMITS[1] else "Not yet",
    } for r in rows]), hide_index=True, width="stretch")
    st.caption(f"Once a barber has {PACE_MIN_HAIRCUTS} or more finished haircuts, the live queue uses their real pace "
               "instead of the planned 45 or 60 minutes, so wait estimates improve as the shop uses Fadecast.")


def fairness_tab(db):
    """RQ5: real waits of walk-ins grouped by needs score, from the recorded estimates and start times."""
    days = st.select_slider("Period", [30, 60, 90, 180], value=90, format_func=lambda d: f"Last {d} days",
                            key="fair_days")
    try:
        rows = db.rpc("priority_fairness", {"p_days": days}).execute().data
    except Exception:
        st.info("The fairness report needs the latest database update (sql/15_improvements.sql).")
        return
    if not rows:
        st.caption("No walk-ins with a recorded start time in this period.")
        return
    table = pd.DataFrame(rows).rename(columns={"needs_group": "Group", "walk_ins": "Walk-ins",
                                               "average_wait": "Average wait (min)",
                                               "median_wait": "Middle wait (min)",
                                               "longest_wait": "Longest wait (min)"})
    st.dataframe(table, hide_index=True, width="stretch")
    fig = px.bar(table, x="Group", y="Average wait (min)", text="Average wait (min)")
    fig.update_layout(height=300, margin=dict(t=10, b=10))
    st.plotly_chart(fig, width="stretch")
    st.caption("Real waits of walk-ins, from joining the queue to sitting in the chair. If the priority system works "
               "as designed, customers with a score of 20+ wait a little less, and everyone else waits only slightly "
               "longer. Compare with the Priority test tab, which shows the same thing on made-up days."
               + (" Includes the made-up test data, whose waits are random." if use_test_data(db) else ""))


@st.cache_data(ttl=600, show_spinner="Simulating…")
def simulate_cached(days, walk_ins, barbers, head_start, weights):
    rows, summary = simulate.run(days=days, walk_ins=walk_ins, barbers=barbers, max_head_start=head_start,
                                 weights=dict(weights))
    sweep = []
    for h in (0, 10, 20, 30, 40):
        _, t = simulate.run(days=days, walk_ins=walk_ins, barbers=barbers, max_head_start=h, weights=dict(weights))
        sweep.append({"Head start (min)": h, "Score 20+": t["Score 20+"]["avg_priority"],
                      "No needs": t["No needs"]["avg_priority"], "Worst extra wait": t["Worst extra wait (min)"]})
    return rows, summary, sweep


def priority_test_tab(db):
    """Serve the same made-up days twice, first come first served and with priority, and compare the waits."""
    st.caption("Made-up walk-in days are served twice: first come, first served, and with the priority system. "
               "This tests the rules on known data before any real customers (mock data, not real results).")
    weights = tuple(sorted((f["code"], f["weight"] if f["active"] else 0) for f in
                           db.table("priority_factors").select("code, weight, active").execute().data)) \
        or tuple(sorted(simulate.DEFAULT_WEIGHTS.items()))
    s = db.table("priority_settings").select("max_head_start_minutes").eq("id", 1).execute().data
    c1, c2, c3 = st.columns(3)
    walk_ins = c1.slider("Walk-ins per day", 10, 45, 30)
    barbers = c2.slider("Barbers", 1, 4, 3)
    head = c3.slider("Head start (min)", 0, 60, s[0]["max_head_start_minutes"] if s else 20, step=5)
    rows, summary, sweep = simulate_cached(200, walk_ins, barbers, head, weights)

    k1, k2, k3 = st.columns(3)
    hi, no = summary["Score 20+"], summary["No needs"]
    k1.metric("Score 20+: average wait", f"{hi['avg_priority']:.1f} min",
              f"{hi['avg_priority'] - hi['avg_fcfs']:+.1f} min", delta_color="inverse")
    k2.metric("No needs: average wait", f"{no['avg_priority']:.1f} min",
              f"{no['avg_priority'] - no['avg_fcfs']:+.1f} min", delta_color="inverse")
    k3.metric("Worst extra wait for one person", f"{summary['Worst extra wait (min)']:.0f} min")

    table = pd.DataFrame([{"Group": g, "People": v["people"],
                           "Average wait, first come (min)": round(v["avg_fcfs"], 1),
                           "Average wait, priority (min)": round(v["avg_priority"], 1),
                           "90% waited less than, first come": round(v["p90_fcfs"], 1),
                           "90% waited less than, priority": round(v["p90_priority"], 1),
                           "Waited 10+ min longer": v["worse_by_10_plus"]}
                          for g, v in summary.items() if isinstance(v, dict)])
    st.dataframe(table, hide_index=True, width="stretch")

    chart = table.melt(id_vars="Group", value_vars=["Average wait, first come (min)", "Average wait, priority (min)"],
                       var_name="Rule", value_name="Average wait (min)")
    chart["Rule"] = chart["Rule"].map({"Average wait, first come (min)": "First come, first served",
                                       "Average wait, priority (min)": "Priority"})
    fig = px.bar(chart, x="Group", y="Average wait (min)", color="Rule", barmode="group",
                 color_discrete_map={"First come, first served": "#a1a1aa", "Priority": "#111111"})
    fig.update_layout(height=320, margin=dict(t=10, b=10), legend_title_text="")
    st.plotly_chart(fig, width="stretch")

    st.write("**Trying different head starts**")
    sw = pd.DataFrame(sweep)
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=sw["Head start (min)"], y=sw["Score 20+"], name="Score 20+", mode="lines+markers",
                             line=dict(color="#b8860b")))
    fig.add_trace(go.Scatter(x=sw["Head start (min)"], y=sw["No needs"], name="No needs", mode="lines+markers",
                             line=dict(color="#111111")))
    fig.update_layout(height=300, margin=dict(t=10, b=10), xaxis_title="Head start for a score of 100 (min)",
                      yaxis_title="Average wait (min)", legend=dict(orientation="h", y=-0.3))
    st.plotly_chart(fig, width="stretch")
    st.caption(f"{len(rows):,} made-up walk-ins over 200 days. Assumes walk-ins only, busier afternoons, "
               "and about 1 in 4 people with a need. The worst extra wait is usually one person missing a "
               "free chair and waiting for the next haircut to finish.")
