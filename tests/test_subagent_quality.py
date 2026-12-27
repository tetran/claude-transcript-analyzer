"""tests/test_subagent_quality.py — subagent_id で対応付けられない stop / start の集計テスト。

件数が合わないときに、余った stop や別の週の stop を invocation に取り違えないことを検証する。
agent id による対応付けは test_subagent_agent_id_pairing.py が pin する。
"""
import analyzer.subagent as subagent_metrics


def _start(name, session, ts, success=True, duration_ms=None):
    ev = {
        "event_type": "subagent_start",
        "subagent_type": name,
        "project": "p",
        "session_id": session,
        "timestamp": ts,
        "success": success,
    }
    return ev if duration_ms is None else {**ev, "duration_ms": duration_ms}


def _stop(name, session, ts, success=True, duration_ms=None, subagent_id=""):
    """subagent_id が空の stop は (session_id, subagent_id) の dedup を受けない (Issue #100)。

    空は record_subagent.py が agent_id 不在時に入れる値と同じ。
    """
    ev = {
        "event_type": "subagent_stop",
        "subagent_type": name,
        "subagent_id": subagent_id,
        "session_id": session,
        "timestamp": ts,
        "success": success,
    }
    return ev if duration_ms is None else {**ev, "duration_ms": duration_ms}


class TestMetricsValues:
    def test_count_failure_and_average(self):
        events = [
            _start("Explore", "s", "2026-04-21T00:00:00+00:00", success=True, duration_ms=1000),
            _stop("Explore", "s", "2026-04-21T00:00:01+00:00", success=True, duration_ms=1000),
            _start("Explore", "s", "2026-04-22T00:00:00+00:00", success=False, duration_ms=2000),
            _stop("Explore", "s", "2026-04-22T00:00:01+00:00", success=False, duration_ms=2000),
        ]
        assert subagent_metrics.aggregate_subagent_metrics(events) == {
            "Explore": {"count": 2, "failure_count": 1, "failure_rate": 0.5, "avg_duration_ms": 1500.0},
        }


class TestOrphanStops:
    """start より多い stop は、invocation にも所要時間にも失敗数にも加えない。

    Issue #100 の dedup で 1 件にまとまらないよう、stop ごとに別の agent id を使う。
    """

    def test_duration_of_orphan_stop_is_not_averaged(self):
        events = [
            _start("Explore", "s", "2026-04-22T10:00:00+00:00", duration_ms=1000),
            _stop("Explore", "s", "2026-04-22T10:00:01+00:00", duration_ms=1000, subagent_id="orphan-paired"),
            _stop("Explore", "s", "2026-04-22T11:00:00+00:00", duration_ms=5000, subagent_id="orphan-extra"),
        ]
        m = subagent_metrics.aggregate_subagent_metrics(events)["Explore"]
        assert (m["count"], m["avg_duration_ms"]) == (1, 1000.0)

    def test_failure_of_orphan_stop_is_not_counted(self):
        events = [
            _start("Explore", "s", "2026-04-22T10:00:00+00:00", success=False),
            _stop("Explore", "s", "2026-04-22T10:00:01+00:00", success=False, subagent_id="orphan-1"),
            _stop("Explore", "s", "2026-04-22T11:00:00+00:00", success=False, subagent_id="orphan-2"),
        ]
        m = subagent_metrics.aggregate_subagent_metrics(events)["Explore"]
        assert (m["count"], m["failure_count"]) == (1, 1)


def test_orphan_start_does_not_misattribute_failure_to_earlier_week():
    """stop の無い start が、後の週の失敗した stop を取らない。

    type ごとの合計はどちらに対応付けても同じになるため、対応付けの結果を直接検証する。
    """
    earlier = _start("Explore", "s", "2026-04-22T10:00:00+00:00")
    later = _start("Explore", "s", "2026-04-29T10:00:00+00:00")
    failed_stop = _stop("Explore", "s", "2026-04-29T10:00:30+00:00", success=False)
    invocations = [{"start": earlier}, {"start": later}]
    assert subagent_metrics._pair_invocations_with_stops(invocations, [failed_stop]) == [
        ({"start": earlier}, None),
        ({"start": later}, failed_stop),
    ]
