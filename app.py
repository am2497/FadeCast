"""Fadecast - booking, live walk-in queue and demand forecasting for Clear Cuts.

app.py      pages and menus: sign-in, "About you" form, booking, cancel/move, settings, customer data
live.py     live walk-in queue and the barber's day
insights.py owner dashboard and Holt-Winters forecast
logic.py    the maths (wait estimates, forecast accuracy), tested separately
"""

import base64
import random
import io
import zipfile
import html
import re
import hashlib
import secrets as token_maker
from datetime import date, datetime, time, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
from supabase import create_client

import importlib
import os
import sys


def _reload_changed_modules():
    """After new code is saved, the running server may still hold the old copies of our own files.
    Load any of them again if the file has changed since it was loaded (oldest dependency first)."""
    for name in ("logic", "simulate", "live", "insights"):
        module = sys.modules.get(name)
        if module is None or not getattr(module, "__file__", None):
            continue
        changed = os.path.getmtime(module.__file__)
        if changed > getattr(module, "_fadecast_loaded", 0):
            module = importlib.reload(module)
            module._fadecast_loaded = changed


_reload_changed_modules()

from insights import dashboard  # noqa: E402
from live import public_queue, queue_summary, recent_no_shows, shop_screen, today_page  # noqa: E402
from logic import NO_SHOW_DAYS, NO_SHOW_FLAG, agreement, flagged, ics_event, make_pair, who_goes_first  # noqa: E402

st.set_page_config(page_title="Fadecast · Clear Cuts", page_icon="💈", layout="centered")


def get_db():
    """Give each visitor their own connection, so one person's login never leaks to another."""
    if "db" not in st.session_state:
        st.session_state.db = create_client(st.secrets["SUPABASE_URL"], st.secrets["SUPABASE_KEY"])
    return st.session_state.db


def friendly(error):
    """Turn Supabase's error messages into plain English."""
    text = str(error)
    if "Invalid login credentials" in text:
        return "Wrong email or password."
    if "Email not confirmed" in text:
        return "Please confirm your email first (check your inbox), then log in."
    if "already registered" in text:
        return "There is already an account with this email. Try logging in."
    if "Password should be" in text:
        return "Your password needs at least 6 characters."
    return text


@st.cache_resource
def pending_google_logins():
    """Google sign-in opens in a new browser tab, which is a new Streamlit session. This small store,
    shared by the whole app, keeps each sign-in's secret check code until Google sends the person back."""
    return {}


def google_login_url():
    """Build the 'Continue with Google' link (one-click sign-in, suggested by my supervisor).
    Uses the PKCE method: a secret 'verifier' stays on our server and only its hash goes to Google."""
    if "google_url" not in st.session_state:
        store = pending_google_logins()
        for key in [k for k, (_, made) in store.items() if datetime.now() - made > timedelta(minutes=10)]:
            store.pop(key, None)  # forget sign-ins that were started but never finished
        verifier = token_maker.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        ticket = token_maker.token_urlsafe(16)
        store[ticket] = (verifier, datetime.now())
        back_to = f"{st.secrets['APP_URL'].rstrip('/')}/?login={ticket}"
        st.session_state.google_url = f"{st.secrets['SUPABASE_URL']}/auth/v1/authorize?" + urlencode({
            "provider": "google", "redirect_to": back_to,
            "code_challenge": challenge, "code_challenge_method": "s256"})
    return st.session_state.google_url


def finish_google_login():
    """When Google sends someone back with ?login=...&code=..., swap the code for a Supabase login."""
    ticket, code = st.query_params.get("login"), st.query_params.get("code")
    if not (ticket and code):
        return
    st.query_params.clear()
    entry = pending_google_logins().pop(ticket, None)
    if not entry:
        st.error("That Google sign-in link has expired. Please try again.")
        return
    try:
        res = db.auth.exchange_code_for_session({"auth_code": code, "code_verifier": entry[0]})
        st.session_state.user = res.user
        st.session_state.profile = load_profile(res.user.id)
        st.rerun()
    except Exception as e:
        st.error(f"Google sign-in did not work: {friendly(e)}")


def load_profile(user_id):
    """Read the logged-in person's name and role (customer, barber or owner)."""
    rows = db.table("profiles").select("full_name, role").eq("id", user_id).execute().data
    return rows[0] if rows else {"full_name": None, "role": "customer"}


DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
LONDON = ZoneInfo("Europe/London")
SLOT_STEP = 15  # booking times are offered every 15 minutes
CHANGE_CUTOFF_HOURS = 2  # R02: customers can cancel or move until 2 hours before the start


def when(timestamp):
    """Show a database time as UK time, e.g. 'Sat 14 Nov, 10:30'."""
    return datetime.fromisoformat(timestamp).astimezone(LONDON).strftime("%a %d %b, %H:%M")


def free_slots(barber_id, day, minutes, ignore=None):
    """List the start times on a day when this barber is free for the whole service (R02, R03).
    'ignore' is a booking being moved, so its own current time does not count as busy."""
    h = db.table("opening_hours").select("*").eq("day_of_week", day.weekday()).execute().data[0]
    if h["closed"]:
        return []
    opens = datetime.combine(day, time.fromisoformat(h["opens"]), LONDON)
    closes = datetime.combine(day, time.fromisoformat(h["closes"]), LONDON)
    busy = db.rpc("busy_times", {"p_barber": barber_id, "p_from": opens.isoformat(),
                                 "p_to": closes.isoformat()}).execute().data
    busy = [(datetime.fromisoformat(b["start_time"]), datetime.fromisoformat(b["end_time"])) for b in busy]
    if ignore:
        busy = [b for b in busy if b != ignore]
    now = datetime.now(LONDON)
    slots, start = [], opens
    while start + timedelta(minutes=minutes) <= closes:
        end = start + timedelta(minutes=minutes)
        if start > now and all(not (start < b_end and end > b_start) for b_start, b_end in busy):
            slots.append(start)
        start += timedelta(minutes=SLOT_STEP)
    return slots


def booking_page():
    """R01: a customer picks a service, a barber, a day and a free time."""
    st.header("Book a cut")
    st.caption("Pick a service, a barber and a time.")
    services = db.table("services").select("id, name, price, duration_minutes").eq("active", True) \
        .order("price").execute().data
    barbers = db.table("barbers").select("id, name").eq("active", True).order("id").execute().data
    if not services or not barbers:
        st.info("Booking is not open yet.")
        return

    c1, c2 = st.columns(2)
    service = c1.selectbox("Service", services, format_func=lambda s:
                           f"{s['name']} – £{float(s['price']):.2f} ({s['duration_minutes']} min)")
    barber = c2.selectbox("Barber", barbers, format_func=lambda b: b["name"])
    today = datetime.now(LONDON).date()
    day = st.date_input("Day", value=today, min_value=today, max_value=today + timedelta(days=28),
                        format="DD/MM/YYYY")

    slots = free_slots(barber["id"], day, service["duration_minutes"])
    if not slots:
        st.warning(f"{barber['name']} has no free times on {day.strftime('%A %d %B')}. Try another day or barber.")
        return
    slot = st.selectbox("Time", slots, format_func=lambda t: t.strftime("%H:%M"))

    if st.button("Confirm booking", type="primary", width="stretch"):
        try:
            db.table("bookings").insert({
                "customer_id": user.id,
                "barber_id": barber["id"],
                "service_id": service["id"],
                "start_time": slot.isoformat(),
            }).execute()
            st.session_state.flash = (f"Booked: {service['name']} with {barber['name']} on "
                                      f"{slot.strftime('%A %d %B at %H:%M')}.")
            st.rerun()
        except Exception as e:
            if "no_double_booking" in str(e) or "23P01" in str(e):
                st.error("Sorry, someone has just booked that time. Please pick another.")
            else:
                st.error(f"Could not book: {e}")


def db_message(error):
    """Pull the plain message out of a database error."""
    text = getattr(error, "message", None) or str(error)
    if "no_double_booking" in text or "23P01" in text:
        return "Sorry, that time has just been taken. Please pick another."
    return text


def my_bookings():
    """R02: the customer's upcoming bookings, each one can be cancelled or moved."""
    st.header("My bookings")
    rows = db.table("bookings").select(
        "id, start_time, end_time, status, barber_id, services(name, price, duration_minutes), barbers(name)") \
        .eq("customer_id", user.id).eq("status", "booked") \
        .gte("start_time", datetime.now(LONDON).isoformat()).order("start_time").execute().data
    if not rows:
        st.caption("You have no upcoming bookings.")
        return
    barbers = db.table("barbers").select("id, name").eq("active", True).order("id").execute().data
    st.caption(f"You can cancel or move a booking online up to {CHANGE_CUTOFF_HOURS} hours before it starts.")
    staff = profile["role"] in ("barber", "owner")

    for r in rows:
        title = f"{when(r['start_time'])} · {r['services']['name']} with {r['barbers']['name']}" \
                f" · £{float(r['services']['price']):.2f}"
        with st.expander(title):
            # Instead of reminder emails (R08, dropped because of cost): a calendar file with a 2-hour reminder
            st.download_button("Add to my calendar", key=f"ics_{r['id']}", mime="text/calendar",
                               file_name=f"clear-cuts-{r['id']}.ics",
                               data=ics_event(r["id"], datetime.fromisoformat(r["start_time"]),
                                              datetime.fromisoformat(r["end_time"]),
                                              f"{r['services']['name']} with {r['barbers']['name']}",
                                              "Clear Cuts barbershop",
                                              "Booked with Fadecast. Cancel or move it in My bookings up to "
                                              f"{CHANGE_CUTOFF_HOURS} hours before."))
            # R02: customers cannot change a booking in the last 2 hours (the database enforces this too)
            starts = datetime.fromisoformat(r["start_time"])
            if not staff and starts - datetime.now(LONDON) <= timedelta(hours=CHANGE_CUTOFF_HOURS):
                st.info(f"This booking starts in less than {CHANGE_CUTOFF_HOURS} hours, so it can no longer "
                        "be changed online. Please call the shop if you need to.")
                continue
            if st.button("Cancel this booking", key=f"cancel_{r['id']}"):
                try:
                    db.rpc("cancel_booking", {"p_id": r["id"]}).execute()
                    st.session_state.flash = "Your booking has been cancelled."
                    st.rerun()
                except Exception as e:
                    st.error(db_message(e))

            st.write("**Move to another time**")
            current = datetime.fromisoformat(r["start_time"]).astimezone(LONDON)
            c1, c2 = st.columns(2)
            ids = [b["id"] for b in barbers]
            barber = c1.selectbox("Barber", barbers, key=f"mb_{r['id']}", format_func=lambda b: b["name"],
                                  index=ids.index(r["barber_id"]) if r["barber_id"] in ids else 0)
            today = datetime.now(LONDON).date()
            day = c2.date_input("Day", value=current.date(), min_value=today, max_value=today + timedelta(days=28),
                                format="DD/MM/YYYY", key=f"md_{r['id']}")
            ignore = (datetime.fromisoformat(r["start_time"]), datetime.fromisoformat(r["end_time"])) \
                if barber["id"] == r["barber_id"] else None
            slots = [s for s in free_slots(barber["id"], day, r["services"]["duration_minutes"], ignore)
                     if not (s == current and barber["id"] == r["barber_id"])]
            if not slots:
                st.caption(f"{barber['name']} has no free times that day.")
                continue
            slot = st.selectbox("New time", slots, key=f"mt_{r['id']}", format_func=lambda t: t.strftime("%H:%M"))
            if st.button("Move booking", key=f"move_{r['id']}", type="primary"):
                try:
                    db.rpc("move_booking", {"p_id": r["id"], "p_barber": barber["id"],
                                            "p_start": slot.isoformat()}).execute()
                    st.session_state.flash = (f"Moved to {slot.strftime('%A %d %B at %H:%M')} "
                                              f"with {barber['name']}.")
                    st.rerun()
                except Exception as e:
                    st.error(db_message(e))


def all_bookings():
    """Barbers and the owner see every booking from today onwards."""
    st.header("Bookings")
    start_of_today = datetime.combine(datetime.now(LONDON).date(), time(0), LONDON)
    rows = db.table("bookings").select(
        "start_time, end_time, status, is_walk_in, walk_in_name, customer_id, services(name), barbers(name), "
        "profiles(full_name)") \
        .gte("start_time", start_of_today.isoformat()).order("start_time").execute().data
    if not rows:
        st.caption("No bookings yet.")
        return
    missed = recent_no_shows(db, [r["customer_id"] for r in rows], datetime.now(LONDON))
    st.dataframe(pd.DataFrame([{
        "When": when(r["start_time"]),
        "Until": datetime.fromisoformat(r["end_time"]).astimezone(LONDON).strftime("%H:%M"),
        "Customer": r["walk_in_name"] if r["is_walk_in"] else (r["profiles"] or {}).get("full_name"),
        "Service": r["services"]["name"],
        "Barber": (r["barbers"] or {}).get("name", "Any"),
        "Type": "Walk-in" if r["is_walk_in"] else "Booked online",
        "Status": r["status"].replace("_", " ").capitalize(),
        "Missed recently": (f"⚠ {missed[r['customer_id']]}" if flagged(missed.get(r["customer_id"], 0))
                            else ""),
    } for r in rows]), hide_index=True, width="stretch")
    st.caption(f"⚠ means the customer has missed {NO_SHOW_FLAG} or more appointments in the last "
               f"{NO_SHOW_DAYS} days (R12). Worth a reminder call, not a ban.")


def fetch_all(build_query, page_size=1000):
    """Supabase sends at most 1,000 rows at a time, so ask page by page until everything has arrived."""
    rows, start = [], 0
    while True:
        chunk = build_query().range(start, start + page_size - 1).execute().data
        rows += chunk
        if len(chunk) < page_size:
            return rows
        start += page_size


def customer_data():
    """R11, R18: the owner downloads the shop's data as CSV and erases a customer's record on request."""
    st.header("Customer data")
    export_tab, backup_tab, erase_tab = st.tabs(["Download data (CSV)", "Full backup", "Erase a customer"])

    with backup_tab:
        # R20: a backup the owner can keep, on top of the database host's own backups
        st.caption("Downloads every booking and every shop setting as one ZIP file of spreadsheets (CSV). "
                   "Keep it somewhere safe, for example once a week. Customer emails are not included.")
        if st.button("Prepare backup"):
            tables = {
                "bookings": lambda: db.table("bookings").select(
                    "id, start_time, end_time, status, is_walk_in, barber_id, service_id, created_at, "
                    "started_at, checked_in_at, is_test").order("id"),
                "services": lambda: db.table("services").select("*").order("id"),
                "barbers": lambda: db.table("barbers").select("id, name, active, specialisms").order("id"),
                "opening_hours": lambda: db.table("opening_hours").select("*").order("day_of_week"),
                "priority_factors": lambda: db.table("priority_factors").select("*").order("sort"),
                "priority_settings": lambda: db.table("priority_settings").select("*"),
            }
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
                for name, query in tables.items():
                    data = pd.DataFrame(fetch_all(query))
                    z.writestr(f"{name}.csv", data.to_csv(index=False))
            st.session_state.backup = buffer.getvalue()
        if st.session_state.get("backup"):
            st.download_button("Download backup (ZIP)", st.session_state.backup, mime="application/zip",
                               file_name=f"fadecast-backup-{datetime.now(LONDON):%Y-%m-%d}.zip")

    with export_tab:
        today = datetime.now(LONDON).date()
        c1, c2 = st.columns(2)
        start = c1.date_input("From", value=today - timedelta(days=30), format="DD/MM/YYYY", key="export_from")
        end = c2.date_input("To", value=today, format="DD/MM/YYYY", key="export_to")
        include_test = st.checkbox("Include test (replay) data", value=True)
        if end < start:
            st.error("The 'To' date must be on or after the 'From' date.")
            return
        frm = datetime.combine(start, time(0), LONDON)
        to = datetime.combine(end + timedelta(days=1), time(0), LONDON)

        def bookings_query():
            q = db.table("bookings").select(
                "id, start_time, end_time, status, is_walk_in, walk_in_name, is_test, "
                "services(name, price), barbers(name), profiles(full_name)") \
                .gte("start_time", frm.isoformat()).lt("start_time", to.isoformat()).order("start_time")
            return q if include_test else q.eq("is_test", False)

        rows = fetch_all(bookings_query)
        bookings = pd.DataFrame([{
            "Booking ID": r["id"],
            "Date": datetime.fromisoformat(r["start_time"]).astimezone(LONDON).strftime("%d/%m/%Y"),
            "Start": datetime.fromisoformat(r["start_time"]).astimezone(LONDON).strftime("%H:%M"),
            "End": datetime.fromisoformat(r["end_time"]).astimezone(LONDON).strftime("%H:%M"),
            "Customer": r["walk_in_name"] if r["is_walk_in"] else (r["profiles"] or {}).get("full_name"),
            "Type": "Walk-in" if r["is_walk_in"] else "Booked online",
            "Service": (r["services"] or {}).get("name"),
            "Price (£)": float((r["services"] or {}).get("price") or 0),
            "Barber": (r["barbers"] or {}).get("name", "Any"),
            "Status": r["status"].replace("_", " ").capitalize(),
            "Test data": "Yes" if r["is_test"] else "No",
        } for r in rows])
        st.write(f"**{len(bookings)} bookings** from {start.strftime('%d/%m/%Y')} to {end.strftime('%d/%m/%Y')}.")
        if not bookings.empty:
            st.dataframe(bookings.head(20), hide_index=True, width="stretch")
            st.caption("Showing the first 20 rows. The download has them all.")
            st.download_button("Download bookings (CSV)", bookings.to_csv(index=False).encode("utf-8-sig"),
                               file_name=f"fadecast-bookings-{start}-to-{end}.csv", mime="text/csv")

        customers = pd.DataFrame(db.rpc("customer_list", {}).execute().data)
        if not customers.empty:
            st.download_button("Download customer list (CSV)", customers.rename(columns={
                "full_name": "Name", "email": "Email", "joined": "Joined", "bookings": "Bookings",
                "last_booking": "Last booking"}).drop(columns="id").to_csv(index=False).encode("utf-8-sig"),
                file_name=f"fadecast-customers-{today}.csv", mime="text/csv")

    with erase_tab:
        st.caption("Use this when a customer asks for their data to be deleted (UK GDPR right to erasure). "
                   "Their login, email address and name are deleted, and any future bookings are cancelled. "
                   "Their past visits stay only as anonymous counts, so the dashboard and forecast still work. "
                   "This cannot be undone.")
        customers = db.rpc("customer_list", {}).execute().data
        if not customers:
            st.info("There are no customer accounts yet.")
            return
        choice = st.selectbox("Customer", customers, format_func=lambda c:
                              f"{c['full_name'] or 'No name'} · {c['email']} · {c['bookings']} booking(s)")
        sure = st.checkbox(f"I understand that this permanently erases {choice['email']}")
        if st.button("Erase this customer", type="primary", disabled=not sure):
            try:
                kept = db.rpc("erase_customer", {"p_customer": choice["id"]}).execute().data
                st.session_state.flash = (f"Erased {choice['email']}. {kept} past booking(s) kept "
                                          "as anonymous counts.")
                st.rerun()
            except Exception as e:
                st.error(getattr(e, "message", None) or str(e))


def clean(value):
    """Turn a value from an editable table into something the database understands."""
    if value is None:
        return None
    if isinstance(value, time):
        return value.strftime("%H:%M")
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return value.item() if hasattr(value, "item") else value


def save_changes(table, original, edited, columns, key, editor_key):
    """Compare the table before and after the owner's edits, and save only the rows that changed."""
    changed = 0
    try:
        for i in range(len(edited)):
            update = {}
            for col in columns:
                new, old = clean(edited.iloc[i][col]), clean(original.iloc[i][col])
                if new != old:
                    update[col] = new
            if update:
                res = db.table(table).update(update).eq(key, clean(original.iloc[i][key])).execute()
                if not res.data:
                    st.error("That change was not allowed. Are you logged in as the owner?")
                    return
                changed += 1
    except Exception as e:
        st.error(f"Could not save: {e}")
        return
    st.session_state.pop(editor_key, None)
    st.session_state.flash = f"Saved {changed} change(s)." if changed else "Nothing had changed."
    st.rerun()


def owner_settings():
    """R06: the owner manages services, prices, barbers and opening hours."""
    st.header("Settings")
    services_tab, barbers_tab, hours_tab, priority_tab = st.tabs(
        ["Services", "Barbers", "Opening hours", "Priority queue"])

    with priority_tab:
        priority_settings_tab()

    # Services and prices
    with services_tab:
        st.caption("Change anything in the table, then press Save. Untick 'On the website' to hide a service.")
        original = pd.DataFrame(
            db.table("services").select("id, name, price, duration_minutes, active").order("id").execute().data)
        original["price"] = original["price"].astype(float)
        edited = st.data_editor(original, key="services_editor", hide_index=True, width="stretch",
                                disabled=["id"], column_config={
                                    "id": None,
                                    "name": st.column_config.TextColumn("Service", required=True),
                                    "price": st.column_config.NumberColumn("Price (£)", min_value=0, step=0.5,
                                                                           format="£%.2f", required=True),
                                    "duration_minutes": st.column_config.NumberColumn(
                                        "Time (minutes)", min_value=5, max_value=240, step=5, required=True),
                                    "active": st.column_config.CheckboxColumn("On the website"),
                                })
        if st.button("Save services"):
            save_changes("services", original, edited, ["name", "price", "duration_minutes", "active"],
                         "id", "services_editor")

        with st.form("add_service", clear_on_submit=True):
            st.write("**Add a new service**")
            c1, c2, c3 = st.columns(3)
            name = c1.text_input("Name")
            price = c2.number_input("Price (£)", min_value=0.0, step=0.5)
            minutes = c3.number_input("Time (minutes)", min_value=5, max_value=240, value=30, step=5)
            if st.form_submit_button("Add service"):
                if not name.strip():
                    st.error("Please give the service a name.")
                else:
                    db.table("services").insert(
                        {"name": name.strip(), "price": price, "duration_minutes": int(minutes)}).execute()
                    st.session_state.flash = f"Added {name.strip()}."
                    st.rerun()

    # Barbers
    with barbers_tab:
        st.caption("Rename a barber, or untick 'Working here' if they leave.")
        original = pd.DataFrame(db.table("barbers").select("id, name, active").order("id").execute().data)
        edited = st.data_editor(original, key="barbers_editor", hide_index=True, width="stretch",
                                disabled=["id"], column_config={
                                    "id": None,
                                    "name": st.column_config.TextColumn("Barber", required=True, width="medium"),
                                    "active": st.column_config.CheckboxColumn("Working here", width="medium"),
                                })
        if st.button("Save barbers"):
            save_changes("barbers", original, edited, ["name", "active"], "id", "barbers_editor")

        with st.form("add_barber", clear_on_submit=True):
            name = st.text_input("New barber's name")
            if st.form_submit_button("Add barber"):
                if not name.strip():
                    st.error("Please enter a name.")
                else:
                    db.table("barbers").insert({"name": name.strip()}).execute()
                    st.session_state.flash = f"Added {name.strip()}."
                    st.rerun()

        with st.form("link_barber", clear_on_submit=True):
            st.write("**Give a barber their own login**")
            st.caption("They sign up on this website first, then you enter their email here. "
                       "They will then see the Today page for their chair.")
            c1, c2 = st.columns(2)
            email = c1.text_input("Their email")
            barber = c2.selectbox("They are", original.to_dict("records"), format_func=lambda b: b["name"])
            if st.form_submit_button("Link login"):
                try:
                    db.rpc("make_barber", {"p_email": email, "p_barber": int(barber["id"])}).execute()
                    st.session_state.flash = f"{email} is now linked to {barber['name']}."
                except Exception as e:
                    st.error(getattr(e, "message", None) or str(e))
                else:
                    st.rerun()

    # Opening hours
    with hours_tab:
        st.caption("Set the opening and closing time for each day, or tick 'Closed'.")
        rows = db.table("opening_hours").select("*").order("day_of_week").execute().data
        original = pd.DataFrame([{
            "day_of_week": h["day_of_week"],
            "day": DAYS[h["day_of_week"]],
            "opens": time.fromisoformat(h["opens"]) if h["opens"] else None,
            "closes": time.fromisoformat(h["closes"]) if h["closes"] else None,
            "closed": h["closed"],
        } for h in rows])
        edited = st.data_editor(original, key="hours_editor", hide_index=True, width="stretch",
                                disabled=["day_of_week", "day"], column_config={
                                    "day_of_week": None,
                                    "day": st.column_config.TextColumn("Day", width="medium"),
                                    "opens": st.column_config.TimeColumn("Opens", format="HH:mm", step=900, width="medium"),
                                    "closes": st.column_config.TimeColumn("Closes", format="HH:mm", step=900, width="medium"),
                                    "closed": st.column_config.CheckboxColumn("Closed", width="small"),
                                })
        if st.button("Save opening hours"):
            problems = [r["day"] for _, r in edited.iterrows()
                        if not r["closed"] and (clean(r["opens"]) is None or clean(r["closes"]) is None
                                                or clean(r["closes"]) <= clean(r["opens"]))]
            if problems:
                st.error("Check the times for: " + ", ".join(problems) + ". Closing must be after opening.")
            else:
                save_changes("opening_hours", original, edited, ["opens", "closes", "closed"],
                             "day_of_week", "hours_editor")




def priority_settings_tab():
    """The owner tunes the priority system: on/off, maximum head start, weights and barber specialisms."""
    s = db.table("priority_settings").select("*").eq("id", 1).execute().data[0]
    st.caption("Walk-ins are served first come, first served. A customer's needs score (0 to 100) gives them "
               "a head start, as if they had arrived earlier. Booked appointments are never moved.")
    with st.form("priority_settings"):
        enabled = st.toggle("Use the priority system", value=s["enabled"])
        max_head = st.slider("Head start for a score of 100 (minutes)", 0, 60, s["max_head_start_minutes"], step=5,
                             help="Nobody can be overtaken by more than this many minutes of waiting.")
        slack = st.slider("Prefer a barber who is confident with someone's needs, if they are free within "
                          "(minutes)", 0, 60, s["match_slack_minutes"], step=5)
        # "Go live": hide the made-up test data from the dashboard and forecast without deleting it
        test_data = st.toggle("Include the made-up test data in the dashboard and forecast",
                              value=s.get("include_test_data", True), disabled="include_test_data" not in s,
                              help="Switch this off when the real trial starts. Nothing is deleted.")
        if st.form_submit_button("Save priority settings"):
            changes = {"enabled": enabled, "max_head_start_minutes": max_head, "match_slack_minutes": slack}
            if "include_test_data" in s:
                changes["include_test_data"] = test_data
            db.table("priority_settings").update(changes).eq("id", 1).execute()
            st.session_state.flash = "Priority settings saved."
            st.rerun()

    st.write("**Weights (points)**")
    st.caption("Each need adds its points to the score, up to 100. Ages come from the date of birth.")
    original = pd.DataFrame(db.table("priority_factors").select("code, staff_label, weight, active").order("sort")
                            .execute().data)
    edited = st.data_editor(original, key="weights_editor", hide_index=True, width="stretch",
                            disabled=["code", "staff_label"], column_config={
                                "code": None,
                                "staff_label": st.column_config.TextColumn("Need"),
                                "weight": st.column_config.NumberColumn("Points", min_value=0, max_value=100,
                                                                        step=1, required=True),
                                "active": st.column_config.CheckboxColumn("In use")})
    if st.button("Save weights"):
        save_changes("priority_factors", original, edited, ["weight", "active"], "code", "weights_editor")

    # Alan (7 Dec): if a new kind of need comes up, the shop must be able to tell the system
    with st.form("add_need", clear_on_submit=True):
        st.write("**Add a new need**")
        label = st.text_input("What customers see", placeholder="e.g. I use a hearing aid or cochlear implant")
        c1, c2 = st.columns([3, 1])
        short = c1.text_input("Short name for staff", placeholder="e.g. Hearing aid")
        points = c2.number_input("Points", min_value=0, max_value=100, value=5, step=1)
        if st.form_submit_button("Add need"):
            if not label.strip() or not short.strip():
                st.error("Please fill in both names.")
            else:
                code = re.sub(r"[^a-z0-9]+", "_", short.strip().lower()).strip("_")[:30] or "need"
                existing = {f["code"] for f in db.table("priority_factors").select("code").execute().data}
                base, n = code, 2
                while code in existing:
                    code, n = f"{base}_{n}", n + 1
                top = max([f["sort"] for f in db.table("priority_factors").select("sort").execute().data] or [0])
                try:
                    db.table("priority_factors").insert({"code": code, "label": label.strip(),
                                                         "staff_label": short.strip(), "weight": int(points),
                                                         "automatic": False, "sort": top + 1}).execute()
                    st.session_state.flash = f"Added the need '{short.strip()}' ({int(points)} points)."
                    st.rerun()
                except Exception as e:
                    st.error(getattr(e, "message", None) or str(e))

    st.write("**What each barber is confident with**")
    st.caption("Someone with these needs who asks for any barber goes to a confident barber when possible.")
    factors = db.table("priority_factors").select("code, staff_label, automatic, active").order("sort").execute().data
    codes = [f["code"] for f in factors if f["active"] and (not f["automatic"] or f["code"] == "child")]
    label = {f["code"]: f["staff_label"] for f in factors}
    for b in db.table("barbers").select("id, name, specialisms").eq("active", True).order("id").execute().data:
        with st.form(f"spec_{b['id']}", border=False):
            c1, c2 = st.columns([4, 1], vertical_alignment="bottom")
            chosen = c1.multiselect(b["name"], codes, default=[c for c in b["specialisms"] or [] if c in codes],
                                    format_func=lambda c: label[c])
            if c2.form_submit_button("Save", width="stretch"):
                db.table("barbers").update({"specialisms": chosen}).eq("id", b["id"]).execute()
                st.session_state.flash = f"Saved {b['name']}'s specialisms."
                st.rerun()


def weight_check_page():
    """The barbers check the weights: for pairs of made-up walk-ins they say who should go first,
    and Fadecast shows how often the priority rule agrees with them (validating the weights)."""
    st.header("Check the weights")
    st.caption("Two made-up customers are waiting. Who should go first? Answer as you would in the shop. "
               "Your answers show whether the points for each need feel right.")
    settings = db.table("priority_settings").select("*").eq("id", 1).execute().data[0]
    factors = [f for f in db.table("priority_factors").select("code, staff_label, weight, active").execute().data
               if f["active"] and f["weight"]]
    if len(factors) < 2:
        st.info("At least two needs with points are needed.")
        return
    if "weight_pair" not in st.session_state:
        st.session_state.weight_pair = make_pair(random.Random(), factors, settings["max_head_start_minutes"])
    a, b = st.session_state.weight_pair
    cols = st.columns(2)
    for col, person, name in ((cols[0], a, "Customer A"), (cols[1], b, "Customer B")):
        with col.container(border=True, key=f"card_{name[-1].lower()}"):
            st.subheader(name)
            st.write(f"Has waited **{person['waited']} min**")
            st.write(", ".join(person["labels"]) if person["labels"] else "No needs mentioned")
    choice = None
    c1, c2, c3 = st.columns(3)
    if c1.button("A first", type="primary", width="stretch"):
        choice = "a"
    if c2.button("B first", type="primary", width="stretch"):
        choice = "b"
    if c3.button("Either, it's even", width="stretch"):
        choice = "same"
    if choice:
        system = who_goes_first(a, b, settings["max_head_start_minutes"])
        try:
            db.table("weight_checks").insert({"profile_id": user.id, "person_a": a, "person_b": b,
                                              "choice": choice, "system_choice": system}).execute()
        except Exception as e:
            st.error("Could not save the answer: " + (getattr(e, "message", None) or str(e)))
            return
        st.session_state.flash = ("Saved. Fadecast agrees with you." if choice == system else
                                  "Saved. Fadecast would have chosen differently: "
                                  + {"a": "A first", "b": "B first", "same": "either"}[system] + ".")
        del st.session_state.weight_pair
        st.rerun()

    try:
        checks = db.table("weight_checks").select("choice, system_choice, person_a, person_b").execute().data
    except Exception:
        checks = []
    if checks:
        share, disagreed = agreement(checks)
        st.divider()
        st.metric("Answers that agree with the priority rule", f"{share * 100:.0f}%",
                  help=f"Out of {len(checks)} answers from all staff")
        if disagreed:
            st.write("**Needs involved where staff disagreed**")
            st.dataframe(pd.DataFrame(sorted(disagreed.items(), key=lambda x: -x[1]),
                                      columns=["Need", "Disagreements"]), hide_index=True, width="stretch")
            st.caption("A need that appears often here may have too many or too few points. "
                       "The owner can change the points in Settings, Priority queue.")


def load_answers(user_id):
    """The customer's answers to the About you form, or None if they have not answered yet."""
    rows = db.table("customer_needs").select("*").eq("profile_id", user_id).execute().data
    return rows[0] if rows else None


def about_you_page():
    """Alan's feedback (7 Dec): after signing in, customers answer a few questions. The answers give a
    needs score that only staff can see. Everything except the first save button is optional."""
    answers = st.session_state.get("answers")
    first_time = answers is None
    st.header("About you" if not first_time else f"Welcome, {(profile.get('full_name') or 'there').split()[0]}")
    st.write("Two quick questions. They help the barbers look after you while you wait.")
    factors = [f for f in db.table("priority_factors").select("code, label, automatic, active").order("sort")
               .execute().data if not f["automatic"] and f["active"]]
    current = (answers or {}).get("needs") or []
    old_dob = date.fromisoformat(answers["date_of_birth"]) if answers and answers.get("date_of_birth") else None
    today = datetime.now(LONDON).date()

    with st.form("about_you", border=True):
        dob = st.date_input("1. Your date of birth (optional)", value=old_dob, min_value=date(1910, 1, 1),
                            max_value=today, format="DD/MM/YYYY")
        st.write("2. Does anything make waiting in a busy shop harder for you? Tick any that apply.")
        chosen = [f["code"] for f in factors
                  if st.checkbox(f["label"], value=f["code"] in current, key=f"need_{f['code']}")]
        consent = st.checkbox("I agree that the barbers can see my answers and use them to look after me "
                              "in the queue.", value=bool(answers and answers.get("consent")))
        st.caption("Your answers are private: only the barbers at Clear Cuts can see them, and they are not "
                   "shown to other customers. You can change or delete them on this page at any time.")
        c1, c2 = st.columns(2)
        save = c1.form_submit_button("Save", type="primary", width="stretch")
        skip = c2.form_submit_button("Skip for now" if first_time else "Cancel", width="stretch")

    if save or (skip and first_time):
        if save and chosen and not consent:
            st.error("Please tick the box to agree, or untick your answers to question 2.")
            return
        row = {"profile_id": user.id, "date_of_birth": dob.isoformat() if (save and dob) else None,
               "needs": chosen if save else [], "consent": bool(save and consent),
               "answered_at": datetime.now(LONDON).isoformat()}
        db.table("customer_needs").upsert(row).execute()
        st.session_state.answers = load_answers(user.id)
        st.session_state.flash = "Thanks, saved." if save else "No problem. You can fill this in later under About you."
        if first_time:
            st.session_state.go_to_queue = True  # after the first answers, take them to the queue
        st.rerun()

    if not first_time:
        with st.expander("Delete my answers"):
            st.caption("This removes your date of birth and needs. You will be asked again next time.")
            if st.button("Delete my answers"):
                db.table("customer_needs").delete().eq("profile_id", user.id).execute()
                st.session_state.pop("answers", None)
                st.session_state.answers_deleted = True
                st.session_state.flash = "Your answers have been deleted."
                st.rerun()


def sign_in_page():
    """The first page: sign in on one side, a short description of the app on the other."""
    left, right = st.columns([1, 1], gap="large")
    with right:
        summary = queue_summary(db, LONDON, active_services)
        if summary:
            stats = (f'<div class="fc-stats"><div><span class="fc-num">{summary[0]}</span>'
                     f'<span class="fc-lbl">waiting now</span></div><div><span class="fc-num">{html.escape(summary[1])}'
                     f'</span><span class="fc-lbl">wait if you come now</span></div></div>')
        else:
            stats = '<div class="fc-stats"><div><span class="fc-lbl">The shop is closed right now. You can still book.</span></div></div>'
        st.markdown(f"""<div class="fc-hero">
<div class="fc-eyebrow">CLEAR CUTS · BARBERSHOP</div>
<h1>Fresh cuts, no guesswork.</h1>
<p>Book online, or join the walk-in queue from your phone and see how long you will wait.</p>
{stats}
</div>""", unsafe_allow_html=True)
        rows = "".join(f"<tr><td>{html.escape(s['name'])}</td><td>{s['duration_minutes']} min</td>"
                       f"<td class='fc-r'>£{float(s['price']):.0f}</td></tr>" for s in active_services)
        hours = "".join(f"<tr><td>{DAYS[h['day_of_week']]}</td><td colspan='2' class='fc-r'>"
                        + ("Closed" if h["closed"] else f"{h['opens'][:5]}–{h['closes'][:5]}") + "</td></tr>"
                        for h in db.table("opening_hours").select("*").order("day_of_week").execute().data)
        st.markdown(f"""<div class="fc-card"><div class="fc-h">Prices</div><table class="fc-t">{rows}</table>
<div class="fc-h">Opening hours</div><table class="fc-t">{hours}</table></div>""", unsafe_allow_html=True)
    with left:
        st.markdown('<div class="fc-wordmark">FADECAST<span>.</span></div>', unsafe_allow_html=True)
        st.header("Sign in")
        if st.secrets.get("GOOGLE_SIGN_IN", False):
            st.link_button("Continue with Google", google_login_url(), width="stretch")
            st.caption("Or use your email:")
        login_tab, signup_tab = st.tabs(["Sign in", "Create account"])
        with login_tab:
            with st.form("login", border=False):
                email = st.text_input("Email")
                password = st.text_input("Password", type="password")
                if st.form_submit_button("Sign in", type="primary", width="stretch"):
                    try:
                        res = db.auth.sign_in_with_password({"email": email.strip(), "password": password})
                        st.session_state.user = res.user
                        st.session_state.profile = load_profile(res.user.id)
                        st.rerun()
                    except Exception as e:
                        st.error(friendly(e))
        with signup_tab:
            with st.form("signup", border=False):
                name = st.text_input("Your name")
                email = st.text_input("Email", key="signup_email")
                password = st.text_input("Password (at least 6 characters)", type="password", key="signup_pw")
                if st.form_submit_button("Create account", type="primary", width="stretch"):
                    if not name.strip():
                        st.error("Please enter your name.")
                    else:
                        try:
                            res = db.auth.sign_up({"email": email.strip(), "password": password,
                                                   "options": {"data": {"full_name": name.strip()}}})
                            if res.session:
                                st.session_state.user = res.user
                                st.session_state.profile = load_profile(res.user.id)
                                st.rerun()
                            else:
                                st.success("Account created. Check your email to confirm it, then sign in.")
                        except Exception as e:
                            st.error(friendly(e))


def check_in_page():
    """Opened from the QR code on the counter: a customer taps "I'm here" for today's booking or queue place."""
    st.header("Check in")
    start = datetime.combine(datetime.now(LONDON).date(), time(0), LONDON)
    rows = db.table("bookings").select("id, start_time, status, is_walk_in, checked_in_at, services(name), barbers(name)") \
        .eq("customer_id", user.id).in_("status", ["booked", "waiting"]) \
        .gte("start_time", start.isoformat()).lt("start_time", (start + timedelta(days=1)).isoformat()) \
        .order("start_time").execute().data
    if not rows:
        st.info("You have nothing booked today.")
        st.page_link(QUEUE_PAGE, label="Join the walk-in queue instead", icon=":material/groups:")
        return
    for r in rows:
        with st.container(border=True, key=f"card_ci_{r['id']}"):
            what = (r.get("services") or {}).get("name", "")
            if r["is_walk_in"]:
                st.subheader("Your place in the walk-in queue")
                st.write(what)
            else:
                st.subheader(f"{datetime.fromisoformat(r['start_time']).astimezone(LONDON).strftime('%H:%M')} · {what}")
                st.write(f"with {(r.get('barbers') or {}).get('name', 'any barber')}")
            if r.get("checked_in_at"):
                st.success(f"Checked in at {datetime.fromisoformat(r['checked_in_at']).astimezone(LONDON).strftime('%H:%M')}. "
                           "Take a seat, the barber will call you.")
            elif st.button("I'm here", key=f"ci_{r['id']}", type="primary", width="stretch"):
                try:
                    db.rpc("check_in", {"p_id": r["id"]}).execute()
                    st.session_state.flash = "Thanks, you're checked in. Take a seat."
                    st.rerun()
                except Exception as e:
                    st.error(getattr(e, "message", None) or str(e))


def check_in_signed_out():
    """The QR code opens this page; people must sign in first."""
    st.info("Sign in to check in for your booking or to join the queue.")
    sign_in_page()


def log_out():
    try:
        db.auth.sign_out()
    except Exception:
        pass
    for key in ("user", "profile", "db", "answers", "answers_deleted"):
        st.session_state.pop(key, None)
    st.rerun()


# Accessibility (WCAG 2.2 AA): 16px text, dark grey captions with enough contrast,
# big buttons that are easy to tap, and a clear outline on whatever has keyboard focus
st.markdown("""
<style>
html, body, .stApp { font-size: 16px; }
.stApp p, .stApp li, .stApp label, .stApp input, .stApp textarea { font-size: 1rem; }
[data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] p { color: #3f3f46 !important; font-size: 1rem; opacity: 1 !important; }
.stButton button, .stFormSubmitButton button, .stLinkButton a, .stDownloadButton button {
  min-height: 44px; font-weight: 600; border-radius: 10px; }
:focus-visible { outline: 3px solid #1d4ed8 !important; outline-offset: 2px; }
[data-testid="stMetricValue"], [data-testid="stMetricValue"] * { font-size: 1.75rem !important; font-weight: 700; white-space: normal !important; }
h1, h2, h3 { letter-spacing: -0.02em; }
/* cards: every bordered container and form becomes a white card with a soft shadow */
[class*="st-key-card"], [data-testid="stForm"] {
  background: #ffffff; border-radius: 16px !important; box-shadow: 0 1px 2px rgba(0,0,0,.04), 0 4px 16px rgba(0,0,0,.05); }
[data-testid="stForm"] { padding: 18px 20px !important; border: 1px solid #e4e4e7 !important; }
.st-key-card_next, .st-key-card_mine, .st-key-card_chair { border-left: 6px solid #b8860b !important; }
.fc-wordmark { font-weight: 800; letter-spacing: .18em; font-size: 1.05rem; color: #111; }
.fc-wordmark span { color: #b8860b; }
.fc-bar { display: flex; gap: 14px; align-items: baseline; flex-wrap: wrap; }
.fc-who { color: #3f3f46; font-size: .95rem; }
.fc-hero { background: #111111; color: #ffffff; border-radius: 20px; padding: 28px 26px; margin-bottom: 14px; }
.fc-hero h1 { color: #ffffff; font-size: 2rem; line-height: 1.15; margin: 6px 0 10px; padding: 0; }
.fc-hero p { color: #e4e4e7; margin: 0 0 18px; }
.fc-eyebrow { color: #e0b74a; font-weight: 700; letter-spacing: .14em; font-size: .8rem; }
.fc-stats { display: flex; gap: 28px; flex-wrap: wrap; border-top: 1px solid #333; padding-top: 16px; }
.fc-stats div { display: flex; flex-direction: column; }
.fc-num { color: #e0b74a; font-size: 1.9rem; font-weight: 800; line-height: 1.1; }
.fc-lbl { color: #e4e4e7; font-size: .9rem; }
.fc-card { background: #fff; border-radius: 16px; padding: 18px 20px; box-shadow: 0 1px 2px rgba(0,0,0,.04), 0 4px 16px rgba(0,0,0,.05); }
.fc-h { font-weight: 700; margin: 4px 0 6px; }
.fc-t { width: 100%; border-collapse: collapse; margin-bottom: 12px; }
.fc-t td { padding: 6px 0; border-bottom: 1px solid #ececef; color: #18181b; border-left: none; border-right: none; border-top: none; }
.fc-r { text-align: right; }
.fc-tag { color: #8a6508; font-weight: 700; letter-spacing: .12em; font-size: .8rem; }
.fc-screen-head { display: flex; justify-content: space-between; background: #111; color: #e0b74a; font-weight: 800;
  letter-spacing: .14em; border-radius: 16px; padding: 14px 22px; margin-bottom: 16px; font-size: 1.2rem; }
.fc-screen-head span:last-child { color: #fff; letter-spacing: 0; }
.fc-chairs { display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 16px; }
.fc-chair { flex: 1 1 140px; background: #fff; border-radius: 16px; padding: 14px 16px; box-shadow: 0 4px 16px rgba(0,0,0,.06); }
.fc-chair-b { color: #52525b; font-weight: 700; font-size: .9rem; letter-spacing: .08em; text-transform: uppercase; }
.fc-chair-n { font-size: 1.8rem; font-weight: 800; color: #111; }
.fc-free { color: #15803d; }
.fc-next { background: #fff; border-radius: 16px; padding: 14px 18px; box-shadow: 0 4px 16px rgba(0,0,0,.06); }
.fc-next-h { color: #8a6508; font-weight: 800; letter-spacing: .14em; font-size: .85rem; margin-bottom: 6px; }
.fc-next ol { list-style: none; padding: 0; margin: 0; }
.fc-next li { display: flex; align-items: center; gap: 14px; padding: 10px 0; border-bottom: 1px solid #ececef; font-size: 1.4rem; }
.fc-pos { background: #111; color: #e0b74a; border-radius: 999px; min-width: 38px; height: 38px; display: inline-flex;
  align-items: center; justify-content: center; font-weight: 800; font-size: 1.1rem; }
.fc-name { font-weight: 700; flex: 1; }
.fc-eta { color: #3f3f46; font-size: 1.1rem; }
.fc-screen-side { background: #111; border-radius: 16px; padding: 18px; text-align: center; margin-bottom: 12px; }
.fc-scan { text-align: center; font-weight: 700; font-size: 1.1rem; }
</style>
""", unsafe_allow_html=True)

db = get_db()
if "user" not in st.session_state:
    finish_google_login()
user = st.session_state.get("user")
profile = st.session_state.get("profile")
role = profile["role"] if user else None
active_services = db.table("services").select("id, name, price, duration_minutes").eq("active", True) \
    .order("price").execute().data

if role == "customer" and "answers" not in st.session_state and not st.session_state.get("answers_deleted"):
    st.session_state.answers = load_answers(user.id)


def page(fn, title, icon, path, default=False):
    return st.Page(fn, title=title, icon=icon, url_path=path, default=default)


def customer_view():
    """What a customer sees, for the owner to make test bookings."""
    public_queue(db, LONDON, user, active_services)
    booking_page()
    my_bookings()


if not user:
    pages = [page(sign_in_page, "Sign in", ":material/login:", "sign-in", default=True),
             page(lambda: public_queue(db, LONDON, None, active_services), "Live queue", ":material/groups:",
                  "queue"),
             page(check_in_signed_out, "Check in", ":material/how_to_reg:", "check-in")]
elif role == "customer" and st.session_state.get("answers") is None:
    pages = [page(about_you_page, "About you", ":material/person:", "about-you", default=True)]
elif role == "customer":
    pages = [page(lambda: public_queue(db, LONDON, user, active_services), "Queue", ":material/groups:",
                  "queue", default=True),
             page(booking_page, "Book", ":material/calendar_month:", "book"),
             page(my_bookings, "My bookings", ":material/event_available:", "my-bookings"),
             page(check_in_page, "Check in", ":material/how_to_reg:", "check-in"),
             page(about_you_page, "About you", ":material/person:", "about-you")]
else:
    pages = [page(lambda: today_page(db, LONDON, user.id, role == "owner"), "Today", ":material/content_cut:",
                  "today", default=True),
             page(all_bookings, "Bookings", ":material/event_note:", "bookings"),
             page(lambda: shop_screen(db, LONDON, st.secrets.get("APP_URL", "")), "Shop screen", ":material/tv:",
                  "screen"),
             page(weight_check_page, "Check the weights", ":material/balance:", "check-weights")]
    if role == "owner":
        pages += [page(lambda: dashboard(db, LONDON), "Dashboard", ":material/insights:", "dashboard"),
                  page(owner_settings, "Settings", ":material/settings:", "settings"),
                  page(customer_data, "Customer data", ":material/folder_shared:", "customer-data"),
                  page(customer_view, "Customer view", ":material/smartphone:", "customer-view")]

nav = st.navigation(pages, position="top")
QUEUE_PAGE = next((p for p in pages if p.url_path == "queue"), pages[0])
if st.session_state.pop("go_to_queue", False) and nav.url_path != "queue":
    st.switch_page(pages[0])

if user and nav.url_path != "screen":
    c1, c2 = st.columns([4, 1], vertical_alignment="center")
    c1.markdown(f'<div class="fc-bar"><span class="fc-wordmark">FADECAST<span>.</span></span>'
                f'<span class="fc-who">{html.escape(profile.get("full_name") or user.email)} · {role}</span></div>',
                unsafe_allow_html=True)
    if c2.button("Log out", width="stretch"):
        log_out()

if "flash" in st.session_state:
    st.success(st.session_state.pop("flash"))

nav.run()
