"""Tests for learned haircut times and the weight check in logic.py. Run with:  python -m pytest tests"""

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from logic import agreement, apply_pace, make_pair, usable_paces, who_goes_first  # noqa: E402


def test_only_trusted_paces_are_used():
    rows = [{"barber_id": 1, "pace": 1.2, "haircuts": 30}, {"barber_id": 2, "pace": 1.1, "haircuts": 4},
            {"barber_id": 3, "pace": 2.5, "haircuts": 50}]
    assert usable_paces(rows) == {1: 1.2}


def test_pace_stretches_only_that_barbers_customers():
    snap = [{"barber_id": 1, "duration_minutes": 45}, {"barber_id": None, "duration_minutes": 45},
            {"barber_id": 2, "duration_minutes": 60}]
    apply_pace(snap, {1: 1.2})
    assert [r["duration_minutes"] for r in snap] == [54, 45, 60]
    assert snap[0]["planned_minutes"] == 45


def test_who_goes_first_follows_the_head_start():
    # 50 points = 10 minutes head start, so 10 min + 50 points beats 18 min with no needs
    assert who_goes_first({"waited": 10, "score": 50}, {"waited": 18, "score": 0}) == "a"
    assert who_goes_first({"waited": 10, "score": 0}, {"waited": 18, "score": 0}) == "b"
    assert who_goes_first({"waited": 10, "score": 50}, {"waited": 20, "score": 0}) == "same"


def test_pairs_and_agreement():
    factors = [{"code": "mobility", "staff_label": "Mobility", "weight": 20},
               {"code": "hearing", "staff_label": "Hearing", "weight": 5}]
    a, b = make_pair(random.Random(1), factors)
    assert a["needs"] or b["needs"]
    checks = [{"choice": "a", "system_choice": "a", "person_a": a, "person_b": b},
              {"choice": "b", "system_choice": "a", "person_a": {"labels": ["Mobility"]}, "person_b": {"labels": []}}]
    share, disagreed = agreement(checks)
    assert share == 0.5 and disagreed == {"Mobility": 1, "No needs": 1}
