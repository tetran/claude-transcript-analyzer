"""tests/test_subagent_agent_id_pairing.py — agent id による start / stop の対応付け (Issue #137)。

`subagent_id` を持つ event だけが対象。持たない旧 event の挙動は
test_subagent_metrics.py / test_subagent_quality.py が pin する。
"""
from datetime import datetime, timedelta, timezone

import pytest

import analyzer.subagent as subagent
from dashboard.aggregate import _filter_events_by_period, aggregate_permission_breakdowns
from dashboard.api import build_dashboard_data
from reports.summary import aggregate_subagent_stats

_BASE = datetime(2026, 9, 1, 10, 0, 0, tzinfo=timezone.utc)


def _at(seconds: float) -> str:
    return (_BASE + timedelta(seconds=seconds)).isoformat()


def _event(event_type, seconds, agent_id, name="Explore", session="s", **fields):
    ev = {"event_type": event_type, "subagent_type": name, "session_id": session,
          "project": "p", "timestamp": _at(seconds), **fields}
    return {**ev, "subagent_id": agent_id} if agent_id else ev


def _lifecycle(seconds, agent_id, **kw):
    return _event("subagent_lifecycle_start", seconds, agent_id, **kw)


def _launched(seconds, agent_id, **kw):
    """非同期起動の PostToolUse: 起動直後に届き、実行時間を持たない。"""
    return _event("subagent_start", seconds, agent_id, launch_duration_ms=10, **kw)


def _completed(seconds, agent_id, duration_ms, **kw):
    """同期実行の PostToolUse: 完了後に届き、実行時間を持つ。"""
    return _event("subagent_start", seconds, agent_id, duration_ms=duration_ms, **kw)


def _stop(seconds, agent_id, **kw):
    return _event("subagent_stop", seconds, agent_id, **kw)


def _durations(events, name="Explore"):
    """avg と sample_count から、集計に入った所要時間を確かめる。"""
    m = subagent.aggregate_subagent_metrics(events)[name]
    return m["count"], m["sample_count"], m["avg_duration_ms"]


class TestDuration:
    def test_background_run_is_measured_from_start_to_stop(self):
        events = [_lifecycle(0, "a"), _launched(0.01, "a"), _stop(220, "a")]
        assert _durations(events) == (1, 1, 220_000)

    def test_background_run_without_lifecycle_uses_launch_time(self):
        assert _durations([_launched(0, "a"), _stop(220, "a")]) == (1, 1, 220_000)

    def test_lifecycle_only_run_is_measured(self):
        assert _durations([_lifecycle(0, "a"), _stop(90, "a")]) == (1, 1, 90_000)

    @pytest.mark.parametrize("events", [
        [_launched(0, "a")],
        [_lifecycle(0, "a"), _launched(0.01, "a")],
        [_lifecycle(0, "a")],
    ])
    def test_unfinished_run_has_no_duration(self, events):
        assert _durations(events) == (1, 0, None)

    def test_unfinished_run_does_not_take_another_agents_stop(self):
        events = [_launched(0, "a"), _launched(10, "b"), _stop(100, "b")]
        assert _durations(events) == (2, 1, 90_000)

    def test_overlapping_runs_are_paired_by_id_not_by_order(self):
        events = [_launched(0, "a"), _launched(10, "b"), _stop(20, "b"), _stop(300, "a")]
        m = subagent.aggregate_subagent_metrics(events)["Explore"]
        assert (m["count"], m["sample_count"]) == (2, 2)
        assert m["avg_duration_ms"] == (10_000 + 300_000) / 2

    def test_foreground_run_uses_reported_duration_once(self):
        events = [_lifecycle(0, "a"), _stop(60, "a"), _completed(60.2, "a", 59_500)]
        assert _durations(events) == (1, 1, 59_500)

    def test_foreground_run_without_hooks_uses_reported_duration(self):
        # web-fetch は plugin の hook に SubagentStart / SubagentStop が届かない
        events = [_completed(60, "a", 59_500, name="web-fetch")]
        assert _durations(events, "web-fetch") == (1, 1, 59_500)

    def test_run_continued_after_a_blocked_stop_ends_at_the_last_stop(self):
        # 他の hook が停止を差し止めると、SubagentStart 無しで SubagentStop が再び届く
        events = [_lifecycle(0, "a"), _launched(0.01, "a"), _stop(30, "a"), _stop(300, "a")]
        assert _durations(events) == (1, 1, 300_000)

    def test_input_order_does_not_matter(self):
        events = [_stop(220, "a"), _launched(0.01, "a"), _lifecycle(0, "a")]
        assert _durations(events) == (1, 1, 220_000)

    def test_same_id_in_another_session_is_a_different_run(self):
        events = [_launched(0, "a"), _stop(50, "a", session="other")]
        assert _durations(events) == (1, 0, None)


class TestResumedAgent:
    def test_each_run_is_measured_without_the_idle_time(self):
        events = [_lifecycle(0, "a"), _launched(0.01, "a"), _stop(30, "a"),
                  _lifecycle(1000, "a"), _stop(1010, "a")]
        assert _durations(events) == (2, 2, (30_000 + 10_000) / 2)

    def test_foreground_run_resumed_later(self):
        events = [_lifecycle(0, "a"), _stop(60, "a"), _completed(60.2, "a", 59_500),
                  _lifecycle(1000, "a"), _stop(1010, "a")]
        assert _durations(events) == (2, 2, (59_500 + 10_000) / 2)

    def test_repeated_stops_belong_to_the_run_they_follow(self):
        events = [_lifecycle(0, "a"), _launched(0.01, "a"), _stop(30, "a"), _stop(40, "a"),
                  _lifecycle(1000, "a"), _stop(1010, "a"), _stop(1020, "a")]
        assert _durations(events) == (2, 2, (40_000 + 20_000) / 2)

    def test_resumed_run_still_going_has_no_duration(self):
        events = [_lifecycle(0, "a"), _launched(0.01, "a"), _stop(30, "a"), _lifecycle(1000, "a")]
        assert _durations(events) == (2, 1, 30_000)

    def test_missed_first_start_hook_does_not_merge_the_runs(self):
        events = [_launched(0, "a"), _stop(30, "a"), _lifecycle(1000, "a"), _stop(1010, "a")]
        assert _durations(events) == (2, 2, (30_000 + 10_000) / 2)

    def test_missed_stop_is_not_filled_by_a_later_run(self):
        events = [_lifecycle(0, "a"), _launched(0.01, "a"), _lifecycle(1000, "a"), _stop(1010, "a")]
        assert _durations(events) == (2, 1, 10_000)


class TestEventsWithoutId:
    def test_old_and_new_events_do_not_share_stops(self):
        old = [_event("subagent_start", 0, "", duration_ms=5_000), _stop(5, "old")]
        new = [_launched(100, "a"), _stop(300, "a")]
        assert _durations(old + new) == (2, 2, (5_000 + 200_000) / 2)

    def test_failed_launch_has_no_duration(self):
        failed = _event("subagent_start", 0, "", success=False, launch_duration_ms=5)
        m = subagent.aggregate_subagent_metrics([failed, _launched(10, "a"), _stop(20, "a")])["Explore"]
        assert (m["count"], m["failure_count"], m["sample_count"]) == (2, 1, 1)
        assert m["avg_duration_ms"] == 10_000


class TestInvocationIdentity:
    """同じ agent id の開始と完了は、時間差に関係なく 1 件の invocation になる。"""

    @pytest.mark.parametrize("seconds", [0.5, 1.5, 60, 7200])
    def test_foreground_run_is_one_invocation(self, seconds):
        events = [_lifecycle(0, "a"), _stop(seconds, "a"),
                  _completed(seconds + 0.2, "a", seconds * 1000)]
        assert _durations(events) == (1, 1, seconds * 1000)

    @pytest.mark.parametrize("posted_at", [-3, -0.5, 0.01, 3])
    def test_background_run_is_one_invocation_in_either_hook_order(self, posted_at):
        events = [_lifecycle(0, "a"), _launched(posted_at, "a"), _stop(100, "a")]
        assert _durations(events) == (1, 1, 100_000)

    def test_different_agents_within_the_merge_window_stay_separate(self):
        assert _durations([_lifecycle(0, "a"), _launched(0.1, "b")])[0] == 2

    def test_nested_foreground_runs_of_the_same_type(self):
        events = [_lifecycle(0, "parent"), _lifecycle(10, "child"), _stop(20, "child"),
                  _completed(20.2, "child", 10_000), _stop(30, "parent"),
                  _completed(30.2, "parent", 30_000)]
        assert _durations(events) == (2, 2, 20_000)

    def test_half_with_id_still_merges_with_a_half_without_id_by_time(self):
        # teammate の起動は PostToolUse の tool_response に agentId が無い
        events = [_lifecycle(0, "a"), _event("subagent_start", 0.1, ""), _stop(50, "a")]
        assert _durations(events) == (1, 1, 50_000)

    def test_rejected_launch_does_not_merge_with_another_agents_start(self):
        rejected = _event("subagent_start", 0.1, "", success=False, launch_duration_ms=5)
        m = subagent.aggregate_subagent_metrics([_lifecycle(0, "a"), rejected, _stop(50, "a")])["Explore"]
        assert (m["count"], m["failure_count"], m["sample_count"]) == (2, 1, 1)


_WITHOUT_IDS = {
    "merged": ([_lifecycle(0, ""), _launched(0.5, "")], 1),
    "foreground": ([_lifecycle(0, ""), _stop(60, "old"), _completed(60.2, "", 60_000)], 2),
    "parallel": ([_lifecycle(0, ""), _lifecycle(0.01, ""),
                  _launched(0.02, ""), _launched(0.03, "")], 3),
}


@pytest.mark.parametrize("events,expected", _WITHOUT_IDS.values(), ids=_WITHOUT_IDS.keys())
class TestCountOfEventsWithoutId:
    """旧 event の件数は従来の時間窓のまま変えない。"""

    def test_window_based_count_is_kept(self, events, expected):
        assert _durations(events)[0] == expected

    def test_new_events_do_not_change_it(self, events, expected):
        new = [_lifecycle(0.015, "a"), _stop(40, "a"), _completed(40.1, "a", 40_000)]
        assert _durations(events + new)[0] == expected + 1


_SCENARIOS = {
    "background": [_lifecycle(0, "a"), _launched(0.01, "a"), _stop(220, "a")],
    "foreground": [_lifecycle(0, "a"), _stop(60, "a"), _completed(60.2, "a", 59_500)],
    "parallel": [_lifecycle(0, "a"), _lifecycle(0.01, "b"), _launched(0.02, "a"),
                 _launched(0.03, "b"), _stop(50, "b"), _stop(70, "a")],
    "resumed": [_lifecycle(0, "a"), _launched(0.01, "a"), _stop(30, "a"),
                _lifecycle(1000, "a"), _stop(1010, "a")],
    "repeated stops": [_lifecycle(0, "a"), _launched(0.01, "a"), _stop(30, "a"), _stop(300, "a")],
    "unfinished": [_launched(0, "a"), _lifecycle(5, "b")],
    "mixed with old events": [_lifecycle(0, ""), _completed(60, "", 60_000), _lifecycle(100, "a"),
                              _stop(160, "a"), _completed(160.2, "a", 60_000)],
}
_EXPECTED_COUNTS = {"background": 1, "foreground": 1, "parallel": 2, "resumed": 2, "repeated stops": 1,
                    "unfinished": 2, "mixed with old events": 3}


@pytest.mark.parametrize("name", _SCENARIOS)
def test_every_consumer_reports_the_same_count(name):
    """ranking / headline / daily trend / weekly trend / session / reports の件数一致。"""
    events, count = _SCENARIOS[name], _EXPECTED_COUNTS[name]
    assert subagent.aggregate_subagent_metrics(events)["Explore"]["count"] == count
    assert len(subagent.usage_invocation_events(events)) == count
    assert len(subagent.usage_invocation_intervals(events)) == count
    assert sum(w["count"] for w in subagent.aggregate_subagent_failure_trend(events)) == count
    assert subagent.session_subagent_counts(events) == {"s": count}
    assert aggregate_subagent_stats(events)["Explore"]["count"] == count

    now = _BASE + timedelta(days=1)
    for period in ("all", "7d"):
        data = build_dashboard_data(events, period=period, now=now)
        assert [r["count"] for r in data["subagent_ranking"]] == [count]
        assert data["total_events"] == count
        assert sum(d["count"] for d in data["daily_trend"]) == count
        assert sum(p["count"] for p in data["project_breakdown"]) == count


def test_parallel_launches_keep_both_durations():
    m = subagent.aggregate_subagent_metrics(_SCENARIOS["parallel"])["Explore"]
    assert m["sample_count"] == 2
    assert m["avg_duration_ms"] == pytest.approx((70_000 + 49_990) / 2)


class TestInterval:
    def _permission(self, seconds):
        return {"event_type": "notification", "notification_type": "permission_prompt",
                "session_id": "s", "project": "p", "timestamp": _at(seconds)}

    def _spans(self, events):
        base = _BASE.timestamp()
        return sorted((round(s - base, 3), round(e - base, 3))
                      for s, e, _ in subagent.usage_invocation_intervals(events))

    def test_background_run_spans_until_stop(self):
        assert self._spans(_SCENARIOS["background"]) == [(0, 220)]

    def test_foreground_run_ends_at_post_tool_use(self):
        assert self._spans([_completed(60, "a", 59_500)]) == [(0.5, 60)]

    def test_unfinished_run_is_a_point(self):
        assert self._spans([_launched(5, "a")]) == [(5, 5)]

    def test_permission_during_background_run_is_attributed(self):
        events = _SCENARIOS["background"] + [self._permission(100)]
        assert [r["subagent_type"] for r in aggregate_permission_breakdowns(events)["subagent"]] == ["Explore"]

    def test_permission_long_after_resume_gap_is_not_attributed(self):
        events = _SCENARIOS["resumed"] + [self._permission(500)]
        assert aggregate_permission_breakdowns(events)["subagent"] == []


def test_period_filter_keeps_a_run_that_crosses_the_cutoff():
    day = 86_400
    events = [_lifecycle(0, "a"), _launched(0.01, "a"), _stop(200, "a")]
    now = _BASE + timedelta(seconds=7 * day + 100)  # cutoff は start と stop の間
    assert _filter_events_by_period(events, "7d", now=now) == events


def test_period_filter_keeps_only_the_recent_run_of_a_resumed_agent():
    day = 86_400
    first = [_lifecycle(0, "a"), _launched(0.01, "a"), _stop(30, "a")]
    second = [_lifecycle(3 * day, "a"), _stop(3 * day + 10, "a")]
    now = _BASE + timedelta(days=8)
    kept = _filter_events_by_period(first + second, "7d", now=now)
    assert kept == second
    assert _durations(kept) == (1, 1, 10_000)


def test_period_filter_counts_a_foreground_run_that_crosses_the_cutoff_once():
    day = 86_400
    events = [_lifecycle(0, "a"), _stop(200, "a"), _completed(200.2, "a", 200_000)]
    now = _BASE + timedelta(seconds=7 * day + 100)
    kept = _filter_events_by_period(events, "7d", now=now)
    assert kept == events
    assert _durations(kept) == (1, 1, 200_000)
