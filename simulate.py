"""Fadecast - a simulation that tests the priority queue before it is used on real customers.

It makes up many busy days of walk-ins (made-up data), then serves each day twice:
  1. first come, first served (how the shop works today), and
  2. with the priority system (needs give a head start of up to MAX_HEAD_START minutes).
It then compares how long people waited. This is the "known (mock) dataset" stage of testing that my
supervisor asked for on 7 Dec 2026; the real shop trial comes later.

Assumptions (stated in the report): walk-ins only (booked appointments are left out because the priority
system never moves them); 3 barbers; services of 45 or 60 minutes; arrivals busier in the afternoon;
about 1 in 4 people have one need and about 1 in 8 are 65 or over (made-up proportions, not statistics).

Run on its own with:  python simulate.py
"""

import random
from statistics import mean

from logic import MAX_HEAD_START

# The weights used in the live system (sql/11_priority_system.sql). Kept here so the simulation runs
# without the database; the dashboard passes in the owner's current weights instead.
DEFAULT_WEIGHTS = {"age_75": 15, "age_65": 8, "child": 8, "mobility": 20, "pain_fatigue": 15,
                   "neurodivergent": 15, "anxiety": 10, "pregnancy": 10, "sight": 5, "hearing": 5, "carer": 5}
NEEDS = ["mobility", "pain_fatigue", "neurodivergent", "anxiety", "sight", "hearing", "carer"]
OPEN_MINUTES = 11 * 60          # 09:00 to 20:00
HOURLY_SHAPE = [0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.3, 1.6, 1.7, 1.5, 1.0]  # busier from about 3pm


def score_for(needs, age, weights):
    """The same rule as the database: add up the points, capped at 100."""
    total = sum(weights.get(n, 0) for n in needs)
    if age is not None:
        if age >= 75:
            total += weights.get("age_75", 0)
        elif age >= 65:
            total += weights.get("age_65", 0)
        elif age < 12:
            total += weights.get("child", 0)
    return min(100, total)


def make_day(rng, walk_ins, weights):
    """One made-up day of walk-ins: arrival minute, service length, needs and age."""
    people = []
    for i in range(walk_ins):
        hour = rng.choices(range(len(HOURLY_SHAPE)), weights=HOURLY_SHAPE)[0]
        arrival = hour * 60 + rng.random() * 60
        if arrival > OPEN_MINUTES - 60:
            arrival = OPEN_MINUTES - 60 - rng.random() * 30
        r = rng.random()
        age = rng.randint(6, 11) if r < 0.06 else rng.randint(16, 64) if r < 0.88 else \
            rng.randint(65, 74) if r < 0.96 else rng.randint(75, 89)
        needs = [rng.choice(NEEDS)] if rng.random() < 0.25 else []
        people.append({"id": i, "arrival": arrival, "minutes": rng.choice([45, 45, 45, 60, 60]),
                       "needs": needs, "age": age, "score": score_for(needs, age, weights)})
    return people


def serve(people, barbers, max_head_start):
    """Serve one day. Whenever a barber is free, they take the waiting person who is first in
    priority order (arrival time minus head start). max_head_start = 0 means first come, first served.
    Returns {person id: minutes waited}."""
    free_at = [0.0] * barbers
    left = sorted(people, key=lambda p: p["arrival"])
    waits = {}
    while left:
        b = min(range(barbers), key=lambda i: free_at[i])
        now = free_at[b]
        waiting = [p for p in left if p["arrival"] <= now]
        if not waiting:                       # nobody here yet: the barber waits for the next arrival
            now = left[0]["arrival"]
            waiting = [p for p in left if p["arrival"] <= now]
        nxt = min(waiting, key=lambda p: (p["arrival"] - p["score"] / 100 * max_head_start, p["arrival"]))
        waits[nxt["id"]] = now - nxt["arrival"]
        free_at[b] = now + nxt["minutes"]
        left.remove(nxt)
    return waits


def run(days=200, walk_ins=30, barbers=3, max_head_start=MAX_HEAD_START, weights=None, seed=2026):
    """Simulate many days both ways. Returns one row per person with both waits, plus a summary."""
    rng = random.Random(seed)
    weights = weights or DEFAULT_WEIGHTS
    rows = []
    for day in range(days):
        people = make_day(rng, walk_ins, weights)
        fcfs = serve(people, barbers, 0)
        prio = serve(people, barbers, max_head_start)
        for p in people:
            rows.append({"day": day, "score": p["score"], "has_needs": p["score"] > 0,
                         "fcfs": fcfs[p["id"]], "priority": prio[p["id"]],
                         "change": prio[p["id"]] - fcfs[p["id"]]})
    return rows, summarise(rows)


def percentile(values, q):
    values = sorted(values)
    if not values:
        return 0.0
    k = (len(values) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


def summarise(rows):
    """The numbers for the report: average and 90th-percentile wait for each group, both ways."""
    out = {}
    for group, pick in (("Score 20+", lambda r: r["score"] >= 20), ("With needs", lambda r: r["has_needs"]),
                        ("No needs", lambda r: not r["has_needs"]), ("Everyone", lambda r: True)):
        g = [r for r in rows if pick(r)]
        out[group] = {
            "people": len(g),
            "avg_fcfs": mean(r["fcfs"] for r in g) if g else 0.0,
            "avg_priority": mean(r["priority"] for r in g) if g else 0.0,
            "p90_fcfs": percentile([r["fcfs"] for r in g], 0.9),
            "p90_priority": percentile([r["priority"] for r in g], 0.9),
            "worse_by_10_plus": sum(r["change"] >= 10 for r in g),
        }
    out["Worst extra wait (min)"] = max((r["change"] for r in rows), default=0.0)
    return out


if __name__ == "__main__":
    rows, s = run()
    print(f"{len(rows)} made-up walk-ins over 200 days, 3 barbers, head start up to {MAX_HEAD_START} min\n")
    print(f"{'Group':<12}{'People':>8}{'Avg FCFS':>10}{'Avg prio':>10}{'P90 FCFS':>10}{'P90 prio':>10}{'10+ min worse':>15}")
    for g in ("Score 20+", "With needs", "No needs", "Everyone"):
        v = s[g]
        print(f"{g:<12}{v['people']:>8}{v['avg_fcfs']:>10.1f}{v['avg_priority']:>10.1f}"
              f"{v['p90_fcfs']:>10.1f}{v['p90_priority']:>10.1f}{v['worse_by_10_plus']:>15}")
    print(f"\nWorst extra wait for any one person: {s['Worst extra wait (min)']:.1f} min")
    print("\nHead start  avg wait score 20+  avg wait no needs  worst extra wait")
    for h in (0, 10, 20, 30, 40):
        _, t = run(max_head_start=h)
        print(f"{h:>6} min {t['Score 20+']['avg_priority']:>16.1f} {t['No needs']['avg_priority']:>18.1f} "
              f"{t['Worst extra wait (min)']:>16.1f}")
