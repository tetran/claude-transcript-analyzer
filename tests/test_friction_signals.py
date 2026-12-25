"""tests/test_friction_signals.py — Issue #61 friction signals (compact density) のテスト。

compact_start を session 単位で集計し、回数の histogram (0/1/2/3+) と
worst session top 10 を返す。
"""
# pylint: disable=line-too-long
import importlib.util
import os
from pathlib import Path

_DASHBOARD_PATH = Path(__file__).parent.parent / "dashboard" / "server.py"


def load_dashboard_module(usage_jsonl: Path, alerts_jsonl: Path | None = None):
    """USAGE_JSONL をパッチした状態で dashboard モジュールを読み込む (test_dashboard.py 流)。"""
    os.environ["USAGE_JSONL"] = str(usage_jsonl)
    if alerts_jsonl is not None:
        os.environ["HEALTH_ALERTS_JSONL"] = str(alerts_jsonl)
    try:
        spec = importlib.util.spec_from_file_location("dashboard_server_friction", _DASHBOARD_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        del os.environ["USAGE_JSONL"]
        if alerts_jsonl is not None:
            del os.environ["HEALTH_ALERTS_JSONL"]
    return mod


# ---- event factory helpers -------------------------------------------------

def _session_start(session, ts, project="p"):
    return {
        "event_type": "session_start",
        "source": "startup",
        "model": "claude-opus-4-7",
        "project": project,
        "session_id": session,
        "timestamp": ts,
    }


def _compact_start(session, ts, trigger="auto", project="p"):
    return {
        "event_type": "compact_start",
        "trigger": trigger,
        "project": project,
        "session_id": session,
        "timestamp": ts,
    }


# ============================================================
#  TestCompactDensity — A3
# ============================================================

class TestCompactDensity:
    def test_empty_events_returns_zero_buckets(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "n.jsonl")
        result = mod.aggregate_compact_density([])
        assert result["histogram"] == {"0": 0, "1": 0, "2": 0, "3+": 0}
        assert result["worst_sessions"] == []

    def test_session_with_zero_compacts_in_bucket_zero(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "n.jsonl")
        events = [_session_start("s", "2026-01-01T00:00:00+00:00")]
        result = mod.aggregate_compact_density(events)
        assert result["histogram"]["0"] == 1

    def test_session_with_one_compact_in_bucket_one(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "n.jsonl")
        events = [
            _session_start("s", "2026-01-01T00:00:00+00:00"),
            _compact_start("s", "2026-01-01T00:30:00+00:00"),
        ]
        result = mod.aggregate_compact_density(events)
        assert result["histogram"]["1"] == 1
        assert result["histogram"]["0"] == 0

    def test_session_with_two_compacts_in_bucket_two(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "n.jsonl")
        events = [
            _session_start("s", "2026-01-01T00:00:00+00:00"),
            _compact_start("s", "2026-01-01T00:30:00+00:00"),
            _compact_start("s", "2026-01-01T01:00:00+00:00"),
        ]
        result = mod.aggregate_compact_density(events)
        assert result["histogram"]["2"] == 1

    def test_session_with_three_compacts_in_bucket_3plus(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "n.jsonl")
        events = [
            _session_start("s", "2026-01-01T00:00:00+00:00"),
            _compact_start("s", "2026-01-01T00:30:00+00:00"),
            _compact_start("s", "2026-01-01T01:00:00+00:00"),
            _compact_start("s", "2026-01-01T01:30:00+00:00"),
        ]
        result = mod.aggregate_compact_density(events)
        assert result["histogram"]["3+"] == 1

    def test_session_with_five_compacts_in_bucket_3plus(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "n.jsonl")
        events = [_session_start("s", "2026-01-01T00:00:00+00:00")]
        for i in range(5):
            events.append(_compact_start("s", f"2026-01-01T0{i}:00:00+00:00"))
        result = mod.aggregate_compact_density(events)
        # 3 / 4 / 5 すべて "3+"
        assert result["histogram"]["3+"] == 1

    def test_orphan_session_excluded_from_histogram(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "n.jsonl")
        # compact_start のみで session_start が無い → histogram に含まれない
        events = [_compact_start("orphan", "2026-01-01T00:30:00+00:00")]
        result = mod.aggregate_compact_density(events)
        for v in result["histogram"].values():
            assert v == 0

    def test_orphan_session_included_in_worst_sessions(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "n.jsonl")
        # session_start 無しでも worst_sessions には乗る
        events = [
            _compact_start("orphan", "2026-01-01T00:30:00+00:00"),
            _compact_start("orphan", "2026-01-01T01:00:00+00:00"),
        ]
        result = mod.aggregate_compact_density(events)
        assert any(w["session_id"] == "orphan" and w["count"] == 2 for w in result["worst_sessions"])

    def test_worst_sessions_sorted_count_desc_sid_asc(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "n.jsonl")
        events = [
            _session_start("a", "2026-01-01T00:00:00+00:00"),
            _session_start("b", "2026-01-01T00:00:00+00:00"),
            _session_start("c", "2026-01-01T00:00:00+00:00"),
            _compact_start("c", "2026-01-01T00:30:00+00:00"),
            _compact_start("c", "2026-01-01T00:31:00+00:00"),
            _compact_start("a", "2026-01-01T00:30:00+00:00"),
            _compact_start("a", "2026-01-01T00:31:00+00:00"),
            _compact_start("b", "2026-01-01T00:30:00+00:00"),
        ]
        result = mod.aggregate_compact_density(events)
        # count 降順: a=2, c=2, b=1。同点 (a, c) は session_id 昇順
        ws = result["worst_sessions"]
        assert ws[0]["session_id"] == "a" and ws[0]["count"] == 2
        assert ws[1]["session_id"] == "c" and ws[1]["count"] == 2
        assert ws[2]["session_id"] == "b" and ws[2]["count"] == 1

    def test_worst_sessions_top_n_cap(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "n.jsonl")
        events = []
        for i in range(11):
            events.append(_session_start(f"s{i:02d}", "2026-01-01T00:00:00+00:00"))
            events.append(_compact_start(f"s{i:02d}", "2026-01-01T00:30:00+00:00"))
        result = mod.aggregate_compact_density(events)
        assert len(result["worst_sessions"]) == 10

    def test_worst_session_uses_last_seen_project(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "n.jsonl")
        events = [
            _session_start("s", "2026-01-01T00:00:00+00:00", project="A"),
            _compact_start("s", "2026-01-01T00:30:00+00:00", project="A"),
            _compact_start("s", "2026-01-01T01:00:00+00:00", project="B"),
        ]
        result = mod.aggregate_compact_density(events)
        assert result["worst_sessions"][0]["project"] == "B"

    def test_histogram_keys_are_strings(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "n.jsonl")
        result = mod.aggregate_compact_density([])
        for k in result["histogram"]:
            assert isinstance(k, str)
        assert set(result["histogram"].keys()) == {"0", "1", "2", "3+"}

    def test_histogram_keys_always_present(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "n.jsonl")
        # 観測 0 でも 4 キーすべて 0 で出力
        result = mod.aggregate_compact_density([])
        assert result["histogram"] == {"0": 0, "1": 0, "2": 0, "3+": 0}


# ============================================================
#  TestBuildDashboardDataIncludesFrictionFields — Phase 3
# ============================================================

class TestBuildDashboardDataIncludesFrictionFields:
    def test_compact_density_key_present(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "n.jsonl")
        data = mod.build_dashboard_data([])
        assert "compact_density" in data
        assert data["compact_density"]["histogram"] == {"0": 0, "1": 0, "2": 0, "3+": 0}
        assert data["compact_density"]["worst_sessions"] == []
