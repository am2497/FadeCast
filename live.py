"""Fadecast - the live walk-in queue and the barber's day.

The walk-in queue is served in priority order (see logic.priority_order): first come, first served,
except that a customer's needs score gives them a head start of up to 20 minutes.
Customers never see a score; staff see the score and the needs so they can help.
"""

from datetime import datetime, timedelta

import streamlit as st

from logic import MATCH_SLACK, MAX_HEAD_START, head_start, minutes_until, next_free, plan_queue, priority_order


def _ts(value, tz):
    return datetime.fromisoformat(value).astimezone(tz) if value else None


def load_queue(db, tz):
    """Today's queue from the database, with times turned into Python times."""
    rows = db.rpc("queue_snapshot", {}).execute().data
    for r in rows:
        for key in ("start_time", "end_time", "started_at", "created_at"):
            r[key] = _ts(r[key], tz)
        r["needs"] = r.get("needs") or []
    return rows


def shop_hours_today(db, now):
    """(opens, closes) as times today, or None if the shop is closed today."""
    h = db.table("opening_hours").select("*").eq("day_of_week", now.weekday()).execute().data[0]
    if h["closed"]:
        return None
    opens = now.replace(hour=int(h["opens"][:2]), minute=int(h["opens"][3:5]), second=0, microsecond=0)
    closes = now.replace(hour=int(h["closes"][:2]), minute=int(h["closes"][3:5]), second=0, microsecond=0)
    return opens, closes


def priority_settings(db):
    """The owner's priority settings, or the defaults if they cannot be read."""
    try:
        rows = db.table("priority_settings").select("*").eq("id", 1).execute().data
    except Exception:
        rows = []
    s = rows[0] if rows else {}
    return {"enabled": s.get("enabled", True),
            "max_head_start": s.get("max_head_start_minutes", MAX_HEAD_START),
            "match_slack": s.get("match_slack_minutes", MATCH_SLACK)}


def factor_labels(db):
    """Short staff labels for each need, e.g. 'mobility' -> 'Mobility'."""
    try:
        return {f["code"]: f["staff_label"] for f in db.table("priority_factors").select("code, staff_label")
                .execute().data}
    except Exception:
        return {}


def queue_state(db, tz):
    """Everything the queue screens need: queue rows, barbers, the plan and the time now."""
    now = datetime.now(tz)
    barbers = db.table("barbers").select("id, name, specialisms").eq("active", True).order("id").execute().data
    names = {b["id"]: b["name"] for b in barbers}
    settings = priority_settings(db)
    snapshot = load_queue(db, tz)
    plan, free_at, blocks = plan_queue(snapshot, list(names), now, settings["max_head_start"],
                                       {b["id"]: b.get("specialisms") or [] for b in barbers},
                                       settings["match_slack"])
    return now, barbers, names, snapshot, plan, free_at, blocks, settings


def wait_text(minutes):
    if minutes <= 0:
        return "now"
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60:02d} min"


def queue_summary(db, tz, services):
    """Two numbers for the sign-in page: people waiting and the wait if you walk in now."""
    now, barbers, names, snapshot, plan, free_at, blocks, _ = queue_state(db, tz)
    hours = shop_hours_today(db, now)
    if not hours or not (hours[0] <= now < hours[1]) or not barbers or not services:
        return None
    waiting = sum(r["status"] == "waiting" for r in snapshot)
    _, start = next_free(free_at, blocks, min(s["duration_minutes"] for s in services))
    return waiting, wait_text(minutes_until(start, now))


# ------------------------------------------------------------------ public / customer view

def public_queue(db, tz, user, services):
    """The live queue everyone can see, refreshed every 15 seconds. Logged-in customers can join it."""

    @st.fragment(run_every=15)
    def _live():
        now, barbers, names, snapshot, plan, free_at, blocks, settings = queue_state(db, tz)
        st.header("Walk-in queue")
        hours = shop_hours_today(db, now)
        if not hours or not (hours[0] <= now < hours[1]):
            st.info("The shop is closed right now, so the queue is not running. You can still book online.")
            return
        if not barbers or not services:
            st.info("The queue is not running yet.")
            return

        waiting = [r for r in snapshot if r["status"] == "waiting"]
        shortest = min(s["duration_minutes"] for s in services)
        bid, start = next_free(free_at, blocks, shortest)
        with st.container(border=True, key="card_summary"):
            c1, c2 = st.columns(2)
            c1.metric("People waiting", len(waiting))
            c2.metric("Wait if you come now", wait_text(minutes_until(start, now)), help="An estimate, worked out from who is in the chair and who is waiting")
        st.caption(f"Updated {now.strftime('%H:%M')}. Updates by itself.")

        if not user:
            st.write("Sign in to join the queue from your phone.")
            return

        mine = next((r for r in waiting if r["mine"]), None)
        if mine:
            order = [r["id"] for r in priority_order(waiting, settings["max_head_start"])]
            position = order.index(mine["id"]) + 1
            b, t = plan.get(mine["id"], (None, now))
            with st.container(border=True, key="card_mine"):
                st.subheader(f"You are number {position}")
                st.write(f"Expected wait: **{wait_text(minutes_until(t, now))}**"
                         + (f" with {names[b]}." if b in names else "."))
                st.caption("Please stay nearby. The barber will call you.")
                if st.button("Leave the queue"):
                    try:
                        db.rpc("cancel_booking", {"p_id": mine["id"]}).execute()
                    except Exception as e:
                        st.error(getattr(e, "message", None) or str(e))
                        return
                    st.rerun()
            return

        with st.form("join_queue", border=True):
            st.subheader("Join the queue")
            service = st.selectbox("Service", services,
                                   format_func=lambda s: f"{s['name']} · £{float(s['price']):.0f} · {s['duration_minutes']} min")
            choice = st.selectbox("Barber", [None] + barbers,
                                  format_func=lambda b: "Any barber (quickest)" if b is None else b["name"])
            if st.form_submit_button("Join the queue", type="primary", use_container_width=True):
                b, t = next_free(free_at, blocks, service["duration_minutes"], choice["id"] if choice else None)
                if t + timedelta(minutes=service["duration_minutes"]) > hours[1]:
                    st.error("Sorry, there is no time left today for that. Please book for another day.")
                    return
                try:
                    db.rpc("join_queue", {"p_service": service["id"], "p_barber": choice["id"] if choice else None,
                                          "p_estimate": minutes_until(t, now)}).execute()
                except Exception as e:
                    st.error(getattr(e, "message", None) or str(e))
                    return
                st.rerun()

    _live()


# ------------------------------------------------------------------ staff view

def needs_text(row, labels):
    """e.g. 'Mobility, Aged 75+' for staff. Ages are shown as a band, never the date of birth."""
    parts = [labels.get(n, n) for n in row.get("needs") or []]
    age = row.get("age_years")
    if age is not None:
        if age >= 75:
            parts.append(labels.get("age_75", "Aged 75+"))
        elif age >= 65:
            parts.append(labels.get("age_65", "Aged 65–74"))
        elif age < 12 and "child" not in (row.get("needs") or []):
            parts.append(labels.get("child", "Child under 12"))
    return ", ".join(parts)


def today_page(db, tz, profile_id, is_owner=False):
    """The barber's day: who is next, the walk-in queue in priority order, and adding walk-ins."""
    barbers = db.table("barbers").select("id, name, profile_id").eq("active", True).order("id").execute().data
    services = db.table("services").select("id, name, duration_minutes").eq("active", True).order("id").execute().data
    if not barbers or not services:
        st.info("Add services and barbers in Settings first.")
        return
    labels = factor_labels(db)
    linked = next((i for i, b in enumerate(barbers) if b["profile_id"] == profile_id), 0)
    top = st.columns([3, 2])
    top[0].header("Today")
    me = top[1].selectbox("Barber", barbers, index=linked, format_func=lambda b: b["name"])

    @st.fragment(run_every=15)
    def _board():
        now, _, names, snapshot, plan, free_at, blocks, settings = queue_state(db, tz)
        start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        rows = db.table("bookings").select(
            "id, start_time, status, is_walk_in, walk_in_name, barber_id, created_at, needs, age_years, "
            "services(name), profiles(full_name)") \
            .gte("start_time", start_of_day.isoformat()) \
            .lt("start_time", (start_of_day + timedelta(days=1)).isoformat()) \
            .order("start_time").execute().data
        by_id = {r["id"]: r for r in rows}

        def who(r):
            name = r["walk_in_name"] if r["is_walk_in"] else ((r.get("profiles") or {}).get("full_name") or "Customer")
            return (name or "Walk-in").removeprefix("Demo: ")

        def act(booking_id, status, barber=None):
            try:
                db.rpc("set_status", {"p_id": booking_id, "p_status": status, "p_barber": barber}).execute()
            except Exception as e:
                st.error(getattr(e, "message", None) or str(e))
                return
            st.rerun(scope="fragment")

        waiting = priority_order([r for r in snapshot if r["status"] == "waiting"], settings["max_head_start"])
        in_chair = [r for r in rows if r["barber_id"] == me["id"] and r["status"] == "in_chair"]
        booked = [r for r in rows if r["barber_id"] == me["id"] and r["status"] == "booked"]

        # ---------- R21: the next customer at the top, with one big button (R22)
        if in_chair:
            r = in_chair[0]
            with st.container(border=True, key="card_chair"):
                st.markdown('<div class="fc-tag">IN THE CHAIR</div>', unsafe_allow_html=True)
                st.subheader(who(r))
                st.write((r.get("services") or {}).get("name", ""))
                if st.button("Finished", key=f"fin_{r['id']}", type="primary", use_container_width=True):
                    act(r["id"], "finished")

        # who this barber should see next: their next booking, or the walk-in the plan gives them
        candidates = [(datetime.fromisoformat(r["start_time"]).astimezone(tz), "booked", r, None) for r in booked]
        candidates += [(plan[w["id"]][1], "walk_in", by_id.get(w["id"], w), w) for w in waiting
                       if w["id"] in plan and plan[w["id"]][0] == me["id"]]
        if candidates and not in_chair:
            at, kind, r, w = min(candidates, key=lambda c: c[0])
            with st.container(border=True, key="card_next"):
                st.markdown('<div class="fc-tag">NEXT UP</div>', unsafe_allow_html=True)
                st.subheader(who(r))
                detail = (r.get("services") or {}).get("name", "")
                if kind == "booked":
                    detail += f" · booked for {at.strftime('%H:%M')}"
                else:
                    detail += f" · walk-in, waiting {minutes_until(now, w['created_at'])} min"
                st.write(detail)
                need = needs_text(r, labels)
                if need:
                    st.markdown(" ".join(f":orange-badge[{n}]" for n in need.split(", ")))
                c1, c2 = st.columns([3, 1])
                if c1.button(f"Start with {me['name']}", key=f"next_{r['id']}", type="primary",
                             use_container_width=True):
                    act(r["id"], "in_chair", me["id"])
                if c2.button("No-show", key=f"nextns_{r['id']}", use_container_width=True):
                    act(r["id"], "no_show")
        elif not in_chair:
            st.info("Nobody is waiting for you right now.")

        # ---------- The walk-in queue, in priority order
        st.subheader(f"Walk-in queue ({len(waiting)})")
        if not waiting:
            st.caption("Nobody is waiting.")
        for pos, w in enumerate(waiting, 1):
            r = by_id.get(w["id"], {})
            b, t = plan.get(w["id"], (None, now))
            score = w.get("priority_score") or 0
            with st.container(border=True, key=f"card_q_{w['id']}"):
                c1, c2 = st.columns([3, 2])
                c1.markdown(f"**{pos}. {who(r) if r else 'Walk-in'}** · {(r.get('services') or {}).get('name', '')}")
                line = (f"Waiting {minutes_until(now, w['created_at'])} min · expected "
                        f"{wait_text(minutes_until(t, now))} with {names.get(b, '?')}")
                if w["barber_id"]:
                    line += f" (asked for {names.get(w['barber_id'], '?')})"
                c1.caption(line)
                if score:
                    gain = round(head_start(score, settings["max_head_start"]).total_seconds() / 60)
                    c1.markdown(f":violet-badge[Priority {score}/100] :gray-badge[moved up {gain} min] "
                                + " ".join(f":orange-badge[{n}]" for n in needs_text(w, labels).split(", ") if n))
                if c2.button(f"Start with {me['name']}", key=f"start_{w['id']}", use_container_width=True):
                    act(w["id"], "in_chair", me["id"])
                if c2.button("Left / no-show", key=f"ns_{w['id']}", use_container_width=True):
                    act(w["id"], "no_show")

        # ---------- This barber's booked appointments
        st.subheader(f"{me['name']}'s bookings today")
        if not booked:
            st.caption("No more bookings today.")
        for r in booked:
            at = datetime.fromisoformat(r["start_time"]).astimezone(tz).strftime("%H:%M")
            c1, c2, c3 = st.columns([3, 1, 1])
            c1.write(f"**{at}** · {who(r)} · {(r.get('services') or {}).get('name', '')}")
            if c2.button("Start", key=f"in_{r['id']}", use_container_width=True):
                act(r["id"], "in_chair", me["id"])
            if c3.button("No-show", key=f"nsb_{r['id']}", use_container_width=True):
                act(r["id"], "no_show")

        done = [r for r in rows if r["barber_id"] == me["id"] and r["status"] in ("finished", "no_show")]
        st.caption(f"Done today: {sum(r['status'] == 'finished' for r in done)} finished, "
                   f"{sum(r['status'] == 'no_show' for r in done)} no-show · updated {now.strftime('%H:%M:%S')}")

    _board()

    # ---------- Add a walk-in who came through the door
    with st.expander("Add a walk-in"):
        factors = [f for f in db.table("priority_factors").select("code, staff_label, automatic").order("sort")
                   .execute().data if not f["automatic"] or f["code"] == "child"]
        with st.form("add_walk_in", clear_on_submit=True, border=False):
            name = st.text_input("Name (first name is fine)")
            c1, c2 = st.columns(2)
            service = c1.selectbox("Service", services, format_func=lambda s: s["name"])
            choice = c2.selectbox("Barber", [None] + barbers,
                                  format_func=lambda b: "Any barber" if b is None else b["name"])
            needs = st.multiselect("Any needs they mention (optional, only with their agreement)", factors,
                                   format_func=lambda f: f["staff_label"])
            age = st.number_input("Age, if they are 65+ or a child (optional)", min_value=0, max_value=120,
                                  value=None, step=1)
            if st.form_submit_button("Add to queue", type="primary", use_container_width=True):
                now, _, _, _, _, free_at, blocks, _ = queue_state(db, tz)
                _, t = next_free(free_at, blocks, service["duration_minutes"], choice["id"] if choice else None)
                try:
                    db.rpc("add_walk_in", {"p_name": name, "p_service": service["id"],
                                           "p_barber": choice["id"] if choice else None,
                                           "p_estimate": minutes_until(t, now),
                                           "p_needs": [f["code"] for f in needs],
                                           "p_age": int(age) if age is not None else None}).execute()
                    st.toast(f"Added {name or 'walk-in'}: estimated wait {wait_text(minutes_until(t, now))}.")
                except Exception as e:
                    st.error(getattr(e, "message", None) or str(e))

    if is_owner:
        with st.expander("Demo queue (for testing)"):
            st.caption("Fills today's queue with 7 made-up walk-ins, some with needs, to show how the "
                       "priority order works. They are marked as test data.")
            c1, c2 = st.columns(2)
            if c1.button("Fill demo queue", use_container_width=True):
                db.rpc("demo_queue", {"p_fill": True}).execute()
                st.rerun()
            if c2.button("Clear demo queue", use_container_width=True):
                db.rpc("demo_queue", {"p_fill": False}).execute()
                st.rerun()
