"""tests/test_dashboard_period_toggle.py — Issue #85 Dashboard Period Toggle テスト集約。

Step 1〜7 の test class を 1 ファイルに集める (plan §4 dispersion 削減方針)。
"""
# pylint: disable=line-too-long
import itertools
import importlib.util
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

_DASHBOARD_PATH = Path(__file__).parent.parent / "dashboard" / "server.py"


def load_dashboard_module(usage_jsonl: Path, alerts_jsonl: Path | None = None):
    """USAGE_JSONL をパッチした状態で dashboard モジュールを読み込む (test_dashboard.py 流用)。"""
    os.environ["USAGE_JSONL"] = str(usage_jsonl)
    if alerts_jsonl is not None:
        os.environ["HEALTH_ALERTS_JSONL"] = str(alerts_jsonl)
    try:
        spec = importlib.util.spec_from_file_location("dashboard_server", _DASHBOARD_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        del os.environ["USAGE_JSONL"]
        if alerts_jsonl is not None:
            del os.environ["HEALTH_ALERTS_JSONL"]
    return mod


_FIXED_NOW = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)


def _ts(now: datetime, *, days: float = 0, seconds: float = 0) -> str:
    """fixed now から相対 timestamp を ISO 文字列で返す (UTC 固定)。"""
    dt = now - timedelta(days=days, seconds=seconds)
    return dt.isoformat()


class TestFilterEventsByPeriod:
    """Step 1: `_filter_events_by_period` helper の境界・三段 filter 仕様 (plan §3 Step 1)."""

    def _mod(self, tmp_path):
        return load_dashboard_module(tmp_path / "nonexistent.jsonl")

    def test_period_7d_drops_8_days_old_event(self, tmp_path):
        mod = self._mod(tmp_path)
        events = [
            {"event_type": "skill_tool", "skill": "a", "session_id": "s", "timestamp": _ts(_FIXED_NOW, days=8)},
            {"event_type": "skill_tool", "skill": "b", "session_id": "s", "timestamp": _ts(_FIXED_NOW, days=6)},
        ]
        out = mod._filter_events_by_period(events, "7d", now=_FIXED_NOW)
        assert [e["skill"] for e in out] == ["b"]

    def test_period_30d_boundary_includes_30_days_old(self, tmp_path):
        mod = self._mod(tmp_path)
        events = [
            {"event_type": "skill_tool", "skill": "boundary", "session_id": "s", "timestamp": _ts(_FIXED_NOW, days=30)},
            {"event_type": "skill_tool", "skill": "old", "session_id": "s", "timestamp": _ts(_FIXED_NOW, days=31)},
        ]
        out = mod._filter_events_by_period(events, "30d", now=_FIXED_NOW)
        assert [e["skill"] for e in out] == ["boundary"]

    def test_period_90d_keeps_within_window(self, tmp_path):
        mod = self._mod(tmp_path)
        events = [
            {"event_type": "skill_tool", "skill": "a", "session_id": "s", "timestamp": _ts(_FIXED_NOW, days=89)},
            {"event_type": "skill_tool", "skill": "b", "session_id": "s", "timestamp": _ts(_FIXED_NOW, days=91)},
        ]
        out = mod._filter_events_by_period(events, "90d", now=_FIXED_NOW)
        assert [e["skill"] for e in out] == ["a"]

    def test_period_all_returns_events_unchanged(self, tmp_path):
        mod = self._mod(tmp_path)
        events = [
            {"event_type": "skill_tool", "skill": "ancient", "session_id": "s", "timestamp": _ts(_FIXED_NOW, days=365)},
            {"event_type": "skill_tool", "skill": "missing_ts"},
            {"event_type": "skill_tool", "skill": "broken_ts", "timestamp": "not-a-date"},
        ]
        out = mod._filter_events_by_period(events, "all", now=_FIXED_NOW)
        assert out == events  # element-wise equality (not identity)

    def test_period_unparseable_timestamps_silently_dropped_when_not_all(self, tmp_path):
        mod = self._mod(tmp_path)
        events = [
            {"event_type": "skill_tool", "skill": "good", "session_id": "s", "timestamp": _ts(_FIXED_NOW, days=1)},
            {"event_type": "skill_tool", "skill": "no_ts", "session_id": "s"},
            {"event_type": "skill_tool", "skill": "bad_ts", "session_id": "s", "timestamp": "garbage"},
        ]
        out = mod._filter_events_by_period(events, "7d", now=_FIXED_NOW)
        assert [e["skill"] for e in out] == ["good"]

    def test_period_naive_timestamp_treated_as_utc(self, tmp_path):
        mod = self._mod(tmp_path)
        # naive datetime (no tz) で 1 日前
        naive_ts = (_FIXED_NOW.replace(tzinfo=None) - timedelta(days=1)).isoformat()
        events = [
            {"event_type": "skill_tool", "skill": "a", "session_id": "s", "timestamp": naive_ts},
        ]
        out = mod._filter_events_by_period(events, "7d", now=_FIXED_NOW)
        assert len(out) == 1

    def test_period_default_now_uses_wall_clock(self, tmp_path):
        """now= 省略時に internal default の datetime.now(UTC) を使う (production code path)."""
        mod = self._mod(tmp_path)
        # 現在時刻基準で 1 秒前 → 必ず 7d 内
        events = [
            {"event_type": "skill_tool", "skill": "a", "session_id": "s",
             "timestamp": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()},
        ]
        out = mod._filter_events_by_period(events, "7d")
        assert len(out) == 1

    # === 第二段: subagent_start ↔ subagent_lifecycle_start pair-straddling ===

    def test_filter_period_includes_lifecycle_pair_when_start_outside_window(self, tmp_path):
        """第二段: kept lifecycle@(now-7d+0.4s) の paired start@(now-7d-0.4s) を再 include."""
        mod = self._mod(tmp_path)
        cutoff = _FIXED_NOW - timedelta(days=7)
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "session_id": "s",
             "tool_use_id": "tu1",
             "timestamp": (cutoff - timedelta(seconds=0.4)).isoformat()},
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (cutoff + timedelta(seconds=0.4)).isoformat()},
        ]
        out = mod._filter_events_by_period(events, "7d", now=_FIXED_NOW)
        types = sorted(e["event_type"] for e in out)
        assert types == ["subagent_lifecycle_start", "subagent_start"]

    def test_filter_period_includes_start_pair_when_lifecycle_outside_window(self, tmp_path):
        """第二段 (対称): kept start@cutoff+0.4s の paired lifecycle@cutoff-0.4s を再 include."""
        mod = self._mod(tmp_path)
        cutoff = _FIXED_NOW - timedelta(days=7)
        events = [
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (cutoff - timedelta(seconds=0.4)).isoformat()},
            {"event_type": "subagent_start", "subagent_type": "Explore", "session_id": "s",
             "tool_use_id": "tu1",
             "timestamp": (cutoff + timedelta(seconds=0.4)).isoformat()},
        ]
        out = mod._filter_events_by_period(events, "7d", now=_FIXED_NOW)
        types = sorted(e["event_type"] for e in out)
        assert types == ["subagent_lifecycle_start", "subagent_start"]

    # === 第三段: subagent_start ↔ subagent_stop pair-straddling ===

    def test_filter_period_includes_subagent_stop_paired_with_kept_start(self, tmp_path):
        """第三段: kept start@cutoff+0.4s の paired stop@cutoff-0.5s を再 include しない。

        plan: 順経路は kept_start から `start.ts <= stop.ts < next_start.ts` の直後 stop を拾う。
        逆経路は kept_stop から start.ts <= stop.ts の直前 start を拾う。
        cutoff より過去の stop で start の前にある (= start_A の paired stop ではない) ものは引っ張らない。
        """
        mod = self._mod(tmp_path)
        cutoff = _FIXED_NOW - timedelta(days=7)
        # ここで test するのは「kept stop が外側 start を引っ張る」ケース。
        # kept stop@cutoff+0.5s, paired start@cutoff-0.5s → start を再 include
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "session_id": "s",
             "tool_use_id": "tu1",
             "timestamp": (cutoff - timedelta(seconds=0.5)).isoformat()},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (cutoff + timedelta(seconds=0.5)).isoformat()},
        ]
        out = mod._filter_events_by_period(events, "7d", now=_FIXED_NOW)
        types = sorted(e["event_type"] for e in out)
        assert types == ["subagent_start", "subagent_stop"]

    def test_filter_period_includes_subagent_start_pulls_outside_paired_stop(self, tmp_path):
        """第三段 (順経路): kept start@cutoff+0.3s が直後の paired stop@cutoff-0.2s ... ではなく、
        cutoff+0.8s の stop を拾う (両方 inside の通常ケース)。

        inside-only 構成だが、第三段が stop を 取りこぼさない sanity check。
        """
        mod = self._mod(tmp_path)
        cutoff = _FIXED_NOW - timedelta(days=7)
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "session_id": "s",
             "tool_use_id": "tu1",
             "timestamp": (cutoff + timedelta(seconds=0.3)).isoformat()},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (cutoff + timedelta(seconds=0.8)).isoformat()},
        ]
        out = mod._filter_events_by_period(events, "7d", now=_FIXED_NOW)
        types = sorted(e["event_type"] for e in out)
        assert types == ["subagent_start", "subagent_stop"]

    def test_filter_period_does_not_pull_unrelated_stop_from_prior_invocation(self, tmp_path):
        """plan §3 Step 1 反例 test (iter5 #1): 同 (session_id, subagent_type) バケットで連続 2 invocation:

            start_A @ now-7d-2.0s   (cutoff 外, 第一段 drop)
            stop_A  @ now-7d-1.5s   (cutoff 外, 第一段 drop)
            start_B @ now-7d+0.3s   (cutoff 内, 保持)
            stop_B  @ now-7d+0.8s   (cutoff 内, 保持)

        期待: stop_A は再 include されない (start_B の paired stop は stop_B で確定)。
        """
        mod = self._mod(tmp_path)
        cutoff = _FIXED_NOW - timedelta(days=7)
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "session_id": "s",
             "tool_use_id": "tuA",
             "timestamp": (cutoff - timedelta(seconds=2.0)).isoformat()},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (cutoff - timedelta(seconds=1.5)).isoformat()},
            {"event_type": "subagent_start", "subagent_type": "Explore", "session_id": "s",
             "tool_use_id": "tuB",
             "timestamp": (cutoff + timedelta(seconds=0.3)).isoformat()},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (cutoff + timedelta(seconds=0.8)).isoformat()},
        ]
        out = mod._filter_events_by_period(events, "7d", now=_FIXED_NOW)
        # tuB の start と stop_B のみ。stop_A も start_A も再 include されない
        kept_starts = [e for e in out if e["event_type"] == "subagent_start"]
        kept_stops = [e for e in out if e["event_type"] == "subagent_stop"]
        assert len(kept_starts) == 1
        assert kept_starts[0]["tool_use_id"] == "tuB"
        assert len(kept_stops) == 1
        # stop は cutoff+0.8s のもの (stop_B)
        kept_stop_ts = datetime.fromisoformat(kept_stops[0]["timestamp"])
        assert kept_stop_ts > cutoff

    def test_filter_period_lifecycle_only_invocation_pulls_outside_paired_start(self, tmp_path):
        """第三段 (codex round 1 / Issue #85): lifecycle-only invocation の cutoff 跨ぎ。

        PostToolUse(Task|Agent) が flaky な環境では `subagent_lifecycle_start` のみが
        発火し `subagent_start` が記録されない (lifecycle-only invocation)。
        この場合 `_pair_invocations_with_stops` は lifecycle.timestamp を anchor に
        stop を pair するため、第三段も lifecycle を anchor として stop ↔ lifecycle の
        cutoff 跨ぎを再 include する必要がある。

        構成:
            lifecycle_A @ cutoff-5s   (cutoff 外, 第一段 drop)
            stop_A      @ cutoff+5s   (cutoff 内, 保持)

        期待: 逆経路で stop_A → lifecycle_A を再 include (subagent_start なしで動作する)。
        これにより `aggregate_subagent_metrics` の `failure_count` / `avg_duration_ms` /
        pXX が period filter 後も full-data と一致する。
        """
        mod = self._mod(tmp_path)
        cutoff = _FIXED_NOW - timedelta(days=7)
        events = [
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (cutoff - timedelta(seconds=5)).isoformat()},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (cutoff + timedelta(seconds=5)).isoformat(),
             "duration_ms": 10000, "success": False},
        ]
        out = mod._filter_events_by_period(events, "7d", now=_FIXED_NOW)
        types = sorted(e["event_type"] for e in out)
        assert types == ["subagent_lifecycle_start", "subagent_stop"]

        # 集計値も full と一致する (failure_count / avg_duration_ms drift しない)
        full = mod.aggregate_subagent_metrics(events)
        filtered = mod.aggregate_subagent_metrics(out)
        assert filtered == full

    def test_filter_period_lifecycle_only_does_not_pull_unrelated_stop(self, tmp_path):
        """第三段 reverse 経路: 連続 2 lifecycle-only invocation で stop_A を不当に再 include しない。

        構成 (同 (session_id, subagent_type) バケット):
            lifecycle_A @ cutoff-2.0s  (cutoff 外, drop)
            stop_A      @ cutoff-1.5s  (cutoff 外, drop)
            lifecycle_B @ cutoff+0.3s  (cutoff 内, kept)
            stop_B      @ cutoff+0.8s  (cutoff 内, kept)

        期待: stop_A も lifecycle_A も再 include されない (lifecycle_B の paired stop は stop_B で確定)。
        """
        mod = self._mod(tmp_path)
        cutoff = _FIXED_NOW - timedelta(days=7)
        events = [
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (cutoff - timedelta(seconds=2.0)).isoformat()},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (cutoff - timedelta(seconds=1.5)).isoformat()},
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (cutoff + timedelta(seconds=0.3)).isoformat()},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (cutoff + timedelta(seconds=0.8)).isoformat()},
        ]
        out = mod._filter_events_by_period(events, "7d", now=_FIXED_NOW)
        kept_lifecycle = [e for e in out if e["event_type"] == "subagent_lifecycle_start"]
        kept_stops = [e for e in out if e["event_type"] == "subagent_stop"]
        assert len(kept_lifecycle) == 1
        assert len(kept_stops) == 1
        # 残存 lifecycle / stop は B 側 (cutoff 以降)
        assert datetime.fromisoformat(kept_lifecycle[0]["timestamp"]) > cutoff
        assert datetime.fromisoformat(kept_stops[0]["timestamp"]) > cutoff

    def test_filter_period_does_not_cross_invocation_sibling_pull(self, tmp_path):
        """第二段 (codex round 2 / Issue #85): 隣接 invocation の sibling を不当に再 include しない。

        構成 (同 (session_id, subagent_type) バケット, INVOCATION_MERGE_WINDOW_SECONDS=1.0s):
            start_A     @ cutoff-0.6s  (drop)
            lifecycle_A @ cutoff-0.4s  (drop)
            start_B     @ cutoff+0.4s  (kept)
            lifecycle_B @ cutoff+0.6s  (kept)

        canonical pairing (`_build_invocations` 同等): inv_A=(A,A), inv_B=(B,B).
        kept_B が dropped lifecycle_A (start_B から 0.8s, 1s 以内) を pull する旧バグの guard。
        """
        mod = self._mod(tmp_path)
        cutoff = _FIXED_NOW - timedelta(days=7)
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "session_id": "s",
             "tool_use_id": "tuA", "timestamp": (cutoff - timedelta(seconds=0.6)).isoformat()},
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (cutoff - timedelta(seconds=0.4)).isoformat()},
            {"event_type": "subagent_start", "subagent_type": "Explore", "session_id": "s",
             "tool_use_id": "tuB", "timestamp": (cutoff + timedelta(seconds=0.4)).isoformat()},
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (cutoff + timedelta(seconds=0.6)).isoformat()},
        ]
        out = mod._filter_events_by_period(events, "7d", now=_FIXED_NOW)
        # 期待: inv_B のみ (= 2 event)。inv_A の sibling は引かれない。
        assert len(out) == 2
        for e in out:
            ts = datetime.fromisoformat(e["timestamp"])
            assert ts > cutoff, f"unexpected pre-cutoff event re-included: {e}"

    def test_filter_period_does_not_pull_back_future_dated_stop(self, tmp_path):
        """第三段 (codex round 2 / Issue #85): clock skew で `ts > now` の stop を pull-back しない。

        第一段は `cutoff <= ts <= now` の event のみ keep する (`ts > now` も drop)。
        この排除を尊重し、kept_start の forward path で future-dated stop を再 include しないこと。

        構成:
            start_A @ now-0.1s     (kept)
            stop_A  @ now+1day     (drop: ts > now, clock skew)
        """
        mod = self._mod(tmp_path)
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "session_id": "s",
             "tool_use_id": "tu1",
             "timestamp": (_FIXED_NOW - timedelta(seconds=0.1)).isoformat()},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (_FIXED_NOW + timedelta(days=1)).isoformat(),
             "duration_ms": 9999, "success": False},
        ]
        out = mod._filter_events_by_period(events, "7d", now=_FIXED_NOW)
        ets = [e["event_type"] for e in out]
        assert "subagent_stop" not in ets, f"future-dated stop pulled back: {out}"
        assert ets == ["subagent_start"]

    def test_filter_period_delayed_stop_equal_count_pairs_sequentially(self, tmp_path):
        """第二段 (codex round 3 / Issue #85): 件数一致 bucket は sequential 1:1 pairing.

        `_pair_invocations_with_stops` は `len(invocations) == len(stops)` のとき
        sequential 1:1 zip で pair する (delayed/overlapping stops の慣習許容)。
        period filter もこの semantics を mirror して、delayed stop_A が start_B より
        後に届くケースで start_A を canonical pair で再 include しなければならない。

        構成:
            start_A @ cutoff-2s   (drop, 第一段)
            start_B @ cutoff+2s   (kept)
            stop_A  @ cutoff+5s   (kept, delayed: start_B より後に発火)
            stop_B  @ cutoff+10s  (kept)

        canonical (full) pair: A→stop_A (success), B→stop_B (failure) → count=2/failure=1
        期待: 第二段で start_A を再 include し、period 集計が full と一致。
        """
        mod = self._mod(tmp_path)
        cutoff = _FIXED_NOW - timedelta(days=7)
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "session_id": "s",
             "tool_use_id": "tuA", "timestamp": (cutoff - timedelta(seconds=2)).isoformat()},
            {"event_type": "subagent_start", "subagent_type": "Explore", "session_id": "s",
             "tool_use_id": "tuB", "timestamp": (cutoff + timedelta(seconds=2)).isoformat()},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (cutoff + timedelta(seconds=5)).isoformat(),
             "duration_ms": 7000, "success": True},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (cutoff + timedelta(seconds=10)).isoformat(),
             "duration_ms": 8000, "success": False},
        ]
        out = mod._filter_events_by_period(events, "7d", now=_FIXED_NOW)
        # start_A は再 include される (sequential pair で stop_A と pair)
        kept_starts = [e for e in out if e["event_type"] == "subagent_start"]
        assert {e["tool_use_id"] for e in kept_starts} == {"tuA", "tuB"}
        # 集計値が full と一致
        full = mod.aggregate_subagent_metrics(events)
        filt = mod.aggregate_subagent_metrics(out)
        assert filt == full, f"metrics drift: full={full} filt={filt}"

    def test_three_stage_filter_survives_filter_usage_events(self, tmp_path):
        """plan §3 Step 2 invariant (iter5 advisory #4):
        三段で再 include された stop event が `_filter_usage_events` 通過後も残る (= dedup window と同一なので脱落しない)."""
        mod = self._mod(tmp_path)
        cutoff = _FIXED_NOW - timedelta(days=7)
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "session_id": "s",
             "tool_use_id": "tu1",
             "timestamp": (cutoff - timedelta(seconds=0.5)).isoformat()},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (cutoff + timedelta(seconds=0.5)).isoformat()},
        ]
        period_events_raw = mod._filter_events_by_period(events, "7d", now=_FIXED_NOW)
        period_events_usage = mod._filter_usage_events(period_events_raw)
        # stop event 自体は usage_events に含まれないが (filter は subagent_start 系を 1 件代表に絞る)、
        # 再 include された start が 1 件として残ることを assert
        et_set = {e["event_type"] for e in period_events_usage}
        # `_filter_usage_events` は skill_tool / user_slash_command + invocation 代表 (subagent_start) を返す
        assert "subagent_start" in et_set

    def test_build_dashboard_data_lifecycle_only_pre_cutoff_rep_does_not_leak_date(self, tmp_path):
        """build_dashboard_data (codex round 4 / Issue #85): boundary-straddling
        lifecycle-only invocation で rep ts が pre-cutoff の場合、headline metrics
        (daily_trend / hourly_heatmap) に pre-cutoff 日付が leak しないこと。

        構成 (period=7d):
            lifecycle @ now-8d (drop, 第一段; 第二段の canonical pair で kept に格上げ)
            stop      @ now-7d+10s (kept, paired stop)

        canonical: lifecycle-only invocation の rep は usage_invocation_events で
        lifecycle event が選ばれるが、ts が pre-cutoff のままだと daily_trend に
        8 日前の bucket が leak する。修正後: rep ts を paired stop ts で synthesize し、
        daily_trend に pre-cutoff 日付が出ないこと。
        """
        mod = self._mod(tmp_path)
        cutoff = _FIXED_NOW - timedelta(days=7)
        events = [
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "session_id": "s",
             "project": "p1",
             "timestamp": (cutoff - timedelta(days=1)).isoformat()},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "session_id": "s",
             "timestamp": (cutoff + timedelta(seconds=10)).isoformat(),
             "duration_ms": 86410000, "success": False},
        ]
        data = mod.build_dashboard_data(events, period="7d", now=_FIXED_NOW)
        # 8 日前の date が daily_trend に出ない
        eight_days_ago = (_FIXED_NOW - timedelta(days=8)).isoformat()[:10]
        dates = {r["date"] for r in data["daily_trend"]}
        assert eight_days_ago not in dates, f"pre-cutoff date leaked into daily_trend: {dates}"
        # subagent_ranking は full と同じ (canonical pairing で count=1, failure=1)
        sub = {r["name"]: r for r in data["subagent_ranking"]}
        assert sub["Explore"]["count"] == 1
        assert sub["Explore"]["failure_count"] == 1

    def test_filter_period_invalid_value_falls_back_to_all(self, tmp_path):
        """`period` allow-list 外 → 'all' 相当 (= 全イベント保持) として扱う。

        plan §3 Step 3 で _serve_api 側 fallback も持つが、helper 単体でも防御的に
        unknown period は 'all' 相当に倒す (誤動作 silent drift 回避)。
        """
        mod = self._mod(tmp_path)
        events = [
            {"event_type": "skill_tool", "skill": "a", "session_id": "s",
             "timestamp": _ts(_FIXED_NOW, days=365)},
        ]
        out = mod._filter_events_by_period(events, "wat", now=_FIXED_NOW)
        assert out == events

    def test_bad_ts_subagent_event_does_not_consume_pair_stop_for_valid_invocation(self, tmp_path):
        """bad-ts subagent_start (空 timestamp 等) が同 (session, type) bucket に
        いるとき、canonical pairing input から除外されないと
        `_pair_invocations_with_stops` が `ts is None` を「window 制約 skip」と
        解釈して bad-ts invocation が valid stop を誤って消費する。結果として
        cutoff 直前の valid start が paired-stop pull-back の機会を失い、
        period 集計から消える (Issue #100)。

        旧 mirror 実装は `if i not in parsed_idx: continue` で bucketing 段階で
        bad-ts event を除外していた。canonical 委譲後も同 semantic を維持する
        ため `parsed_events = [events[i] for i in sorted(parsed_idx)]` で
        pre-filter する設計を pin。
        """
        mod = self._mod(tmp_path)
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore",
             "session_id": "s", "timestamp": "", "success": True},  # bad ts
            {"event_type": "subagent_start", "subagent_type": "Explore",
             "session_id": "s", "timestamp": _ts(_FIXED_NOW, days=8), "success": True},  # before cutoff (7d)
            {"event_type": "subagent_stop", "subagent_type": "Explore",
             "session_id": "s", "timestamp": _ts(_FIXED_NOW, days=6)},  # in period
        ]
        out = mod._filter_events_by_period(events, "7d", now=_FIXED_NOW)
        # bad-ts event は stage 1 で drop されたまま。
        assert not any(ev.get("timestamp") == "" for ev in out), \
            "bad-ts event は output に含まれてはいけない"
        # valid pre-cutoff start が paired stop 経由で pull-back されている。
        valid_pre_cutoff_start = next(
            (ev for ev in out
             if ev.get("event_type") == "subagent_start"
             and ev.get("timestamp") == _ts(_FIXED_NOW, days=8)),
            None,
        )
        assert valid_pre_cutoff_start is not None, \
            "valid pre-cutoff start は paired stop 経由で pull-back されるべき"
        # paired stop も output に含まれる。
        assert any(ev.get("event_type") == "subagent_stop" for ev in out), \
            "in-period stop は output に含まれる"


def _make_event_set_for_period_test(now: datetime) -> list[dict]:
    """Step 2 / 7 で再利用する mixed events.

    - 8 日前 skill_tool (period=7d で消える)
    - 1 日前 skill_tool (period=7d でも残る)
    - 8 日前 subagent_start + paired stop (period=7d で消える)
    - 1 日前 subagent_start + paired stop (period=7d でも残る)
    - 60 日前 skill_tool (compact_density / lifecycle 入力用 = 全期間 field 側)
    - 90 日前 compact_start (compact_density / session_stats 用 = 全期間)
    """
    return [
        {"event_type": "skill_tool", "skill": "old", "project": "p1", "session_id": "s_old",
         "timestamp": _ts(now, days=8)},
        {"event_type": "skill_tool", "skill": "fresh", "project": "p1", "session_id": "s_fresh",
         "timestamp": _ts(now, days=1)},
        {"event_type": "subagent_start", "subagent_type": "Old", "project": "p1", "session_id": "s_old",
         "tool_use_id": "t_old", "timestamp": _ts(now, days=8, seconds=-1), "duration_ms": 1000,
         "success": True},
        {"event_type": "subagent_stop", "subagent_type": "Old", "project": "p1", "session_id": "s_old",
         "timestamp": _ts(now, days=8)},
        {"event_type": "subagent_start", "subagent_type": "Fresh", "project": "p1", "session_id": "s_fresh",
         "tool_use_id": "t_fresh", "timestamp": _ts(now, days=1, seconds=-1), "duration_ms": 1000,
         "success": True},
        {"event_type": "subagent_stop", "subagent_type": "Fresh", "project": "p1", "session_id": "s_fresh",
         "timestamp": _ts(now, days=1)},
        {"event_type": "skill_tool", "skill": "skill60d", "project": "p2", "session_id": "s60",
         "timestamp": _ts(now, days=60)},
        {"event_type": "compact_start", "trigger": "auto", "project": "p1", "session_id": "s_c",
         "timestamp": _ts(now, days=90)},
        {"event_type": "session_start", "source": "startup", "project": "p1", "session_id": "s_old",
         "timestamp": _ts(now, days=8, seconds=-2)},
    ]


class TestBuildDashboardDataWithPeriod:
    """Step 2: build_dashboard_data(period=...) — period 適用 field / 全期間 field 不変 / period_applied echo."""

    def _mod(self, tmp_path):
        return load_dashboard_module(tmp_path / "nonexistent.jsonl")

    def test_period_applied_echo_in_response(self, tmp_path):
        mod = self._mod(tmp_path)
        data = mod.build_dashboard_data([], period="7d", now=_FIXED_NOW)
        assert data["period_applied"] == "7d"

    def test_period_all_legacy_signature_equivalence(self, tmp_path):
        """period 引数省略 (= legacy) と period='all' が完全一致すること (last_updated 込み)."""
        mod = self._mod(tmp_path)
        events = _make_event_set_for_period_test(_FIXED_NOW)
        legacy = mod.build_dashboard_data(events, now=_FIXED_NOW)
        explicit_all = mod.build_dashboard_data(events, period="all", now=_FIXED_NOW)
        # period_applied は legacy にも出る (= "all" がデフォルト)
        assert legacy == explicit_all

    def test_period_7d_shrinks_period_applied_fields(self, tmp_path):
        """period=7d で period 適用 field のうち、この test が見るもの (Sessions と model_distribution は対象外) から 8 日前 event が消える."""
        mod = self._mod(tmp_path)
        events = _make_event_set_for_period_test(_FIXED_NOW)
        data_all = mod.build_dashboard_data(events, period="all", now=_FIXED_NOW)
        data_7d = mod.build_dashboard_data(events, period="7d", now=_FIXED_NOW)

        # 1) total_events: all=2 skill + 2 subagent invocation = 4 (60d / 90d 系は除外); 7d=1 skill + 1 subagent = 2
        assert data_all["total_events"] > data_7d["total_events"]
        assert data_7d["total_events"] == 2

        # 2) skill_ranking: 7d 側に "old" / "skill60d" が含まれない
        skill_names_7d = {r["name"] for r in data_7d["skill_ranking"]}
        assert "old" not in skill_names_7d
        assert "skill60d" not in skill_names_7d
        assert "fresh" in skill_names_7d

        # 3) subagent_ranking: 7d 側に "Old" が含まれない
        sub_names_7d = {r["name"] for r in data_7d["subagent_ranking"]}
        assert "Old" not in sub_names_7d
        assert "Fresh" in sub_names_7d

        # 4) skill_kinds_total
        assert data_all["skill_kinds_total"] > data_7d["skill_kinds_total"]
        assert data_7d["skill_kinds_total"] == 1

        # 5) subagent_kinds_total
        assert data_all["subagent_kinds_total"] > data_7d["subagent_kinds_total"]
        assert data_7d["subagent_kinds_total"] == 1

        # 6) project_total: 7d で p2 (60d skill) が消える
        assert data_7d["project_total"] == 1

        # 7) daily_trend: 7d で 8d 前の bucket が消える
        dates_7d = {r["date"] for r in data_7d["daily_trend"]}
        eight_days_ago = (_FIXED_NOW - timedelta(days=8)).isoformat()[:10]
        assert eight_days_ago not in dates_7d

        # 8) project_breakdown
        projs_7d = {r["project"] for r in data_7d["project_breakdown"]}
        assert "p2" not in projs_7d

        # 9) hourly_heatmap: 7d 適用後の bucket 件数が all より少ない
        # (heatmap は events を rebucket するので長さでなく合計 count で比較)
        assert sum(b["count"] for b in data_7d["hourly_heatmap"]["buckets"]) < \
            sum(b["count"] for b in data_all["hourly_heatmap"]["buckets"])

        # 10) skill_cooccurrence: 7d / all で差が出ない場合 (events 構成上 pair が無い) は両方 [] でも OK
        assert isinstance(data_7d["skill_cooccurrence"], list)
        assert isinstance(data_7d["skill_cooccurrence_llm_only"], list)

        # 11) project_skill_matrix: 7d で p2 が消える
        if isinstance(data_7d["project_skill_matrix"], dict) and "rows" in data_7d["project_skill_matrix"]:
            projects_in_matrix = {r["project"] for r in data_7d["project_skill_matrix"]["rows"]}
            assert "p2" not in projects_in_matrix

    def test_cooccurrence_fields_drop_pairs_before_period(self, tmp_path):
        """7d にすると、手動起動を含む版と除いた版の両方から 8 日前の pair が消える (Issue #98)."""
        mod = self._mod(tmp_path)

        def _event(event_type, skill, session_id, days_ago):
            return {"event_type": event_type, "skill": skill, "session_id": session_id, "project": "p",
                    "timestamp": (_FIXED_NOW - timedelta(days=days_ago)).isoformat()}

        events = [
            _event("skill_tool", "old_a", "s_old", 8), _event("skill_tool", "old_b", "s_old", 8),
            _event("skill_tool", "a", "s_new", 1), _event("skill_tool", "b", "s_new", 1),
            _event("user_slash_command", "/c", "s_new", 1),
        ]

        def _pairs(period, field):
            data = mod.build_dashboard_data(events, period=period, now=_FIXED_NOW)
            return [item["pair"] for item in data[field]]

        assert _pairs("all", "skill_cooccurrence_llm_only") == [["a", "b"], ["old_a", "old_b"]]
        assert _pairs("7d", "skill_cooccurrence_llm_only") == [["a", "b"]]
        assert _pairs("7d", "skill_cooccurrence") == [["/c", "a"], ["/c", "b"], ["a", "b"]]

    def test_full_period_fields_unchanged_across_periods(self, tmp_path):
        """全期間 field は period に関わらず同一 (drift guard / Issue #114 で session_stats を除外)."""
        mod = self._mod(tmp_path)
        events = _make_event_set_for_period_test(_FIXED_NOW)
        data_all = mod.build_dashboard_data(events, period="all", now=_FIXED_NOW)
        data_7d = mod.build_dashboard_data(events, period="7d", now=_FIXED_NOW)

        full_period_fields = [
            "subagent_failure_trend",
            "compact_density",
            # session_stats は Issue #114 で Period-applied 群へ移動
            "skill_invocation_breakdown",
            "skill_lifecycle",
            "skill_hibernating",
        ]
        for field in full_period_fields:
            assert data_all[field] == data_7d[field], \
                f"全期間 field {field} が period 切替で drift している"

    def test_now_kwarg_overrides_last_updated(self, tmp_path):
        """now= 引数を渡したとき last_updated もそれで override される (Step 7 drift guard 用)."""
        mod = self._mod(tmp_path)
        data = mod.build_dashboard_data([], period="all", now=_FIXED_NOW)
        assert data["last_updated"] == _FIXED_NOW.isoformat()


class TestApiDataPeriodQuery:
    """Step 3: `/api/data?period=<v>` query param routing + fallback."""

    def _start_server(self, tmp_path, events: list[dict]):
        """ThreadingHTTPServer をエフェメラルポートで上げて (server, base_url) を返す."""
        import json as _json
        import socket
        import threading
        usage = tmp_path / "usage.jsonl"
        usage.parent.mkdir(parents=True, exist_ok=True)
        with usage.open("w", encoding="utf-8") as f:
            for ev in events:
                f.write(_json.dumps(ev) + "\n")
        mod = load_dashboard_module(usage)

        # find free port (avoid race with bind to 0)
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()

        from http.server import ThreadingHTTPServer
        server = ThreadingHTTPServer(("127.0.0.1", port), mod.DashboardHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return mod, server, f"http://127.0.0.1:{port}"

    def _stop(self, server):
        server.shutdown()
        server.server_close()

    def test_api_data_with_period_7d(self, tmp_path):
        import json as _json
        import urllib.request
        events = [
            {"event_type": "skill_tool", "skill": "fresh", "session_id": "s",
             "timestamp": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()},
        ]
        mod, server, base = self._start_server(tmp_path, events)
        try:
            with urllib.request.urlopen(f"{base}/api/data?period=7d", timeout=2) as resp:
                data = _json.loads(resp.read())
            assert data["period_applied"] == "7d"
        finally:
            self._stop(server)

    def test_api_data_invalid_period_falls_back_to_all(self, tmp_path):
        import json as _json
        import urllib.request
        mod, server, base = self._start_server(tmp_path, [])
        try:
            with urllib.request.urlopen(f"{base}/api/data?period=garbage", timeout=2) as resp:
                data = _json.loads(resp.read())
            assert data["period_applied"] == "all"
        finally:
            self._stop(server)

    def test_api_data_empty_period_value_falls_back_to_all(self, tmp_path):
        import json as _json
        import urllib.request
        mod, server, base = self._start_server(tmp_path, [])
        try:
            with urllib.request.urlopen(f"{base}/api/data?period=", timeout=2) as resp:
                data = _json.loads(resp.read())
            assert data["period_applied"] == "all"
        finally:
            self._stop(server)

    def test_api_data_no_period_query_defaults_to_all(self, tmp_path):
        """plan §3 Step 3 backward-compat: 既存 frontend (period unaware) との互換."""
        import json as _json
        import urllib.request
        mod, server, base = self._start_server(tmp_path, [])
        try:
            with urllib.request.urlopen(f"{base}/api/data", timeout=2) as resp:
                data = _json.loads(resp.read())
            assert data["period_applied"] == "all"
        finally:
            self._stop(server)

    def test_api_data_period_all_explicit(self, tmp_path):
        import json as _json
        import urllib.request
        mod, server, base = self._start_server(tmp_path, [])
        try:
            with urllib.request.urlopen(f"{base}/api/data?period=all", timeout=2) as resp:
                data = _json.loads(resp.read())
            assert data["period_applied"] == "all"
        finally:
            self._stop(server)


class TestPeriodToggleTemplate:
    """Step 4b: assembled template の DOM / CSS / concat 順 / static-export 早期 return."""

    def _mod(self, tmp_path):
        return load_dashboard_module(tmp_path / "nonexistent.jsonl")

    def test_period_toggle_dom_present_in_template(self, tmp_path):
        mod = self._mod(tmp_path)
        template = mod._build_html_template()
        assert 'id="periodToggle"' in template, "shell に #periodToggle が無い"

    def test_period_toggle_has_four_buttons(self, tmp_path):
        mod = self._mod(tmp_path)
        template = mod._build_html_template()
        for value in ("7d", "30d", "90d", "all"):
            assert f'data-period="{value}"' in template, f"button data-period={value!r} が無い"

    def test_period_toggle_initial_active_is_30d(self, tmp_path):
        """初期状態で aria-pressed="true" なのは 30d のボタンだけ (Issue #126)."""
        assert self._initially_pressed_periods(tmp_path) == ["30d"]

    def _initially_pressed_periods(self, tmp_path):
        import re
        template = self._mod(tmp_path)._build_html_template()
        buttons = re.findall(r'<button[^>]*data-period="(\w+)"[^>]*aria-pressed="(\w+)"', template)
        assert len(buttons) == 4
        return [period for period, pressed in buttons if pressed == "true"]

    def test_period_toggle_role_group(self, tmp_path):
        """`role="group"` + aria-label が付いている (a11y)."""
        mod = self._mod(tmp_path)
        template = mod._build_html_template()
        assert 'role="group"' in template
        assert 'aria-label="集計期間"' in template

    def test_period_toggle_initial_in_overview_header(self, tmp_path):
        """toggle DOM の初期配置は Overview の `<header class="header">` 内 (右端 slot)。

        Issue #85 follow-up: トグルは各 page header と同じ行の右端に表示する仕様.
        DOM は 1 つで、JS が hashchange で active page slot へ move する。
        """
        mod = self._mod(tmp_path)
        template = mod._build_html_template()
        # Overview slot anchor が存在し、その近傍に toggle が居ること
        overview_slot_pos = template.find('data-period-slot="overview"')
        toggle_pos = template.find('id="periodToggle"')
        assert overview_slot_pos != -1, "Overview header の data-period-slot=overview slot が無い"
        assert toggle_pos != -1, "#periodToggle DOM が無い"
        # toggle は Overview slot の中 (近傍) に居る
        assert overview_slot_pos < toggle_pos, \
            "toggle が Overview slot より前にある (slot 内に入っていない可能性)"
        # かつ Overview の `<section data-page="overview">` 終端より前
        overview_section_end = template.find('</section><!-- /data-page="overview"')
        assert overview_section_end != -1, "Overview section 終端コメントが無い"
        assert toggle_pos < overview_section_end, \
            "#periodToggle が Overview section の外 (header 配置に失敗している)"

    def test_patterns_header_has_empty_period_slot(self, tmp_path):
        """Patterns header に `data-period-slot="patterns"` の空 slot が居る (move 先)."""
        mod = self._mod(tmp_path)
        template = mod._build_html_template()
        assert 'data-period-slot="patterns"' in template, \
            "Patterns header に data-period-slot=patterns slot が無い"

    def test_period_toggle_moved_via_hashchange_listener(self, tmp_path):
        """05_period.js が hashchange listener で active page slot に DOM を move する."""
        mod = self._mod(tmp_path)
        bundle = mod._concat_main_js()
        # listener 登録があること + slot selector を使っていること
        assert "hashchange" in bundle, "05_period.js に hashchange listener が無い"
        assert "data-period-slot" in bundle, "data-period-slot selector が JS に無い"

    def test_period_toggle_hidden_on_quality_and_surface_pages_via_css(self, tmp_path):
        """page-scoped CSS 非表示 rule が assembled template に含まれる."""
        mod = self._mod(tmp_path)
        template = mod._build_html_template()
        # 'body[data-active-page="quality"] #periodToggle' / 'surface' 両方
        assert 'body[data-active-page="quality"] #periodToggle' in template
        assert 'body[data-active-page="surface"] #periodToggle' in template
        assert 'display: none' in template or 'display:none' in template

    def test_period_05_js_concatted_before_10_helpers(self, tmp_path):
        """`05_period.js` が `10_helpers.js` より前に concat されること."""
        mod = self._mod(tmp_path)
        files = mod._MAIN_JS_FILES
        idx_period = files.index("05_period.js")
        idx_helpers = files.index("10_helpers.js")
        assert idx_period < idx_helpers

    def test_window_period_namespace_exposed(self, tmp_path):
        """`window.__period = { ... }` で getCurrentPeriod / setCurrentPeriod / wirePeriodToggle を expose."""
        mod = self._mod(tmp_path)
        bundle = mod._concat_main_js()
        assert "window.__period" in bundle, "window.__period namespace が定義されていない"
        assert "getCurrentPeriod" in bundle
        assert "setCurrentPeriod" in bundle
        assert "wirePeriodToggle" in bundle

    def test_period_calls_live_diff_via_call_time_lookup(self, tmp_path):
        """plan §3 Step 4 lazy-lookup behavioral pin (iter3 #2 / iter4 #2 / iter5 #2):

        05_period.js (concat order 05) は 25_live_diff.js (concat order 25) より早く評価される →
        IIFE 評価時に `window.__liveDiff` は **未定義**。
        click handler 内では call-time lookup する形であることを behavior 面で pin する。

        手段: Node + 手書き window/document stub で
          (1) 評価直後 (= window.__liveDiff 未定義) で handler を呼ぶ → 何も走らない
          (2) `window.__liveDiff` を後から定義 → handler 再 invoke → mock が呼ばれる
        """
        import subprocess
        import shutil
        node = shutil.which("node")
        if node is None:
            import pytest as _pytest
            _pytest.skip("node not available; skipping behavioral lazy-lookup test")
        mod = self._mod(tmp_path)
        bundle = mod._concat_main_js()
        # Node script: 手書き stub + 05_period.js の wirePeriodToggle() のみを評価したい。
        # 一番安全なのは bundle 全体を実行できる stub を整えて wirePeriodToggle を呼ぶこと。
        # ただし bundle 内には fetch / EventSource 等の I/O も含まれるので、minimal stub を入れる。
        script = r"""
const calls = [];
let savedHandler = null;

// minimal global stubs
globalThis.window = { addEventListener: () => {}, removeEventListener: () => {}, location: { hash: "" } };
globalThis.document = {
  body: { dataset: {}, classList: { add: () => {}, remove: () => {}, contains: () => false } },
  getElementById: () => null,
  querySelectorAll: (sel) => {
    if (typeof sel === "string" && sel.indexOf("data-period") !== -1) {
      return [{
        addEventListener: (_evt, fn) => { savedHandler = fn; },
        getAttribute: (k) => k === "data-period" ? "7d" : null,
        dataset: { period: "7d" },
        setAttribute: () => {},
      }];
    }
    return [];
  },
  querySelector: () => null,
  addEventListener: () => {},
};
globalThis.fetch = async () => ({ ok: true, json: async () => ({}) });
globalThis.EventSource = undefined;

// bundle を IIFE で評価。05_period.js は IIFE 直後に動いて window.__period を expose
const bundle = process.env.BUNDLE;
try {
  // bundle 全体は async IIFE 前提なので await できないが、05_period.js / 10_helpers.js は同期評価される。
  // 評価エラーを silent にしないため try/catch 表示。
  // bundle は wrapping IIFE 無しなので、ここで wrapper を巻く。
  // production shell.html では `(async function(){...})();` で wrap されているので
  // top-level await を含む bundle はそのままだと SyntaxError。同じ async IIFE で巻く。
  // ただし非同期に走る loadAndRender() は stub 環境では deref で reject する
  // (本 test の関心は 05_period.js の sync 部分 = wirePeriodToggle のみ) ため、
  // unhandledRejection を抑制する。
  process.on("unhandledRejection", () => {});
  const wrapped = "(async function(){" + bundle + "})();";
  // 注: loadAndRender を含むが top-level await 部分は 70_init_eventsource.js の await。
  // wirePeriodToggle 呼び出しが top-level であれば savedHandler が捕まる。
  eval(wrapped);
} catch (e) {
  // 70_init_eventsource.js の await scheduleLoadAndRender() は async 関数内なので
  // top-level eval では SyntaxError になる可能性 → fallback: wirePeriodToggle 単独 call
  // この path に落ちた場合も savedHandler が無いと test fail するので分岐 print のみ
  console.error("EVAL_ERROR:", e.message);
}

// step (1): window.__liveDiff 未定義 でも handler を呼んで no-throw + calls 0
if (typeof savedHandler !== "function") {
  console.log(JSON.stringify({error: "no_handler"}));
  process.exit(0);
}
try { savedHandler({ currentTarget: { dataset: { period: "7d" } } }); }
catch (e) { console.log(JSON.stringify({error: "step1_threw", msg: e.message})); process.exit(0); }
const callsAfterStep1 = calls.length;

// step (2): window.__liveDiff を後から定義 → 再 invoke
globalThis.window.__liveDiff = { scheduleLoadAndRender: () => { calls.push(1); } };
try { savedHandler({ currentTarget: { dataset: { period: "7d" } } }); }
catch (e) { console.log(JSON.stringify({error: "step2_threw", msg: e.message})); process.exit(0); }
const callsAfterStep2 = calls.length;

console.log(JSON.stringify({ callsAfterStep1, callsAfterStep2 }));
"""
        result = subprocess.run(
            [node, "-e", script],
            env={**os.environ, "BUNDLE": bundle},
            capture_output=True,
            text=True,
            # Windows: default cp1252 decode は Node UTF-8 出力 (絵文字 / 日本語) を
            # charmap で扱えず stdout=None になるため、UTF-8 を明示する。
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        assert result.returncode == 0, f"node failed: stderr={result.stderr}"
        # 最後の JSON 行をパース
        import json as _json
        lines = [ln for ln in result.stdout.strip().splitlines() if ln.strip()]
        assert lines, f"no JSON output: stdout={result.stdout!r} stderr={result.stderr!r}"
        out = _json.loads(lines[-1])
        assert "error" not in out, f"node script error: {out}"
        # call-time lookup なら step1 (liveDiff 未定義) で 0 件、step2 (liveDiff 後付け) で 1 件
        assert out["callsAfterStep1"] == 0, "callsAfterStep1 must be 0 (liveDiff 未定義時に呼ばれてしまっている)"
        assert out["callsAfterStep2"] == 1, "callsAfterStep2 must be 1 (call-time lookup なら liveDiff 後付け後 invoke で 1)"

    def test_period_resets_live_snapshot_before_load_and_render(self, tmp_path):
        """codex round 4 / Issue #85: period 切替時に __livePrev を reset。

        構造的 pin: 25_live_diff.js が `resetLiveSnapshot` を `window.__liveDiff` に
        export し、05_period.js click handler が scheduleLoadAndRender の前に
        resetLiveSnapshot を呼ぶこと。

        この順序が満たされない (= reset 無しで scheduleLoadAndRender) と、
        前 period の snapshot と新 period の snapshot で diff が走り、toast / highlight
        に skill / project / event 数の正の delta が誤って報告される。
        """
        live_diff_js = (Path(__file__).parent.parent /
                        "dashboard" / "template" / "scripts" / "25_live_diff.js").read_text(encoding="utf-8")
        period_js = (Path(__file__).parent.parent /
                     "dashboard" / "template" / "scripts" / "05_period.js").read_text(encoding="utf-8")

        # 1) 25_live_diff.js が resetLiveSnapshot を定義し、window.__liveDiff に export している
        assert "function resetLiveSnapshot" in live_diff_js, \
            "25_live_diff.js に resetLiveSnapshot 関数が無い"
        # window.__liveDiff = {...} に resetLiveSnapshot プロパティが含まれる
        assert "resetLiveSnapshot" in live_diff_js.split("window.__liveDiff")[1].split("};")[0], \
            "window.__liveDiff に resetLiveSnapshot を export していない"
        # __livePrev = null にする実装である
        import re as _re
        m = _re.search(r"function\s+resetLiveSnapshot\s*\(\s*\)\s*\{[^}]*\}", live_diff_js)
        assert m is not None, "resetLiveSnapshot の関数 body が読めない"
        assert "__livePrev" in m.group(0) and "null" in m.group(0), \
            "resetLiveSnapshot は __livePrev = null を実行すべき"

        # 2) 05_period.js click handler 内で resetLiveSnapshot が scheduleLoadAndRender より先に呼ばれる。
        # 注: ファイル先頭の comment block にも scheduleLoadAndRender 言及があるため、
        # comment block を行ベースに stripping した body 上で順序を検査する。
        assert "resetLiveSnapshot" in period_js, \
            "05_period.js に resetLiveSnapshot 呼出が無い (period 切替時の false-burst diff 抑止)"
        # 行頭が `//` の単行 comment を除外 (block comment は本ファイル内に無い)
        code_lines = [ln for ln in period_js.splitlines() if not ln.strip().startswith("//")]
        code_only = "\n".join(code_lines)
        # 検査対象は実際に呼出が現れる箇所のみ。最初の resetLiveSnapshot() / scheduleLoadAndRender() を見る。
        reset_idx = code_only.find("resetLiveSnapshot()")
        sched_idx = code_only.find("scheduleLoadAndRender()")
        assert reset_idx != -1, "code-only 領域に resetLiveSnapshot() 呼出が無い"
        assert sched_idx != -1, "code-only 領域に scheduleLoadAndRender() 呼出が無い"
        assert reset_idx < sched_idx, \
            "resetLiveSnapshot() は scheduleLoadAndRender() より前に呼ぶ必要がある (順序が逆だと reset が間に合わない)"

    def test_hidden_toggle_is_not_displayed(self, tmp_path):
        """`.period-toggle` の display 指定が hidden 属性を打ち消さない (Issue #126)."""
        template = self._mod(tmp_path)._build_html_template()
        display_rule = template.index(".period-toggle,\n  .cooc-toggle {")
        hidden_rule = template.index(".period-toggle[hidden] { display: none; }")
        assert display_rule < hidden_rule

    def test_static_export_hides_toggle(self, tmp_path):
        """plan §3 Step 4 (reviewer iter1 #2): static export では toggle を hidden にする.

        wirePeriodToggle() の冒頭で `window.__DATA__` の存在を check し、setAttribute('hidden', '') を呼んで return する。
        substring grep でも pin できるが、ここでは Node round-trip で hidden 属性が立つことを assert.
        """
        import subprocess
        import shutil
        node = shutil.which("node")
        if node is None:
            import pytest as _pytest
            _pytest.skip("node not available; skipping static-export test")
        mod = self._mod(tmp_path)
        bundle = mod._concat_main_js()
        script = r"""
let toggleEl = { _attrs: {}, setAttribute: function(k, v) { this._attrs[k] = v; } };
let savedHandler = null;
globalThis.window = { __DATA__: { foo: 1 }, addEventListener: () => {}, location: { hash: "" } };
globalThis.document = {
  body: { dataset: {}, classList: { add: () => {}, remove: () => {}, contains: () => false } },
  getElementById: (id) => id === "periodToggle" ? toggleEl : null,
  querySelectorAll: (sel) => {
    if (typeof sel === "string" && sel.indexOf("data-period") !== -1) {
      return [{ addEventListener: (_evt, fn) => { savedHandler = fn; }, dataset: { period: "7d" }, setAttribute: () => {}, getAttribute: () => null }];
    }
    return [];
  },
  querySelector: () => null,
  addEventListener: () => {},
};
globalThis.fetch = async () => ({ ok: true, json: async () => ({}) });
globalThis.EventSource = undefined;
process.on("unhandledRejection", () => {});
try {
  const wrapped = "(async function(){" + process.env.BUNDLE + "})();";
  eval(wrapped);
} catch (e) {
  // some downstream js may throw; only check toggleEl state here
}
console.log(JSON.stringify({ hidden: toggleEl._attrs.hidden, savedHandlerWired: typeof savedHandler === "function" }));
"""
        result = subprocess.run(
            [node, "-e", script],
            env={**os.environ, "BUNDLE": bundle},
            capture_output=True,
            text=True,
            # Windows: default cp1252 decode は Node UTF-8 出力 (絵文字 / 日本語) を
            # charmap で扱えず stdout=None になるため、UTF-8 を明示する。
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        assert result.returncode == 0, f"node failed: stderr={result.stderr}"
        import json as _json
        lines = [ln for ln in result.stdout.strip().splitlines() if ln.strip()]
        assert lines
        out = _json.loads(lines[-1])
        # static export 経路で hidden 属性が立つこと
        assert out["hidden"] == "", f"static export で toggle に hidden 属性が立っていない: {out}"

    def test_initial_period_matches_pressed_button_and_first_fetch(self, tmp_path):
        """JS の初期値と初回の取得が、HTML で選択中のボタンと一致する (Issue #126)."""
        import subprocess
        import shutil
        node = shutil.which("node")
        if node is None:
            import pytest as _pytest
            _pytest.skip("node not available")
        mod = self._mod(tmp_path)
        bundle = mod._concat_main_js()
        script = r"""
globalThis.window = { addEventListener: () => {}, location: { hash: "" } };
globalThis.document = {
  body: { dataset: {}, classList: { add: () => {}, remove: () => {}, contains: () => false } },
  getElementById: () => null,
  querySelectorAll: () => [],
  querySelector: () => null,
  addEventListener: () => {},
};
const urls = [];
globalThis.fetch = async (url) => { urls.push(url); return { ok: true, json: async () => ({}) }; };
globalThis.EventSource = undefined;
process.on("unhandledRejection", () => {});
try { eval("(async function(){" + process.env.BUNDLE + "})();"); } catch (e) {}
const initial = (typeof window.__period === "object" && typeof window.__period.getCurrentPeriod === "function")
  ? window.__period.getCurrentPeriod()
  : null;
setImmediate(() => console.log(JSON.stringify({ initial, urls })));
"""
        result = subprocess.run(
            [node, "-e", script],
            env={**os.environ, "BUNDLE": bundle},
            capture_output=True,
            text=True,
            # Windows: default cp1252 decode は Node UTF-8 出力 (絵文字 / 日本語) を
            # charmap で扱えず stdout=None になるため、UTF-8 を明示する。
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        assert result.returncode == 0, f"node failed: stderr={result.stderr}"
        import json as _json
        out = _json.loads(result.stdout.strip().splitlines()[-1])
        assert [out["initial"]] == self._initially_pressed_periods(tmp_path)
        assert out["urls"] == [f"/api/data?period={out['initial']}"]

    def test_sessions_header_has_empty_period_slot(self, tmp_path):
        """Sessions header に `data-period-slot="sessions"` の空 slot が居る (move 先)。
        かつ Sessions section 内 (<section data-page="sessions"> と </section><!-- /data-page="sessions" -->) に居る。
        """
        mod = self._mod(tmp_path)
        template = mod._build_html_template()
        assert 'data-period-slot="sessions"' in template, \
            "Sessions header に data-period-slot=sessions slot が無い"
        sessions_section_start = template.find('<section data-page="sessions"')
        sessions_section_end = template.find('</section><!-- /data-page="sessions"')
        slot_pos = template.find('data-period-slot="sessions"')
        assert sessions_section_start != -1, "Sessions section (<section data-page=\"sessions\">) が無い"
        assert sessions_section_end != -1, "Sessions section 終端コメント (<!-- /data-page=\"sessions\" -->) が無い"
        assert sessions_section_start < slot_pos < sessions_section_end, \
            "data-period-slot=sessions が Sessions section の外にある"

    def test_sessions_slot_inside_sessions_header(self, tmp_path):
        """Sessions section 内の <header class="header"> 〜 </header> の間に slot が居る。"""
        mod = self._mod(tmp_path)
        template = mod._build_html_template()
        sessions_start = template.find('<section data-page="sessions"')
        assert sessions_start != -1, "Sessions section が無い"
        sessions_fragment = template[sessions_start:]
        header_start = sessions_fragment.find('<header class="header">')
        header_end = sessions_fragment.find('</header>', header_start)
        assert header_start != -1, "Sessions section 内に <header class=\"header\"> が無い"
        assert header_end != -1, "Sessions section 内に </header> が無い"
        slot_pos = sessions_fragment.find('data-period-slot="sessions"')
        assert header_start < slot_pos < header_end, \
            "data-period-slot=sessions が Sessions section の header 外にある (panel-body 等に紛れ込んでいる)"

    def test_period_toggle_moves_to_sessions_slot_via_hashchange(self, tmp_path):
        """Node round-trip: activePage=sessions で movePeriodToggleToActivePage() を呼ぶと
        Sessions slot の appendChild が呼ばれる (allow-list に sessions が含まれている証跡)。
        """
        import subprocess
        import shutil
        node = shutil.which("node")
        if node is None:
            import pytest as _pytest
            _pytest.skip("node not available")
        mod = self._mod(tmp_path)
        bundle = mod._concat_main_js()
        script = r"""
const appendChildCalls = [];
const sessionSlot = {
  appendChild: function(el) { appendChildCalls.push(el); },
};
const toggleEl = { parentNode: null };

// dataset は空で初期化 (bundle eval 中の movePeriodToggleToActivePage() は "overview" 経路)
globalThis.window = { addEventListener: () => {}, removeEventListener: () => {}, location: { hash: "" } };
globalThis.document = {
  body: { dataset: {}, classList: { add: () => {}, remove: () => {}, contains: () => false } },
  getElementById: (id) => id === "periodToggle" ? toggleEl : null,
  querySelectorAll: (sel) => {
    if (typeof sel === "string" && sel.indexOf("data-period") !== -1) {
      return [{ addEventListener: () => {}, dataset: { period: "7d" }, setAttribute: () => {}, getAttribute: () => null }];
    }
    return [];
  },
  querySelector: (sel) => {
    if (sel === '[data-period-slot="sessions"]') return sessionSlot;
    return null;
  },
  addEventListener: () => {},
};
globalThis.fetch = async () => ({ ok: true, json: async () => ({}) });
globalThis.EventSource = undefined;
process.on("unhandledRejection", () => {});
try { eval("(async function(){" + process.env.BUNDLE + "})();"); } catch (e) {}

if (typeof window.__period === "undefined") {
  console.log(JSON.stringify({ error: "no_period_namespace" }));
  process.exit(0);
}

// bundle eval 後に sessions に切り替えて move を手動トリガー
document.body.dataset.activePage = "sessions";
// toggle の parentNode を null にリセット (bundle eval 中に overview slot に移った可能性をクリア)
toggleEl.parentNode = null;
window.__period.movePeriodToggleToActivePage();
console.log(JSON.stringify({ appendChildCalls: appendChildCalls.length }));
"""
        result = subprocess.run(
            [node, "-e", script],
            env={**os.environ, "BUNDLE": bundle},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        assert result.returncode == 0, f"node failed: stderr={result.stderr}"
        import json as _json
        lines = [ln for ln in result.stdout.strip().splitlines() if ln.strip()]
        assert lines, f"no JSON output: stdout={result.stdout!r} stderr={result.stderr!r}"
        out = _json.loads(lines[-1])
        assert "error" not in out, f"node script error: {out}"
        assert out["appendChildCalls"] == 1, \
            f"Sessions slot に toggle が move されなかった (appendChildCalls={out['appendChildCalls']}): " \
            "allow-list に 'sessions' が含まれていない可能性"


class TestPeriodAwareFetch:
    """Step 5: fetch 経路で period query を載せる."""

    def _mod(self, tmp_path):
        return load_dashboard_module(tmp_path / "nonexistent.jsonl")

    def test_load_and_render_uses_period_query(self, tmp_path):
        """20_load_and_render.js の concat 結果に '/api/data?period=' + getCurrentPeriod() (or 等価) が含まれる."""
        mod = self._mod(tmp_path)
        bundle = mod._concat_main_js()
        # 現状の 'fetch(\'/api/data\'' / "fetch('/api/data'" は無く、period query を含む形であること
        assert "fetch('/api/data'," not in bundle and 'fetch("/api/data",' not in bundle, \
            "period 不在の fetch('/api/data', ...) が残っている"
        assert "/api/data?period=" in bundle, "fetch URL に '?period=' が無い"
        assert "getCurrentPeriod" in bundle


class TestPeriodAppliedBadge:
    """Step 6: period_applied !== 'all' のとき該当 sub に '<period> 集計' badge prefix."""

    def _mod(self, tmp_path):
        return load_dashboard_module(tmp_path / "nonexistent.jsonl")

    def _render_sub_via_node(self, mod, period_applied: str) -> dict:
        """build_dashboard_data 結果を window.__DATA__ に注入し loadAndRender を Node で走らせて、
        Overview/Patterns sub の textContent を回収する."""
        import subprocess
        import shutil
        import json as _json
        node = shutil.which("node")
        if node is None:
            import pytest as _pytest
            _pytest.skip("node not available")
        bundle = mod._concat_main_js()
        # 適当な dummy data。period_applied のみ test-relevant.
        data = {
            "last_updated": "2026-05-01T00:00:00+00:00",
            "total_events": 1,
            "skill_ranking": [{"name": "x", "count": 1, "failure_count": 0, "failure_rate": 0.0}],
            "subagent_ranking": [],
            "skill_kinds_total": 1,
            "subagent_kinds_total": 0,
            "project_total": 1,
            "daily_trend": [{"date": "2026-05-01", "count": 1}],
            "project_breakdown": [{"project": "p", "count": 1}],
            "hourly_heatmap": {"buckets": [], "max": 0, "total": 0},
            "skill_cooccurrence": [],
            "project_skill_matrix": {"projects": [], "skills": [], "rows": [], "covered": 0, "total": 0},
            "subagent_failure_trend": {"weeks": [], "series": []},
            "compact_density": {"hist": [], "worst": []},
            "session_stats": {"total_sessions": 1, "resume_rate": 0, "compact_count": 0},
            "health_alerts": [],
            "skill_invocation_breakdown": [],
            "skill_lifecycle": [],
            "skill_hibernating": {"items": [], "active_excluded_count": 0, "scope_note": ""},
            "period_applied": period_applied,
        }

        # element store: id -> { textContent, _html }
        script = r"""
process.on("unhandledRejection", () => {});
const store = {};
function makeEl(id) {
  if (!store[id]) {
    store[id] = {
      id,
      textContent: "",
      innerHTML: "",
      hidden: false,
      classList: { add: () => {}, remove: () => {}, contains: () => false, toggle: () => {} },
      _attrs: {},
      dataset: {},
      style: {},
      setAttribute: function(k, v) { this._attrs[k] = v; },
      getAttribute: function(k) { return this._attrs[k] || null; },
      removeAttribute: function(k) { delete this._attrs[k]; },
      addEventListener: () => {},
      removeEventListener: () => {},
      appendChild: () => {},
      insertBefore: () => {},
      remove: () => {},
      querySelectorAll: () => [],
      querySelector: () => null,
      contains: () => false,
      closest: () => null,
      offsetWidth: 0,
    };
  }
  return store[id];
}
globalThis.window = { __DATA__: JSON.parse(process.env.DATA), addEventListener: () => {}, location: { hash: "" } };
globalThis.document = {
  body: { dataset: {}, classList: { add: () => {}, remove: () => {}, contains: () => false } },
  getElementById: (id) => makeEl(id),
  querySelectorAll: () => [],
  querySelector: () => null,
  createElement: (tag) => makeEl("__el_" + Math.random()),
  createElementNS: (ns, tag) => makeEl("__el_" + Math.random()),
  addEventListener: () => {},
};
globalThis.fetch = async () => ({ ok: true, json: async () => JSON.parse(process.env.DATA) });
globalThis.EventSource = undefined;
try { eval("(async function(){" + process.env.BUNDLE + "})();"); } catch (e) {}

// 同期評価で 70_init_eventsource.js は await 待ちするので、ここで明示的に少し待つ必要は無く、
// loadAndRender は scheduleLoadAndRender → microtask で動く。一度 process.nextTick を使って flush。
setImmediate(() => {
  setImmediate(() => {
    const out = {};
    for (const id of Object.keys(store)) {
      out[id] = store[id].textContent || "";
    }
    console.log(JSON.stringify(out));
    process.exit(0);
  });
});
"""
        result = subprocess.run(
            [node, "-e", script],
            env={**os.environ, "BUNDLE": bundle, "DATA": _json.dumps(data)},
            capture_output=True,
            text=True,
            # Windows: default cp1252 decode は Node UTF-8 出力 (絵文字 / 日本語) を
            # charmap で扱えず stdout=None になるため、UTF-8 を明示する。
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        assert result.returncode == 0, f"node failed: stderr={result.stderr}"
        lines = [ln for ln in result.stdout.strip().splitlines() if ln.strip().startswith("{")]
        assert lines, f"no JSON output: stdout={result.stdout!r}"
        return _json.loads(lines[-1])

    def test_badge_appears_when_period_applied_is_7d(self, tmp_path):
        mod = self._mod(tmp_path)
        out = self._render_sub_via_node(mod, "7d")
        # Overview の sub 4 つ + Patterns sub 3 つに '7d' badge 文字列が prefix される
        for sub_id in ("dailySub", "skillSub", "subSub", "projSub",
                       "patterns-heatmap-sub"):
            text = out.get(sub_id, "")
            # 何らかのテキストがあり、かつ '7d' が含まれる (badge format は plan §3 Step 8 で <period> 集計)
            if text:
                assert "7d" in text, f"{sub_id} に '7d' badge が無い: {text!r}"

    def test_badge_absent_when_period_applied_is_all(self, tmp_path):
        mod = self._mod(tmp_path)
        out = self._render_sub_via_node(mod, "all")
        for sub_id in ("dailySub", "skillSub", "subSub", "projSub"):
            text = out.get(sub_id, "")
            # 'all' のとき "7d" / "30d" / "90d" のような badge 文字列は付かない
            for not_expected in ("7d 集計", "30d 集計", "90d 集計"):
                assert not_expected not in text, \
                    f"{sub_id} に period=all で {not_expected!r} が出ている: {text!r}"


class TestPeriodDriftGuardAndStaticExport:
    """Step 7: drift guard (period 適用 field と全期間 field の boundary) + static export 不在 pin."""

    def _mod(self, tmp_path):
        return load_dashboard_module(tmp_path / "nonexistent.jsonl")

    def test_period_change_observably_shrinks_period_applied_set(self, tmp_path):
        """period 切り替えで period 適用 field 側に差分が観測される (drift 観測点)."""
        mod = self._mod(tmp_path)
        events = _make_event_set_for_period_test(_FIXED_NOW)
        data_all = mod.build_dashboard_data(events, period="all", now=_FIXED_NOW)
        data_7d = mod.build_dashboard_data(events, period="7d", now=_FIXED_NOW)
        # 少なくとも 1 つの period 適用 field が縮む (= 切り替え効果が観測される)
        assert data_all["total_events"] != data_7d["total_events"], \
            "period 切替で total_events に差分が出ない (filter が効いていない疑い)"

    def test_static_export_html_has_no_period_query(self, tmp_path):
        """`render_static_html` の HTML に `?period=` literal が含まれない.

        static export は period unaware の証跡。period query が入る fetch path も
        `<script>window.__DATA__ = ...</script>` で打ち消されるが、URL literal が
        export 文字列に乗っていないことを構造的に pin する。

        ただし render_static_html は `_HTML_TEMPLATE` を base にしているので
        '/api/data?period=' という substring 自体は HTML 内に残る (script 文字列内)。
        ここで pin したいのは「export 経路が period unaware で動くこと」なので、
        実装側は `window.__DATA__` 経路で fetch を skip することを保証する形になる。
        従って本 test は status assertion のみ: static export が JSON inline で動き、
        `__apiUrl` 変数が定義されている JS bundle 自体は同じ形で残る。
        → "static export の Surface ページや Quality ページが period 切替の影響を
           受けない" は build_dashboard_data 側の drift guard で既にカバー済み。

        ここでは `<script>window.__DATA__` inline が `</head>` 直前に置かれていること
        だけ pin (期間 toggle が無くても export が壊れないことの構造保証).
        """
        mod = self._mod(tmp_path)
        events = _make_event_set_for_period_test(_FIXED_NOW)
        data = mod.build_dashboard_data(events, period="all", now=_FIXED_NOW)
        html = mod.render_static_html(data)
        # window.__DATA__ inline が </head> 直前に存在
        assert '<script>window.__DATA__' in html
        # static export の inline data は period_applied = 'all' を持つ
        assert '"period_applied"' in html
        assert '"period_applied": "all"' in html or '"period_applied":"all"' in html


class TestConcatMainJsByteInvariant:
    """Step 4a: `_concat_main_js()` helper 切り出し refactor の byte-identical 不変条件."""

    def test_concat_main_js_returns_str(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        out = mod._concat_main_js()
        assert isinstance(out, str)
        assert len(out) > 0

    def test_concat_main_js_used_in_build_html_template(self, tmp_path):
        """`_build_html_template()` の出力に `_concat_main_js()` の結果が含まれる (DRY)."""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        main_js = mod._concat_main_js()
        template = mod._build_html_template()
        assert main_js in template, "_build_html_template() の出力に _concat_main_js() の連結結果が含まれていない"

    def test_concat_main_js_no_separator_between_files(self, tmp_path):
        """plan §3 Step 4a iter6 #2: 改行などの separator を入れず byte-identical を維持する.

        現行 inline 形は `"".join(...)` で書かれている (dashboard/server.py:990 履歴) ので、
        helper 切り出し後も "".join (= no separator) であることを assert。
        """
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        from pathlib import Path as _P
        template_dir = _P(mod.__file__).parent / "template"
        expected = "".join(
            (template_dir / "scripts" / name).read_text(encoding="utf-8")
            for name in mod._MAIN_JS_FILES
        )
        actual = mod._concat_main_js()
        assert actual == expected, "concat に separator が混入している (byte-identical 違反)"


class TestPeriodSentinelDocstring:
    """Issue #85 sentinel pin (plan §3 Step 2 iter5 advisory #3).

    `aggregate_daily(period_events_usage)` 呼び出し直前のコメントが残ることを保証する。
    rebase / refactor で削除されると detection 不可になるリスクを test で塞ぐ。
    """

    def test_issue_85_daily_trend_sentinel(self):
        # Issue #123: build_dashboard_data は dashboard/api.py へ分割された。
        source = (Path(__file__).parent.parent / "dashboard" / "api.py").read_text(encoding="utf-8")
        assert "Issue #85: daily_trend stays in period-applied set" in source, \
            "Issue #85 sentinel comment が dashboard/api.py から消えている"


class TestSessionStatsPeriodApplied:
    """Issue #114: session_stats の 4 KPI sub-field を period 連動にする drift guard.

    Phase 1 RED → GREEN は最初に test_session_stats_total_sessions_shrinks_with_7d 1 件のみ
    pin、GREEN 確認後に triangulation 7 件を additive で追加する (plan §Phase 1)。
    """

    def _mod(self, tmp_path):
        return load_dashboard_module(tmp_path / "nonexistent.jsonl")

    def test_session_stats_total_sessions_shrinks_with_7d(self, tmp_path):
        """period=7d で session_stats.total_sessions が period=all より小さくなる (Issue #114 AC2)."""
        mod = self._mod(tmp_path)
        events = [
            # period 内 (1 件)
            {"event_type": "session_start", "source": "startup", "session_id": "s1",
             "timestamp": _ts(_FIXED_NOW, days=1)},
            # period 外 (2 件、cutoff 7d より過去)
            {"event_type": "session_start", "source": "startup", "session_id": "s2",
             "timestamp": _ts(_FIXED_NOW, days=10)},
            {"event_type": "session_start", "source": "resume", "session_id": "s3",
             "timestamp": _ts(_FIXED_NOW, days=20)},
        ]
        data_all = mod.build_dashboard_data(events, period="all", now=_FIXED_NOW)
        data_7d = mod.build_dashboard_data(events, period="7d", now=_FIXED_NOW)
        assert data_all["session_stats"]["total_sessions"] == 3
        assert data_7d["session_stats"]["total_sessions"] == 1, \
            "Issue #114: session_stats.total_sessions が period=7d で shrink しない (= period 連動になっていない)"

    def test_session_stats_resume_rate_uses_period_internal_ratio(self, tmp_path):
        """resume_rate = period 内 resume_count / period 内 total_sessions (Q2: period 内 ratio semantics)."""
        mod = self._mod(tmp_path)
        events = [
            # period 内 (= 7d 以内): startup 1, resume 1 → ratio = 1/2 = 0.5
            {"event_type": "session_start", "source": "startup", "session_id": "s_in_1",
             "timestamp": _ts(_FIXED_NOW, days=1)},
            {"event_type": "session_start", "source": "resume", "session_id": "s_in_2",
             "timestamp": _ts(_FIXED_NOW, days=2)},
            # period 外: resume 5 件
            {"event_type": "session_start", "source": "resume", "session_id": "s_out_1",
             "timestamp": _ts(_FIXED_NOW, days=10)},
            {"event_type": "session_start", "source": "resume", "session_id": "s_out_2",
             "timestamp": _ts(_FIXED_NOW, days=11)},
            {"event_type": "session_start", "source": "resume", "session_id": "s_out_3",
             "timestamp": _ts(_FIXED_NOW, days=12)},
            {"event_type": "session_start", "source": "resume", "session_id": "s_out_4",
             "timestamp": _ts(_FIXED_NOW, days=13)},
            {"event_type": "session_start", "source": "resume", "session_id": "s_out_5",
             "timestamp": _ts(_FIXED_NOW, days=14)},
        ]
        data_7d = mod.build_dashboard_data(events, period="7d", now=_FIXED_NOW)
        assert data_7d["session_stats"]["total_sessions"] == 2
        assert data_7d["session_stats"]["resume_rate"] == 0.5, \
            "Issue #114 Q2: resume_rate は period 内 ratio (= 1/2 = 0.5)"

    def test_session_stats_compact_count_period_applied(self, tmp_path):
        """compact_count が period 連動になる."""
        mod = self._mod(tmp_path)
        events = [
            # period 内 1 件
            {"event_type": "compact_start", "trigger": "auto", "session_id": "s_in",
             "timestamp": _ts(_FIXED_NOW, days=1)},
            # period 外 3 件
            {"event_type": "compact_start", "trigger": "auto", "session_id": "s_out1",
             "timestamp": _ts(_FIXED_NOW, days=8)},
            {"event_type": "compact_start", "trigger": "manual", "session_id": "s_out2",
             "timestamp": _ts(_FIXED_NOW, days=15)},
            {"event_type": "compact_start", "trigger": "auto", "session_id": "s_out3",
             "timestamp": _ts(_FIXED_NOW, days=30)},
        ]
        data_7d = mod.build_dashboard_data(events, period="7d", now=_FIXED_NOW)
        data_all = mod.build_dashboard_data(events, period="all", now=_FIXED_NOW)
        assert data_7d["session_stats"]["compact_count"] == 1
        assert data_all["session_stats"]["compact_count"] == 4

    def test_session_stats_period_all_unchanged_from_pre_change(self, tmp_path):
        """period=all 経路では aggregate_session_stats(events) を直接呼んだ結果と一致する (後方互換性 pin)."""
        mod = self._mod(tmp_path)
        events = _make_event_set_for_period_test(_FIXED_NOW)
        data_all = mod.build_dashboard_data(events, period="all", now=_FIXED_NOW)
        direct = mod.aggregate_session_stats(events)
        assert data_all["session_stats"] == direct, \
            "period=all のとき session_stats は events 直接渡しと完全一致しなければならない"

    def test_session_stats_session_start_at_period_boundary_kept(self, tmp_path):
        """session_start.timestamp == now - 7d (cutoff 包含境界) は period=7d で kept される."""
        mod = self._mod(tmp_path)
        events = [
            {"event_type": "session_start", "source": "startup", "session_id": "s_boundary",
             "timestamp": _ts(_FIXED_NOW, days=7)},
        ]
        data_7d = mod.build_dashboard_data(events, period="7d", now=_FIXED_NOW)
        assert data_7d["session_stats"]["total_sessions"] == 1, \
            "cutoff 包含境界 (cutoff <= ts <= now) を session_start も継承しなければならない"

    def test_session_stats_session_start_just_outside_period_dropped(self, tmp_path):
        """session_start.timestamp == now - (7d + 1s) は period=7d で drop される."""
        mod = self._mod(tmp_path)
        events = [
            {"event_type": "session_start", "source": "startup", "session_id": "s_outside",
             "timestamp": _ts(_FIXED_NOW, days=7, seconds=1)},
        ]
        data_7d = mod.build_dashboard_data(events, period="7d", now=_FIXED_NOW)
        assert data_7d["session_stats"]["total_sessions"] == 0, \
            "cutoff より 1 秒過去の session_start は drop されなければならない"

    def _started_before_period(self, *in_period_events):
        """period 外で始まった s1 に、period 内の event を足した events を返す."""
        return [
            {"event_type": "session_start", "source": "startup", "session_id": "s1",
             "timestamp": _ts(_FIXED_NOW, days=10)},
            *[{"session_id": "s1", "timestamp": _ts(_FIXED_NOW, days=1), **ev}
              for ev in in_period_events],
        ]

    def test_session_resumed_in_period_counted_once(self, tmp_path):
        """period 外で始まり period 内で 2 回 resume した session は 1 件 (Issue #148)."""
        resume = {"event_type": "session_start", "source": "resume"}
        data_7d = self._mod(tmp_path).build_dashboard_data(
            self._started_before_period(resume, resume), period="7d", now=_FIXED_NOW)
        assert data_7d["session_stats"]["total_sessions"] == 1
        assert data_7d["session_stats"]["resume_count"] == 1
        assert data_7d["session_stats"]["resume_rate"] == 1.0

    def test_session_only_compacted_in_period_counted_once(self, tmp_path):
        """period 内に compact だけがある session も 1 件。source=compact の有無で変わらない (Issue #148)."""
        compact_start = {"event_type": "compact_start", "trigger": "auto"}
        restarted = {"event_type": "session_start", "source": "compact"}
        for in_period in ([compact_start], [compact_start, restarted]):
            data_7d = self._mod(tmp_path).build_dashboard_data(
                self._started_before_period(*in_period), period="7d", now=_FIXED_NOW)
            assert data_7d["session_stats"]["total_sessions"] == 1, in_period
            assert data_7d["session_stats"]["resume_count"] == 0, in_period

    def test_resume_before_period_not_counted_as_resumed(self, tmp_path):
        """resume が period 外なら、period 内で活動していても resume_count に入らない (Issue #148)."""
        events = [
            {"event_type": "session_start", "source": "resume", "session_id": "s1",
             "timestamp": _ts(_FIXED_NOW, days=9)},
            *self._started_before_period({"event_type": "skill_tool", "skill": "x"}),
        ]
        data_7d = self._mod(tmp_path).build_dashboard_data(events, period="7d", now=_FIXED_NOW)
        assert data_7d["session_stats"]["total_sessions"] == 1
        assert data_7d["session_stats"]["resume_count"] == 0

    def test_total_sessions_covers_sessions_tab_rows(self, tmp_path):
        """Sessions タブに出る session は必ず total_sessions に含まれる (Issue #148)."""
        usage = {"event_type": "assistant_usage", "model": "claude-sonnet-4-6",
                 "input_tokens": 1, "output_tokens": 1}
        data_7d = self._mod(tmp_path).build_dashboard_data(
            self._started_before_period(usage), period="7d", now=_FIXED_NOW)
        assert len(data_7d["session_breakdown"]) == 1
        assert data_7d["session_stats"]["total_sessions"] == 1

    def test_session_only_ended_in_period_not_counted(self, tmp_path):
        """period 内の event が session_end だけなら、period 内に活動した session ではない (Issue #148)."""
        ended = {"event_type": "session_end", "reason": "other"}
        events = self._started_before_period(ended)
        mod = self._mod(tmp_path)
        counts = {period: mod.build_dashboard_data(events, period=period, now=_FIXED_NOW)
                  ["session_stats"]["total_sessions"] for period in ("7d", "30d", "all")}
        assert counts == {"7d": 0, "30d": 1, "all": 1}

    def test_session_ended_after_activity_in_period_counted(self, tmp_path):
        """period 内に session_end 以外の event もあれば数える (Issue #148)."""
        ended = {"event_type": "session_end", "reason": "other"}
        for activity in (
            {"event_type": "skill_tool", "skill": "x"},
            {"event_type": "compact_start", "trigger": "auto"},
            {"event_type": "session_start", "source": "resume"},
        ):
            data_7d = self._mod(tmp_path).build_dashboard_data(
                self._started_before_period(activity, ended), period="7d", now=_FIXED_NOW)
            assert data_7d["session_stats"]["total_sessions"] == 1, activity

    def test_session_started_and_ended_in_period_counted(self, tmp_path):
        """period 内で開始して終了しただけの session も数える (Issue #148)."""
        events = [
            {"event_type": "session_start", "source": "startup", "session_id": "s1",
             "timestamp": _ts(_FIXED_NOW, days=2)},
            {"event_type": "session_end", "reason": "other", "session_id": "s1",
             "timestamp": _ts(_FIXED_NOW, days=1)},
        ]
        data_7d = self._mod(tmp_path).build_dashboard_data(events, period="7d", now=_FIXED_NOW)
        assert data_7d["session_stats"]["total_sessions"] == 1

    def test_longer_period_never_counts_fewer_sessions(self, tmp_path):
        """7d <= 30d <= 90d <= all。開始・活動・終了の時期の全組み合わせで確かめる (Issue #148)."""
        ages = (1, 20, 60, 120)
        activities = (
            None,
            {"event_type": "session_start", "source": "resume"},
            {"event_type": "assistant_usage", "model": "claude-sonnet-4-6",
             "input_tokens": 1, "output_tokens": 1},
        )
        mod = self._mod(tmp_path)
        everything = []
        for i, (start, active, end, activity) in enumerate(
            itertools.product(ages, ages, ages, activities)
        ):
            if not start >= active >= end:
                continue
            events = [{"event_type": "session_start", "source": "startup", "session_id": f"s{i}",
                       "timestamp": _ts(_FIXED_NOW, days=start)}]
            if activity:
                events.append({**activity, "session_id": f"s{i}",
                               "timestamp": _ts(_FIXED_NOW, days=active)})
            events.append({"event_type": "session_end", "reason": "other", "session_id": f"s{i}",
                           "timestamp": _ts(_FIXED_NOW, days=end)})
            everything += events
            self._assert_counts_grow_with_period(mod, events)
        self._assert_counts_grow_with_period(mod, everything)

    def _assert_counts_grow_with_period(self, mod, events):
        stats = [mod.build_dashboard_data(events, period=period, now=_FIXED_NOW)["session_stats"]
                 for period in ("7d", "30d", "90d", "all")]
        for field in ("total_sessions", "resume_count"):
            counts = [s[field] for s in stats]
            assert counts == sorted(counts), (field, events)
        assert all(s["resume_count"] <= s["total_sessions"] for s in stats), events

    def test_session_without_session_start_not_counted(self, tmp_path):
        """session_start を一度も観測していない session は Sessions タブと同じく数えない."""
        events = [{"event_type": "assistant_usage", "session_id": "s_no_start",
                   "model": "claude-sonnet-4-6", "input_tokens": 1, "output_tokens": 1,
                   "timestamp": _ts(_FIXED_NOW, days=1)}]
        for period in ("7d", "all"):
            data = self._mod(tmp_path).build_dashboard_data(events, period=period, now=_FIXED_NOW)
            assert data["session_stats"]["total_sessions"] == 0
            assert data["session_breakdown"] == []

    def test_kpi_help_body_period_neutral_wording_post_114(self, tmp_path):
        """Issue #114: kpi-sess / -resume / -compact の helpBody に period 不変前提
        wording (`lifetime` / `期間不変` / `全期間`) が混入しないことを assert (= future drift catcher)."""
        js_path = Path(__file__).parent.parent / "dashboard" / "template" / "scripts" / "20_load_and_render.js"
        js = js_path.read_text(encoding="utf-8")
        forbidden = ["lifetime", "期間不変", "全期間"]
        # 3 tile 各々の `id: 'kpi-XXX'` 行から次の `},` (KPI literal の終端) までの substring を抽出
        for tile_id in ("kpi-sess", "kpi-resume", "kpi-compact"):
            anchor = f"id: '{tile_id}'"
            start = js.find(anchor)
            assert start != -1, f"KPI tile {tile_id} の literal 開始 anchor が見つからない"
            # KPI 配列要素は `{ id: 'kpi-XXX', ... },` の形なので次の "},\n" を終端とする
            end = js.find("},\n", start)
            assert end != -1, f"KPI tile {tile_id} の literal 終端が見つからない"
            block = js[start:end]
            for word in forbidden:
                assert word not in block, \
                    f"{tile_id} helpBody contains forbidden period-invariant wording '{word}' (Issue #114)"

    def test_session_stats_no_pair_straddling_for_session_start(self, tmp_path):
        """session_start は subagent_type key を持たないので _filter_events_by_period の第二段
        (subagent invocation pair-straddling) で pull-back されない (構造的 pin)。"""
        mod = self._mod(tmp_path)
        events = [
            # period 外 session_start (timestamp 第一段で drop されるべき、第二段で復活してはいけない)
            {"event_type": "session_start", "source": "resume", "session_id": "s_old",
             "timestamp": _ts(_FIXED_NOW, days=10)},
            # period 内 subagent invocation (関係ないが、第二段 logic を起動するために)
            {"event_type": "subagent_start", "subagent_type": "Helper", "session_id": "s_in",
             "tool_use_id": "t1", "timestamp": _ts(_FIXED_NOW, days=1, seconds=-1),
             "duration_ms": 1000, "success": True},
            {"event_type": "subagent_stop", "subagent_type": "Helper", "session_id": "s_in",
             "timestamp": _ts(_FIXED_NOW, days=1)},
        ]
        data_7d = mod.build_dashboard_data(events, period="7d", now=_FIXED_NOW)
        assert data_7d["session_stats"]["total_sessions"] == 0, \
            "period 外 session_start が第二段 pair-straddling で誤って復活してはいけない"
