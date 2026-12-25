"""Fadecast - the maths behind the live queue and the forecast.

Kept separate from the web pages so it can be tested on its own.
"""

from datetime import datetime, timedelta, timezone

import numpy as np

ZONE_UTC = timezone.utc


# ---------------------------------------------------------------- live queue (wait estimates)

def earliest_start(free_from, minutes, blocks):
    """The first time from `free_from` when a barber has `minutes` clear, given the
    times already taken (`blocks` = list of (start, end))."""
    t = free_from
    for start, end in sorted(blocks):
        if end <= t:
            continue  # already over
        if t + timedelta(minutes=minutes) <= start:
            break  # fits before this one
        t = max(t, end)  # clashes, so try after it
    return t


# ---------------------------------------------------------------- priority system

MAX_HEAD_START = 20  # minutes: a needs score of 100 counts as arriving 20 minutes earlier
MATCH_SLACK = 15     # minutes: how much later a better-matched barber can be and still be chosen


def head_start(score, max_head_start=MAX_HEAD_START):
    """Turn a needs score (0-100) into a head start in minutes. 50 points = 10 minutes."""
    score = max(0, min(100, score or 0))
    return timedelta(minutes=score / 100 * max_head_start)


def priority_order(waiting, max_head_start=MAX_HEAD_START):
    """Sort the waiting walk-ins into the order they will be served.

    Everyone starts from the time they arrived. A needs score moves that time earlier by up to
    `max_head_start` minutes, as if they had arrived earlier. So:
      * with no needs, the queue is plain first come, first served;
      * waiting time always counts, so nobody can be overtaken by more than `max_head_start`
        minutes of waiting, and nobody waits forever;
      * if two people end up level, the one who arrived first goes first.
    """
    return sorted(waiting, key=lambda r: (r["created_at"] - head_start(r.get("priority_score"), max_head_start),
                                          r["created_at"]))


def best_match(needs, specialisms):
    """How many of a customer's needs a barber is confident with."""
    return len(set(needs or []) & set(specialisms or []))


def plan_queue(snapshot, barber_ids, now, max_head_start=MAX_HEAD_START, specialisms=None,
               match_slack=MATCH_SLACK):
    """Work out who each waiting walk-in will go to and when.

    How it works:
      1. Each barber is free now, or when the person in their chair should finish.
      2. Online bookings for the rest of today are times the barber is already taken.
      3. Walk-ins are served in priority order (see priority_order). Each goes to the barber they
         asked for, or to whichever barber can start them soonest. If they have needs and a barber
         is confident with them, that barber is chosen as long as it is no more than `match_slack`
         minutes later than the soonest.
    Returns (plan, free_at, blocks): plan maps booking id -> (barber id, expected start time).
    """
    specialisms = specialisms or {}
    free_at = {b: now for b in barber_ids}
    blocks = {b: [] for b in barber_ids}

    for r in snapshot:
        bid = r["barber_id"]
        if bid not in free_at:
            continue
        if r["status"] == "in_chair":
            started = r["started_at"] or r["start_time"]
            done = started + timedelta(minutes=r["duration_minutes"])
            free_at[bid] = max(free_at[bid], done)
        elif r["status"] == "booked" and not r["is_walk_in"]:
            blocks[bid].append((r["start_time"], r["end_time"]))

    plan = {}
    waiting = priority_order([r for r in snapshot if r["status"] == "waiting"], max_head_start)
    for w in waiting:
        options = [w["barber_id"]] if w["barber_id"] in free_at else list(free_at)
        if not options:
            continue
        starts = {bid: earliest_start(free_at[bid], w["duration_minutes"], blocks[bid]) for bid in options}
        soonest = min(starts.values())
        best = min(((bid, t) for bid, t in starts.items()), key=lambda x: x[1])
        if w.get("needs") and len(options) > 1:
            # a barber who is confident with this person's needs, if they are not much later
            matched = [(bid, t) for bid, t in starts.items()
                       if best_match(w["needs"], specialisms.get(bid)) and t <= soonest + timedelta(minutes=match_slack)]
            if matched:
                best = max(matched, key=lambda x: (best_match(w["needs"], specialisms.get(x[0])), -x[1].timestamp()))
        bid, t = best
        plan[w["id"]] = best
        free_at[bid] = t + timedelta(minutes=w["duration_minutes"])
    return plan, free_at, blocks


def next_free(free_at, blocks, minutes, barber_id=None):
    """When a new walk-in would start: with a chosen barber, or the soonest of any barber.
    Returns (barber id, start time)."""
    options = [barber_id] if barber_id in free_at else list(free_at)
    best = None
    for bid in options:
        t = earliest_start(free_at[bid], minutes, blocks[bid])
        if best is None or t < best[1]:
            best = (bid, t)
    return best


def minutes_until(t, now):
    return max(0, round((t - now).total_seconds() / 60))


# ---------------------------------------------------------------- forecast accuracy

def seasonal_naive(train, horizon, season):
    """The simple baseline: each day is the same as the same weekday last week."""
    last = np.asarray(train[-season:], dtype=float)
    return np.resize(last, horizon)


def mase(actual, predicted, train, season):
    """Mean Absolute Scaled Error: below 1 means better than the simple 'same as last week' guess
    (measured on the training data)."""
    actual, predicted, train = (np.asarray(x, dtype=float) for x in (actual, predicted, train))
    scale = np.mean(np.abs(train[season:] - train[:-season]))
    return float(np.mean(np.abs(actual - predicted)) / scale) if scale else float("nan")


def mape(actual, predicted):
    """Mean Absolute Percentage Error: on average, how far off in % (days with 0 customers skipped)."""
    actual, predicted = np.asarray(actual, dtype=float), np.asarray(predicted, dtype=float)
    mask = actual > 0
    return float(np.mean(np.abs((actual[mask] - predicted[mask]) / actual[mask])) * 100) if mask.any() else float("nan")


def open_days(start, end, closed_weekdays):
    """Every date from start to end (inclusive) when the shop is open."""
    days, d = [], start
    while d <= end:
        if d.weekday() not in closed_weekdays:
            days.append(d)
        d += timedelta(days=1)
    return days


# ---------------------------------------------------------------- calendar files and no-show flags

NO_SHOW_FLAG = 2       # R12: flag a customer who has missed this many appointments...
NO_SHOW_DAYS = 90      # ...in this many days


def ics_event(uid, start, end, title, location="Clear Cuts", description=""):
    """An .ics calendar file for one booking, so a customer can add it to their phone's calendar.
    This replaces reminder emails (R08), which were dropped because of cost."""
    def stamp(t):
        return t.astimezone(ZONE_UTC).strftime("%Y%m%dT%H%M%SZ")

    def safe(text):  # .ics needs commas, semicolons and backslashes escaped
        return str(text).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")

    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Fadecast//Clear Cuts//EN", "BEGIN:VEVENT",
             f"UID:fadecast-{uid}@clearcuts", f"DTSTAMP:{stamp(datetime.now(ZONE_UTC))}",
             f"DTSTART:{stamp(start)}", f"DTEND:{stamp(end)}", f"SUMMARY:{safe(title)}",
             f"LOCATION:{safe(location)}", f"DESCRIPTION:{safe(description)}",
             "BEGIN:VALARM", "TRIGGER:-PT2H", "ACTION:DISPLAY", f"DESCRIPTION:{safe(title)}", "END:VALARM",
             "END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(lines) + "\r\n"


def no_show_counts(rows, now, days=NO_SHOW_DAYS):
    """Count each customer's missed appointments in the last `days` days.
    `rows` are bookings with customer_id, status and start_time (a datetime)."""
    since = now - timedelta(days=days)
    counts = {}
    for r in rows:
        if r.get("customer_id") and r.get("status") == "no_show" and since <= r["start_time"] <= now:
            counts[r["customer_id"]] = counts.get(r["customer_id"], 0) + 1
    return counts


def flagged(count, threshold=NO_SHOW_FLAG):
    return count >= threshold


# ---------------------------------------------------------------- learned haircut times (RQ2)

PACE_MIN_HAIRCUTS = 10        # use a barber's real pace only once there are this many finished haircuts
PACE_LIMITS = (0.6, 1.6)      # and ignore anything outside this range as a sign of bad data


def usable_paces(rows, min_haircuts=PACE_MIN_HAIRCUTS, limits=PACE_LIMITS):
    """From barber_pace rows ({barber_id, pace, haircuts}) keep the paces that can be trusted.
    A pace of 1.10 means the barber usually takes 10% longer than the planned length."""
    out = {}
    for r in rows or []:
        pace = float(r.get("pace") or 0)
        if (r.get("haircuts") or 0) >= min_haircuts and limits[0] <= pace <= limits[1]:
            out[r["barber_id"]] = pace
    return out


def apply_pace(snapshot, paces):
    """Stretch or shrink each queue entry's length by its barber's real pace.
    Entries with no barber yet ('any barber') keep the planned length."""
    for r in snapshot:
        pace = paces.get(r.get("barber_id"))
        if pace and r.get("duration_minutes"):
            r["planned_minutes"] = r["duration_minutes"]
            r["duration_minutes"] = max(5, round(r["duration_minutes"] * pace))
    return snapshot


# ---------------------------------------------------------------- the barbers' weight check

def who_goes_first(a, b, max_head_start=MAX_HEAD_START):
    """'a', 'b' or 'same': which of two waiting walk-ins the priority rule serves first.
    Each person is {waited (minutes), score}."""
    ka = -a["waited"] - head_start(a["score"], max_head_start).total_seconds() / 60
    kb = -b["waited"] - head_start(b["score"], max_head_start).total_seconds() / 60
    if abs(ka - kb) < 0.5:
        return "same"
    return "a" if ka < kb else "b"


def make_pair(rng, factors, max_head_start=MAX_HEAD_START):
    """Two made-up walk-ins for the weight check: one with a need, one without or with another need,
    with waits chosen so that the choice is not obvious (the gap is within the head start)."""
    needs = [f for f in factors if f.get("weight")]
    first = rng.choice(needs)
    second = rng.choice([f for f in needs if f["code"] != first["code"]] + [None, None])
    gap = rng.randint(2, max(3, max_head_start))
    base = rng.randint(5, 25)
    a = {"needs": [first["code"]], "labels": [first["staff_label"]], "score": first["weight"], "waited": base}
    b = {"needs": [second["code"]] if second else [], "labels": [second["staff_label"]] if second else [],
         "score": second["weight"] if second else 0, "waited": base + gap}
    if rng.random() < 0.5:
        a, b = b, a
    return a, b


def agreement(checks):
    """Share of the barbers' choices that match the priority rule, and the needs where they disagreed."""
    if not checks:
        return 0.0, {}
    agree = sum(c["choice"] == c["system_choice"] for c in checks)
    disagreed = {}
    for c in checks:
        if c["choice"] != c["system_choice"]:
            for person in (c["person_a"], c["person_b"]):
                for label in person.get("labels") or ["No needs"]:
                    disagreed[label] = disagreed.get(label, 0) + 1
    return agree / len(checks), disagreed
