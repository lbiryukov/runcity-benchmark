"""What a run spent of the subscription's 5-hour and weekly limits, from the orchestrator's snapshots."""
import json

import pytest

from rcbench import usage as U


def event(five, seven, five_reset=1000, seven_reset=9000):
    return {"rate_limit_event": {"internal_anthropic_catchall": {"rate_limit_info": {"unifiedWindows": {
        "five_hour": {"resetsAt": five_reset, "utilization": five},
        "seven_day": {"resetsAt": seven_reset, "utilization": seven}}}}}}


def test_spend_is_summed_within_sessions_and_a_window_reset_makes_it_a_lower_bound(tmp_path):
    U.record(tmp_path, event(0.34, 0.23), "start")
    U.record(tmp_path, json.dumps(event(0.50, 0.25)))
    U.record(tmp_path, [event(0.0, 0.0), event(0.10, 0.27, five_reset=2000)])   # newest event in a list wins
    U.record(tmp_path, event(0.90, 0.40), "start")      # a later session: the gap before it is not counted
    U.record(tmp_path, event(0.95, 0.41), "end")
    s = U.spent(U.load(tmp_path))
    assert s["five_hour"] == {"spent_pct": 31.0, "resets": 1, "lower_bound": True}
    assert s["seven_day"] == {"spent_pct": 5.0, "resets": 0, "lower_bound": False}
    assert (s["snapshots"], s["segments"], s["now"]) == (5, 2, {"five_hour": 95.0, "seven_day": 41.0})
    assert "5-hour ≥31.0%" in U.describe(tmp_path) and "weekly 5.0%" in U.describe(tmp_path)


def test_input_without_the_windows_is_refused(tmp_path):
    with pytest.raises(ValueError):
        U.record(tmp_path, {"rate_limit_info": {"status": "allowed"}})
    assert U.load(tmp_path) == [] and U.describe(tmp_path) is None
