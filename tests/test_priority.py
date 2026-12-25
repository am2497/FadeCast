"""Tests for the priority system in logic.py. Run with:  python -m pytest tests
(or just  python tests/test_priority.py)"""

import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from logic import head_start, plan_queue, priority_order  # noqa: E402

NOW = datetime(2026, 12, 19, 15, 0, tzinfo=ZoneInfo("Europe/London"))


def walk_in(i, waited, score=0, needs=None, barber=None, minutes=45):
    return {"id": i, "status": "waiting", "is_walk_in": True, "barber_id": barber, "duration_minutes": minutes,
            "created_at": NOW - timedelta(minutes=waited), "start_time": NOW, "end_time": NOW,
            "started_at": None, "priority_score": score, "needs": needs or []}


def order(rows, **kw):
    return [r["id"] for r in priority_order(rows, **kw)]


def test_no_needs_is_first_come_first_served():
    assert order([walk_in(1, 5), walk_in(2, 20), walk_in(3, 10)]) == [2, 3, 1]


def test_head_start_scale():
    assert head_start(0) == timedelta(0)
    assert head_start(50) == timedelta(minutes=10)
    assert head_start(100) == timedelta(minutes=20)
    assert head_start(250) == timedelta(minutes=20)   # capped
    assert head_start(None) == timedelta(0)


def test_needs_move_someone_up_but_only_by_the_head_start():
    # B arrived 5 min after A but has score 50 (10 min head start), so B goes first
    assert order([walk_in("A", 15), walk_in("B", 10, score=50)]) == ["B", "A"]
    # C arrived 25 min after A; even the maximum head start (20 min) is not enough
    assert order([walk_in("A", 30), walk_in("C", 5, score=100)]) == ["A", "C"]


def test_tie_goes_to_whoever_arrived_first():
    # B's 10 min head start exactly cancels the 10 min difference: A arrived first, so A goes first
    assert order([walk_in("A", 20), walk_in("B", 10, score=50)]) == ["A", "B"]


def test_priority_can_be_switched_off():
    assert order([walk_in("A", 15), walk_in("B", 10, score=50)], max_head_start=0) == ["A", "B"]


def test_booked_appointments_are_not_moved():
    booked = {"id": "booking", "status": "booked", "is_walk_in": False, "barber_id": 1, "duration_minutes": 45,
              "start_time": NOW + timedelta(minutes=10), "end_time": NOW + timedelta(minutes=55),
              "started_at": None, "created_at": NOW - timedelta(days=2), "priority_score": 0}
    plan, _, blocks = plan_queue([booked, walk_in("W", 5, score=100, minutes=45)], [1], NOW)
    assert blocks[1] == [(booked["start_time"], booked["end_time"])]
    assert plan["W"] == (1, booked["end_time"])   # the walk-in waits for the booking, not the other way round


def test_matched_barber_is_chosen_if_not_much_later():
    in_chair = {"id": "x", "status": "in_chair", "is_walk_in": True, "barber_id": 2, "duration_minutes": 45,
                "start_time": NOW, "end_time": NOW, "started_at": NOW - timedelta(minutes=35),
                "created_at": NOW, "priority_score": 0}
    # barber 1 is free now; barber 2 (confident with autism) is free in 10 minutes
    plan, _, _ = plan_queue([in_chair, walk_in("W", 2, score=15, needs=["neurodivergent"])], [1, 2], NOW,
                            specialisms={2: ["neurodivergent"]})
    assert plan["W"][0] == 2
    # with no slack allowed, the soonest barber is used instead
    plan, _, _ = plan_queue([in_chair, walk_in("W", 2, score=15, needs=["neurodivergent"])], [1, 2], NOW,
                            specialisms={2: ["neurodivergent"]}, match_slack=5)
    assert plan["W"][0] == 1


def test_queue_order_drives_expected_start():
    rows = [walk_in("A", 15), walk_in("B", 10, score=50)]
    plan, _, _ = plan_queue(rows, [1], NOW)
    assert plan["B"][1] == NOW and plan["A"][1] == NOW + timedelta(minutes=45)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("passed", name)
