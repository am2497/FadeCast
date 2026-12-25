"""Fadecast - the live walk-in queue and the barber's day.

The walk-in queue is served in priority order (see logic.priority_order): first come, first served,
except that a customer's needs score gives them a head start of up to 20 minutes.
Customers never see a score; staff see the score and the needs so they can help.
"""

import html
from datetime import datetime, timedelta

import streamlit as st

from logic import (MATCH_SLACK, MAX_HEAD_START, NO_SHOW_DAYS, apply_pace, flagged, head_start, minutes_until,
                   next_free, no_show_counts, plan_queue, priority_order, usable_paces)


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


@st.cache_data(ttl=600, show_spinner=False)
def _paces(_db):
    try:
        return usable_paces(_db.rpc("barber_pace", {"p_days": 60}).execute().data)
    except Exception:
        return {}  # before sql/15 is applied, or if the database is waking up: use the planned lengths


def barber_paces(db):
    """How fast each barber really is, learned from the last 60 days of finished haircuts (RQ2)."""
    return _paces(db)


def queue_state(db, tz):
    """Everything the queue screens need: queue rows, barbers, the plan and the time now."""
    now = datetime.now(tz)
    barbers = db.table("barbers").select("id, name, specialisms").eq("active", True).order("id").execute().data
    names = {b["id"]: b["name"] for b in barbers}
    settings = priority_settings(db)
    snapshot = apply_pace(load_queue(db, tz), barber_paces(db))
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
        if settings["enabled"]:
            # Tell everyone that priority exists, as the EHRC suggests for queues (Section 3 of the report)
            with st.expander("How the queue order works"):
                st.write("Walk-ins are seen in the order they arrive. Customers who find waiting harder, for "
                         f"example because of a disability, a health condition or their age, can be seen up to "
                         f"{settings['max_head_start']} minutes sooner. Booked appointments are never moved.")
                st.write("You can tell us about anything that makes waiting harder on the About you page after "
                         "signing in. It is optional, and only the barbers see it.")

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
                st.caption("Please stay nearby. The barber will call you. Your wait can change a little: someone "
                           "who finds waiting harder may be seen before you, but only if they arrived within "
                           f"{settings['max_head_start']} minutes of you." if settings["enabled"]
                           else "Please stay nearby. The barber will call you.")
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
            if st.form_submit_button("Join the queue", type="primary", width="stretch"):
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


def recent_no_shows(db, customer_ids, now):
    """R12: missed appointments in the last 90 days for each of these customers."""
    ids = sorted({c for c in customer_ids if c})
    if not ids:
        return {}
    try:
        rows = db.table("bookings").select("customer_id, status, start_time").in_("customer_id", ids) \
            .eq("status", "no_show").gte("start_time", (now - timedelta(days=NO_SHOW_DAYS)).isoformat()) \
            .execute().data
    except Exception:
        return {}
    for r in rows:
        r["start_time"] = datetime.fromisoformat(r["start_time"])
    return no_show_counts(rows, now)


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
            "customer_id, checked_in_at, services(name), profiles(full_name)") \
            .gte("start_time", start_of_day.isoformat()) \
            .lt("start_time", (start_of_day + timedelta(days=1)).isoformat()) \
            .order("start_time").execute().data
        by_id = {r["id"]: r for r in rows}
        missed = recent_no_shows(db, [r["customer_id"] for r in rows], now)

        def missed_badge(r):
            """R12: a warning on customers who often miss appointments."""
            n = missed.get((r or {}).get("customer_id"), 0)
            return f":red-badge[Missed {n} in {NO_SHOW_DAYS} days]" if flagged(n) else ""

        def who(r):
            name = r["walk_in_name"] if r["is_walk_in"] else ((r.get("profiles") or {}).get("full_name") or "Customer")
            return (name or "Walk-in").removeprefix("Demo: ")

        def arrival(r):
            """A badge saying whether a customer has checked in with the QR code."""
            if not r or (r.get("is_walk_in") and not r.get("customer_id")):
                return ""  # added by staff at the counter, so they are here
            if r.get("checked_in_at"):
                return f":green-badge[Arrived {_ts(r['checked_in_at'], tz).strftime('%H:%M')}]"
            return ":gray-badge[Not checked in]" if not r.get("is_walk_in") else ":gray-badge[On the way]"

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
                if st.button("Finished", key=f"fin_{r['id']}", type="primary", width="stretch"):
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
                if arrival(r) or missed_badge(r):
                    st.markdown(f"{arrival(r)} {missed_badge(r)}")
                need = needs_text(r, labels)
                if need:
                    st.markdown(" ".join(f":orange-badge[{n}]" for n in need.split(", ")))
                c1, c2 = st.columns([3, 1])
                if c1.button(f"Start with {me['name']}", key=f"next_{r['id']}", type="primary",
                             width="stretch"):
                    act(r["id"], "in_chair", me["id"])
                # a booked customer can only be a no-show once their time has come (found in test T25)
                early = kind == "booked" and at > now
                if c2.button("No-show", key=f"nextns_{r['id']}", width="stretch", disabled=early,
                             help="Available from the booking time" if early else None):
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
                if arrival(r):
                    c1.markdown(arrival(r))
                if score:
                    gain = round(head_start(score, settings["max_head_start"]).total_seconds() / 60)
                    c1.markdown(f":violet-badge[Priority {score}/100] :gray-badge[moved up {gain} min] "
                                + " ".join(f":orange-badge[{n}]" for n in needs_text(w, labels).split(", ") if n))
                if c2.button(f"Start with {me['name']}", key=f"start_{w['id']}", width="stretch"):
                    act(w["id"], "in_chair", me["id"])
                if c2.button("Left / no-show", key=f"ns_{w['id']}", width="stretch"):
                    act(w["id"], "no_show")

        # ---------- This barber's booked appointments
        st.subheader(f"{me['name']}'s bookings today")
        if not booked:
            st.caption("No more bookings today.")
        for r in booked:
            at = datetime.fromisoformat(r["start_time"]).astimezone(tz).strftime("%H:%M")
            c1, c2, c3 = st.columns([3, 1, 1])
            c1.markdown(f"**{at}** · {who(r)} · {(r.get('services') or {}).get('name', '')} {arrival(r)} "
                        f"{missed_badge(r)}")
            if c2.button("Start", key=f"in_{r['id']}", width="stretch"):
                act(r["id"], "in_chair", me["id"])
            early = datetime.fromisoformat(r["start_time"]).astimezone(tz) > now
            if c3.button("No-show", key=f"nsb_{r['id']}", width="stretch", disabled=early,
                         help="Available from the booking time" if early else None):
                act(r["id"], "no_show")

        done = [r for r in rows if r["barber_id"] == me["id"] and r["status"] in ("finished", "no_show")]
        st.caption(f"Done today: {sum(r['status'] == 'finished' for r in done)} finished, "
                   f"{sum(r['status'] == 'no_show' for r in done)} no-show · updated {now.strftime('%H:%M:%S')}")

    _board()

    # ---------- Add a walk-in who came through the door
    with st.expander("Add a walk-in"):
        factors = [f for f in db.table("priority_factors").select("code, staff_label, automatic, active").order("sort")
                   .execute().data if f["active"] and (not f["automatic"] or f["code"] == "child")]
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
            if st.form_submit_button("Add to queue", type="primary", width="stretch"):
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
            if c1.button("Fill demo queue", width="stretch"):
                db.rpc("demo_queue", {"p_fill": True}).execute()
                st.rerun()
            if c2.button("Clear demo queue", width="stretch"):
                db.rpc("demo_queue", {"p_fill": False}).execute()
                st.rerun()


# ------------------------------------------------------------------ shop screen

def qr_image(url):
    """A QR code (PNG bytes) for the counter and the shop screen, or None if segno is not installed."""
    try:
        import io
        import segno
    except ImportError:
        return None
    buf = io.BytesIO()
    segno.make(url, error="m").save(buf, kind="png", scale=10, border=2, dark="#111111", light="#ffffff")
    return buf.getvalue()


def shop_screen(db, tz, app_url):
    """A big-screen view for a TV in the shop: who is in each chair, who is next, and a QR code to join
    or check in. First names only, no needs and no scores, because everyone in the shop can see it."""
    checkin_url = app_url.rstrip("/") + "/check-in"
    st.markdown("<style>[data-testid='stMainBlockContainer'], .block-container { max-width: 1500px !important; }"
                "</style>", unsafe_allow_html=True)

    @st.fragment(run_every=10)
    def _screen():
        now, barbers, names, snapshot, plan, free_at, blocks, settings = queue_state(db, tz)
        start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        rows = db.table("bookings").select("id, walk_in_name, is_walk_in, barber_id, status, profiles(full_name)") \
            .gte("start_time", start_of_day.isoformat()).lt("start_time", (start_of_day + timedelta(days=1)).isoformat()) \
            .in_("status", ["waiting", "in_chair"]).execute().data
        by_id = {r["id"]: r for r in rows}

        def first_name(r):
            name = (r.get("walk_in_name") if r.get("is_walk_in") else (r.get("profiles") or {}).get("full_name")) or "Guest"
            words = name.removeprefix("Demo: ").split() or ["Guest"]
            # "Mrs Patel" would show only "Mrs", so a title keeps the next word with it
            if len(words) > 1 and words[0].rstrip(".").lower() in ("mr", "mrs", "ms", "miss", "mx", "dr"):
                return html.escape(" ".join(words[:2]))
            return html.escape(words[0])

        st.markdown(f'<div class="fc-screen-head"><span>CLEAR CUTS · LIVE QUEUE</span>'
                    f'<span>{now.strftime("%H:%M")}</span></div>', unsafe_allow_html=True)
        left, right = st.columns([2, 1], gap="large")
        with left:
            chairs = "".join(
                f'<div class="fc-chair"><div class="fc-chair-b">{html.escape(b["name"])}</div><div class="fc-chair-n">'
                + next((first_name(r) for r in rows if r["status"] == "in_chair" and r["barber_id"] == b["id"]),
                       '<span class="fc-free">Free</span>') + "</div></div>" for b in barbers)
            st.markdown(f'<div class="fc-chairs">{chairs}</div>', unsafe_allow_html=True)
            waiting = priority_order([r for r in snapshot if r["status"] == "waiting"], settings["max_head_start"])
            items = "".join(
                f'<li><span class="fc-pos">{i}</span><span class="fc-name">{first_name(by_id.get(w["id"], {}))}</span>'
                f'<span class="fc-eta">{wait_text(minutes_until(plan.get(w["id"], (None, now))[1], now))}</span></li>'
                for i, w in enumerate(waiting[:8], 1))
            st.markdown(f'<div class="fc-next"><div class="fc-next-h">UP NEXT</div><ol>'
                        f'{items or "<li><span class=fc-name>Nobody waiting</span></li>"}</ol></div>',
                        unsafe_allow_html=True)
        with right:
            shortest = 45
            _, start = next_free(free_at, blocks, shortest)
            st.markdown(f'<div class="fc-screen-side"><div class="fc-num">{wait_text(minutes_until(start, now))}</div>'
                        f'<div class="fc-lbl">wait if you join now</div></div>', unsafe_allow_html=True)
            png = qr_image(checkin_url)
            if png:
                st.image(png, width="stretch")
            st.markdown('<div class="fc-scan">Scan to join the queue or check in for your booking</div>',
                        unsafe_allow_html=True)
            if not png:
                st.caption(checkin_url)

    _screen()
