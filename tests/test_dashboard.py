"""tests/test_dashboard.py — dashboard/server.py のテスト

Phase A (Issue #19) のライブダッシュボード基盤テストは `test_dashboard_live.py` に切り出した。
このファイルは v0.3 までの集計・レンダリング・HTTP エンドポイント既存テストを保持する。
"""
# pylint: disable=line-too-long
import importlib.util
import json
import os
import socketserver
import threading
import urllib.request
from pathlib import Path

_DASHBOARD_PATH = Path(__file__).parent.parent / "dashboard" / "server.py"


def load_dashboard_module(usage_jsonl: Path, alerts_jsonl: Path | None = None):
    """USAGE_JSONL をパッチした状態で dashboard モジュールを読み込む。"""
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


def write_events(path: Path, events: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev) + "\n")


def start_server_in_thread(server) -> threading.Thread:
    """サーバーをデーモンスレッドで起動する共通ヘルパ (Issue #28)。

    test_dashboard_live.py / test_dashboard_sse.py から再利用する。
    """
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return t


class TestBuildDashboardData:
    def test_empty_events_returns_valid_structure(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        data = mod.build_dashboard_data([])
        assert data["total_events"] == 0
        assert data["skill_ranking"] == []
        assert data["subagent_ranking"] == []
        assert data["daily_trend"] == []
        assert data["project_breakdown"] == []
        assert "last_updated" in data

    def test_total_events_count(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "skill_tool", "skill": "a", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:01:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        assert data["total_events"] == 2

    def test_total_events_excludes_session_housekeeping_events(self, tmp_path):
        """Codex round 8 P2: total_events / daily_trend / project_breakdown は
        usage 系 (skill_tool / user_slash_command / subagent_start) のみで集計し、
        session_start / notification / instructions_loaded / compact_* / subagent_stop は除外する。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "skill_tool", "skill": "a", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            # 以下はハウスキーピング系で集計対象外
            {"event_type": "session_start", "source": "startup", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:01+00:00"},
            {"event_type": "notification", "notification_type": "idle", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:02+00:00"},
            {"event_type": "instructions_loaded", "file_path": "/x", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:03+00:00"},
            {"event_type": "compact_start", "trigger": "auto", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:04+00:00"},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:05+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        assert data["total_events"] == 1
        assert data["daily_trend"] == [{"date": "2026-01-01", "count": 1}]
        assert data["project_breakdown"] == [{"project": "p", "count": 1}]

    def test_total_events_excludes_lifecycle_start_to_avoid_double_count(self, tmp_path):
        """Codex round 9 P2: subagent_lifecycle_start は subagent_start (PostToolUse 由来) と
        ペアで発火しうるため、total_events / daily_trend / project_breakdown では除外する。
        集計の正規ソースは subagent_start のみ。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            # 1 invocation で両方の hook が発火（実機の標準動作）
            {"event_type": "subagent_start", "subagent_type": "Explore", "tool_use_id": "toolu_a", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00.500000+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        # subagent_ranking は invocation 単位 dedup で 1
        item = next(i for i in data["subagent_ranking"] if i["name"] == "Explore")
        assert item["count"] == 1
        # total_events / daily / projects も 1 で揃える（lifecycle_start を二重カウントしない）
        assert data["total_events"] == 1
        assert data["daily_trend"] == [{"date": "2026-01-01", "count": 1}]
        assert data["project_breakdown"] == [{"project": "p", "count": 1}]

    def test_total_events_includes_lifecycle_only_invocations(self, tmp_path):
        """Codex round 10 P2: PostToolUse(Task|Agent) が発火しない環境では subagent_lifecycle_start が
        invocation を表すため、total_events / daily_trend / project_breakdown にも 1 件として
        反映する（subagent_ranking と headline メトリクスを一致させる）。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:01:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = next(i for i in data["subagent_ranking"] if i["name"] == "Explore")
        assert item["count"] == 2
        # ranking と総数・日別・プロジェクト別が一致すること
        assert data["total_events"] == 2
        assert data["daily_trend"] == [{"date": "2026-01-01", "count": 2}]
        assert data["project_breakdown"] == [{"project": "p", "count": 2}]

    def test_total_events_disjoint_start_fail_plus_lifecycle_only(self, tmp_path):
        """Codex round 10 P2: invocation A (start fail のみ) と invocation B (lifecycle のみ) が
        独立に存在するケースで、headline メトリクスにも 2 invocation として反映する。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            # invocation A: PostToolUse 起動失敗、SubagentStop なし
            {"event_type": "subagent_start", "subagent_type": "Explore", "success": False, "tool_use_id": "toolu_a", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            # invocation B: PostToolUse 発火せず lifecycle のみ → SubagentStop で成功
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:05+00:00"},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "success": True, "duration_ms": 30000, "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:35+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = next(i for i in data["subagent_ranking"] if i["name"] == "Explore")
        assert item["count"] == 2
        assert data["total_events"] == 2
        assert data["daily_trend"] == [{"date": "2026-01-01", "count": 2}]
        assert data["project_breakdown"] == [{"project": "p", "count": 2}]

    def test_skill_ranking_sorted_by_count(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "skill_tool", "skill": "commit", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "skill_tool", "skill": "commit", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:01:00+00:00"},
            {"event_type": "skill_tool", "skill": "review", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:02:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        assert data["skill_ranking"][0]["name"] == "commit"
        assert data["skill_ranking"][0]["count"] == 2
        assert data["skill_ranking"][1]["name"] == "review"
        assert data["skill_ranking"][1]["count"] == 1

    def test_skill_ranking_includes_user_slash_command(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "user_slash_command", "skill": "/insights", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "skill_tool", "skill": "commit", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:01:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        names = [r["name"] for r in data["skill_ranking"]]
        assert "/insights" in names
        assert "commit" in names

    def test_subagent_ranking_sorted_by_count(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:01:00+00:00"},
            {"event_type": "subagent_start", "subagent_type": "Plan", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:02:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        assert data["subagent_ranking"][0]["name"] == "Explore"
        assert data["subagent_ranking"][0]["count"] == 2
        assert data["subagent_ranking"][1]["name"] == "Plan"
        assert data["subagent_ranking"][1]["count"] == 1

    def test_daily_trend_grouped_by_date_sorted_desc(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "skill_tool", "skill": "a", "project": "p", "session_id": "s", "timestamp": "2026-01-02T10:00:00+00:00"},
            {"event_type": "skill_tool", "skill": "b", "project": "p", "session_id": "s", "timestamp": "2026-01-01T15:00:00+00:00"},
            {"event_type": "skill_tool", "skill": "c", "project": "p", "session_id": "s", "timestamp": "2026-01-01T10:00:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        assert data["daily_trend"][0] == {"date": "2026-01-02", "count": 1}
        assert data["daily_trend"][1] == {"date": "2026-01-01", "count": 2}

    def test_daily_trend_excludes_events_without_timestamp(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "skill_tool", "skill": "a", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "skill_tool", "skill": "b", "project": "p", "session_id": "s"},
        ]
        data = mod.build_dashboard_data(events)
        assert len(data["daily_trend"]) == 1
        assert data["daily_trend"][0]["count"] == 1

    def test_health_alerts_empty_when_no_file(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl",
                                    alerts_jsonl=tmp_path / "nonexistent_alerts.jsonl")
        data = mod.build_dashboard_data([])
        assert "health_alerts" in data
        assert data["health_alerts"] == []

    def test_health_alerts_returned_in_data(self, tmp_path):
        alerts_file = tmp_path / "health_alerts.jsonl"
        alert = {
            "timestamp": "2026-03-01T10:00:00+00:00",
            "session_id": "sess-abc",
            "missing_count": 3,
            "missing_types": ["subagent_start"],
        }
        alerts_file.write_text(json.dumps(alert) + "\n", encoding="utf-8")

        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl",
                                    alerts_jsonl=alerts_file)
        data = mod.build_dashboard_data([])
        assert len(data["health_alerts"]) == 1
        assert data["health_alerts"][0]["session_id"] == "sess-abc"
        assert data["health_alerts"][0]["missing_count"] == 3

    def test_health_alerts_capped_at_max(self, tmp_path):
        """アラートが MAX_ALERTS(50) 件を超えたとき最新50件のみ返す"""
        alerts_file = tmp_path / "health_alerts.jsonl"
        alerts = [
            {"timestamp": f"2026-03-{i:02d}T10:00:00+00:00",
             "session_id": f"sess-{i:03d}",
             "missing_count": 1,
             "missing_types": ["subagent_start"]}
            for i in range(1, 61)  # 60件書く
        ]
        alerts_file.write_text("\n".join(json.dumps(a) for a in alerts) + "\n", encoding="utf-8")

        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl",
                                    alerts_jsonl=alerts_file)
        data = mod.build_dashboard_data([])
        # 最新50件のみ（末尾50件 = sess-011 〜 sess-060）
        assert len(data["health_alerts"]) == 50
        assert data["health_alerts"][0]["session_id"] == "sess-011"
        assert data["health_alerts"][-1]["session_id"] == "sess-060"

    def test_html_template_has_xss_escape_for_user_strings(self, tmp_path):
        """ユーザー入力文字列（skill 名 / プロジェクト名）は必ず esc() を通すこと。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        assert "function esc(s)" in template
        # ranking 行 + project legend で esc() 通過
        assert "esc(it.name)" in template
        assert "esc(p.project)" in template

    def test_ranking_uses_inline_gauge_layout(self, tmp_path):
        """ランキングは行内に gauge-bar を持つレイアウト（旧 v0.2 の固定幅 bar-track ではない）。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        assert "gauge-bar" in template
        assert "rank-row" in template
        assert "width: 130px" not in template

    def test_project_breakdown_sorted_by_count(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "skill_tool", "skill": "a", "project": "proj-a", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "skill_tool", "skill": "b", "project": "proj-a", "session_id": "s", "timestamp": "2026-01-01T00:01:00+00:00"},
            {"event_type": "subagent_start", "subagent_type": "Explore", "project": "proj-b", "session_id": "s", "timestamp": "2026-01-01T00:02:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        assert data["project_breakdown"][0] == {"project": "proj-a", "count": 2}
        assert data["project_breakdown"][1] == {"project": "proj-b", "count": 1}

    # Issue #81 — Overview KPI counter uncap
    # `skill_kinds_total` / `subagent_kinds_total` / `project_total` は **TOP_N=10 cap が効かない** 全件 unique 数。
    # 既存 `*_ranking` / `project_breakdown` 配列は引き続き上位 10 件 cap (UI 表示専用)。
    def test_skill_kinds_total_counts_all_unique_skills_beyond_cap(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "skill_tool", "skill": f"s{i:02d}", "project": "p", "session_id": "s", "timestamp": f"2026-01-01T00:{i:02d}:00+00:00"}
            for i in range(1, 13)  # 12 unique skills (cap=10 を超える)
        ]
        data = mod.build_dashboard_data(events)
        assert len(data["skill_ranking"]) == 10  # cap 据え置き
        assert data["skill_kinds_total"] == 12   # 全件 unique

    def test_skill_kinds_total_includes_user_slash_command(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "skill_tool", "skill": "a", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "user_slash_command", "skill": "/b", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:01:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        assert data["skill_kinds_total"] == 2

    def test_subagent_kinds_total_counts_all_unique_subagents_beyond_cap(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        types = ["Explore", "Plan", "Codex", "Researcher", "Writer", "Reviewer", "Tester", "Builder", "Auditor", "Critic", "Debugger"]
        assert len(types) == 11
        events = [
            {"event_type": "subagent_start", "subagent_type": t, "tool_use_id": f"toolu_{i}", "project": "p", "session_id": "s", "timestamp": f"2026-01-01T00:{i:02d}:00+00:00"}
            for i, t in enumerate(types, start=1)
        ]
        data = mod.build_dashboard_data(events)
        assert len(data["subagent_ranking"]) == 10
        assert data["subagent_kinds_total"] == 11

    def test_subagent_kinds_total_counts_type_not_invocation(self, tmp_path):
        """type-level dedup pin: 同 type を別 session で 3 invocation 走っても unique kind は 1。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "tool_use_id": "toolu_a", "project": "p", "session_id": "s1", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_start", "subagent_type": "Explore", "tool_use_id": "toolu_b", "project": "p", "session_id": "s2", "timestamp": "2026-01-01T00:01:00+00:00"},
            {"event_type": "subagent_start", "subagent_type": "Explore", "tool_use_id": "toolu_c", "project": "p", "session_id": "s3", "timestamp": "2026-01-01T00:02:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        assert data["subagent_kinds_total"] == 1

    def test_subagent_kinds_total_one_invocation_paired(self, tmp_path):
        """invocation-merge window pin: subagent_start + subagent_lifecycle_start が
        INVOCATION_MERGE_WINDOW_SECONDS 内なら 1 invocation 扱い、unique type 数も 1。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "tool_use_id": "toolu_a", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00.500000+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        assert data["subagent_kinds_total"] == 1

    def test_project_total_counts_all_unique_projects_beyond_cap(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "skill_tool", "skill": "a", "project": f"proj-{i:02d}", "session_id": "s", "timestamp": f"2026-01-01T00:{i:02d}:00+00:00"}
            for i in range(1, 14)  # 13 unique projects
        ]
        data = mod.build_dashboard_data(events)
        assert len(data["project_breakdown"]) == 10
        assert data["project_total"] == 13

    def test_project_total_excludes_housekeeping_events(self, tmp_path):
        """`project_total` は `_filter_usage_events` 後の events からのみカウント。
        session_start / notification 系の project は数えない。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "skill_tool", "skill": "a", "project": "p1", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "session_start", "source": "startup", "project": "p2", "session_id": "s", "timestamp": "2026-01-01T00:00:01+00:00"},
            {"event_type": "notification", "notification_type": "idle", "project": "p3", "session_id": "s", "timestamp": "2026-01-01T00:00:02+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        assert data["project_total"] == 1

    def test_kinds_totals_zero_for_empty_events(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        data = mod.build_dashboard_data([])
        assert data["skill_kinds_total"] == 0
        assert data["subagent_kinds_total"] == 0
        assert data["project_total"] == 0

    def test_skill_ranking_still_capped_at_top_n_after_issue_81(self, tmp_path):
        """Cap regression guard: skill_kinds_total を生やしたあとも skill_ranking は TOP_N cap のまま。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "skill_tool", "skill": f"s{i:02d}", "project": "p", "session_id": "s", "timestamp": f"2026-01-01T00:{i:02d}:00+00:00"}
            for i in range(1, 13)
        ]
        data = mod.build_dashboard_data(events)
        assert len(data["skill_ranking"]) == mod.TOP_N

    def test_skill_kinds_total_matches_aggregate_skills_when_below_cap(self, tmp_path):
        """Drift guard: cap 未満では `skill_kinds_total` と `skill_ranking` の長さが一致。
        将来 aggregate_skills の filter と新 set の filter が drift しないことを pin。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "skill_tool", "skill": f"s{i:02d}", "project": "p", "session_id": "s", "timestamp": f"2026-01-01T00:{i:02d}:00+00:00"}
            for i in range(1, 6)  # 5 unique (cap 未満)
        ]
        data = mod.build_dashboard_data(events)
        assert data["skill_kinds_total"] == len(data["skill_ranking"]) == 5

    def test_subagent_kinds_total_matches_aggregate_subagents_when_below_cap(self, tmp_path):
        """Drift guard: cap 未満では `subagent_kinds_total` と `subagent_ranking` の長さが一致。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        types = ["Explore", "Plan", "Codex", "Researcher", "Writer"]  # 5 (cap 未満)
        events = [
            {"event_type": "subagent_start", "subagent_type": t, "tool_use_id": f"toolu_{i}", "project": "p", "session_id": "s", "timestamp": f"2026-01-01T00:{i:02d}:00+00:00"}
            for i, t in enumerate(types, start=1)
        ]
        data = mod.build_dashboard_data(events)
        assert data["subagent_kinds_total"] == len(data["subagent_ranking"]) == 5

    def test_project_total_matches_project_breakdown_when_below_cap(self, tmp_path):
        """Drift guard: cap 未満では `project_total` と `project_breakdown` の長さが一致。
        `_filter_usage_events` の filter 慣習が両者で揃っていることを pin。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "skill_tool", "skill": "a", "project": f"proj-{i:02d}", "session_id": "s", "timestamp": f"2026-01-01T00:{i:02d}:00+00:00"}
            for i in range(1, 6)  # 5 unique (cap 未満)
        ]
        data = mod.build_dashboard_data(events)
        assert data["project_total"] == len(data["project_breakdown"]) == 5


class TestSkillFailureStats:
    """Issue #8: skill_ranking に failure_count / failure_rate を含める"""

    def test_skill_ranking_includes_failure_count(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "skill_tool", "skill": "commit", "success": True, "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "skill_tool", "skill": "commit", "success": False, "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:01:00+00:00"},
            {"event_type": "skill_tool", "skill": "commit", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:02:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = data["skill_ranking"][0]
        assert item["name"] == "commit"
        assert item["count"] == 3
        assert item["failure_count"] == 1
        assert abs(item["failure_rate"] - (1 / 3)) < 1e-9

    def test_skill_ranking_failure_zero_when_no_failures(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "skill_tool", "skill": "review", "success": True, "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = data["skill_ranking"][0]
        assert item["failure_count"] == 0
        assert item["failure_rate"] == 0.0

    def test_user_slash_command_excluded_from_failure_stats(self, tmp_path):
        """user_slash_command は呼出元（ユーザー入力）なので failure 集計対象外"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "user_slash_command", "skill": "/insights", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = data["skill_ranking"][0]
        assert item["count"] == 1
        assert item["failure_count"] == 0


class TestSubagentFailureAndDurationStats:
    """Issue #8: subagent_ranking に failure_count / failure_rate / avg_duration_ms を含める"""

    def test_subagent_ranking_includes_failure_count(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "success": True, "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_start", "subagent_type": "Explore", "success": False, "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:01:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = data["subagent_ranking"][0]
        assert item["name"] == "Explore"
        assert item["count"] == 2
        assert item["failure_count"] == 1
        assert abs(item["failure_rate"] - 0.5) < 1e-9

    def test_subagent_ranking_avg_duration_from_subagent_stop(self, tmp_path):
        """subagent_stop の duration_ms を優先して平均を取る (2 invocation で平均値検証)"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "duration_ms": 1000, "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:10+00:00"},
            {"event_type": "subagent_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:01:00+00:00"},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "duration_ms": 3000, "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:01:20+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = data["subagent_ranking"][0]
        assert item["count"] == 2
        assert item["avg_duration_ms"] == 2000.0

    def test_subagent_ranking_avg_duration_falls_back_to_start(self, tmp_path):
        """subagent_stop に duration_ms が無い場合は subagent_start の duration_ms を使う"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "subagent_start", "subagent_type": "Plan", "duration_ms": 500, "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_start", "subagent_type": "Plan", "duration_ms": 1500, "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:01:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = data["subagent_ranking"][0]
        assert item["avg_duration_ms"] == 1000.0

    def test_subagent_ranking_avg_duration_none_when_unavailable(self, tmp_path):
        """duration_ms が一切無いときは None"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = data["subagent_ranking"][0]
        assert item["avg_duration_ms"] is None

    def test_subagent_lifecycle_start_does_not_inflate_count(self, tmp_path):
        """SubagentStart 経由の subagent_lifecycle_start は count に入らない（観測点一本化）"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "tool_use_id": "toolu_x", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:01+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = data["subagent_ranking"][0]
        assert item["count"] == 1

    def test_subagent_stop_does_not_inflate_count(self, tmp_path):
        """subagent_stop は count（起動回数）を増やさない"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "duration_ms": 1000, "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:10+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = data["subagent_ranking"][0]
        assert item["count"] == 1

    def test_failure_count_capped_by_count_when_both_events_fail(self, tmp_path):
        """1 invocation の起動失敗 (PostToolUseFailure) と実行失敗 (SubagentStop) が
        重複しても failure_rate は 100% を超えない（count cap）"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "success": False, "tool_use_id": "toolu_x", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "success": False, "subagent_id": "agent_x", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:10+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = data["subagent_ranking"][0]
        assert item["count"] == 1
        assert item["failure_count"] == 1
        assert item["failure_rate"] == 1.0

    def test_failures_from_distinct_invocations_summed(self, tmp_path):
        """別 invocation の失敗を区別: 起動失敗 1 件 + 別 invocation の実行失敗 1 件 = 計 2 件"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            # invocation A: 起動失敗
            {"event_type": "subagent_start", "subagent_type": "Explore", "success": False, "tool_use_id": "toolu_a", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            # invocation B: 起動成功 → 実行失敗
            {"event_type": "subagent_start", "subagent_type": "Explore", "tool_use_id": "toolu_b", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:01:00+00:00"},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "success": False, "subagent_id": "agent_b", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:01:30+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = data["subagent_ranking"][0]
        assert item["count"] == 2
        assert item["failure_count"] == 2
        assert item["failure_rate"] == 1.0

    def test_duration_fallback_is_per_invocation_not_per_type(self, tmp_path):
        """Codex round 5 P2: 同じ subagent_type で stop ありと stop 無しが混在しても
        stop 無し invocation の start.duration_ms を捨てない。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            # invocation A: stop 有り（end-to-end 1000ms）
            {"event_type": "subagent_start", "subagent_type": "Explore", "duration_ms": 50, "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "duration_ms": 1000, "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:01+00:00"},
            # invocation B: stop 無し（start.duration_ms 3000ms にフォールバック）
            {"event_type": "subagent_start", "subagent_type": "Explore", "duration_ms": 3000, "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:02+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = data["subagent_ranking"][0]
        # per-invocation fallback: A=1000 (stop), B=3000 (start) → avg 2000
        # 旧実装の type 単位 or fallback だと A の stop だけが残り B の start を捨てる → 1000 になる
        assert item["avg_duration_ms"] == 2000.0

    def test_count_falls_back_to_lifecycle_start_when_post_tool_use_missing(self, tmp_path):
        """Codex round 5 P1 (Finding 1): PostToolUse(Task|Agent) が発火しない環境では
        SubagentStart 由来の subagent_lifecycle_start を count にフォールバックさせる。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:01:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        assert any(item["name"] == "Explore" for item in data["subagent_ranking"])
        item = next(i for i in data["subagent_ranking"] if i["name"] == "Explore")
        assert item["count"] == 2

    def test_count_does_not_double_count_when_both_subagent_start_and_lifecycle_start_present(self, tmp_path):
        """両方発火する環境では PostToolUse 経由の subagent_start を優先（count = max）"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "tool_use_id": "toolu_a", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:01+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = data["subagent_ranking"][0]
        assert item["count"] == 1

    def test_count_uses_invocation_merge_when_post_tool_use_partial_in_bucket(self, tmp_path):
        """Codex round 6/7 P1: PostToolUse が flaky な場合、timestamp 近接の start+lifecycle は
        同一 invocation、離れた lifecycle は別 invocation として数える。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            # invocation A: PostToolUse + SubagentStart 両方発火（1 秒以内 → 同一 invocation 扱い）
            {"event_type": "subagent_start", "subagent_type": "Explore", "tool_use_id": "toolu_a", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00.500000+00:00"},
            # invocation B: PostToolUse 発火せず lifecycle のみ
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:01:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = data["subagent_ranking"][0]
        # invocation A (start + lifecycle 同一) + invocation B (lifecycle 単独) = 2
        assert item["count"] == 2

    def test_disjoint_start_and_lifecycle_are_separate_invocations(self, tmp_path):
        """Codex round 7 P1: 同 bucket で start のみ invocation と lifecycle のみ invocation が
        時系列で独立に存在する場合、max(1,1)=1 で潰さず 2 invocation として数える"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            # invocation A: PostToolUse 発火、起動失敗 → SubagentStop なし
            {"event_type": "subagent_start", "subagent_type": "Explore", "success": False, "tool_use_id": "toolu_a", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            # invocation B: PostToolUse 発火せず、SubagentStart 経由のみ → SubagentStop で成功 30 秒
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:05+00:00"},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "success": True, "duration_ms": 30000, "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:35+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = data["subagent_ranking"][0]
        assert item["count"] == 2
        assert item["failure_count"] == 1
        assert abs(item["failure_rate"] - 0.5) < 1e-9
        assert item["avg_duration_ms"] == 30000.0

    def test_lifecycle_only_bucket_picks_up_stop_failure_and_duration(self, tmp_path):
        """Codex round 6 P1-B: lifecycle-only バケットでも stop の success/duration を集計する"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "success": False, "duration_ms": 1000, "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:10+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = data["subagent_ranking"][0]
        assert item["count"] == 1
        assert item["failure_count"] == 1
        assert item["avg_duration_ms"] == 1000.0

    def test_failure_count_invocation_pairing_mixed_mode(self, tmp_path):
        """Codex round 4 P1: mixed mode で invocation 単位 dedup が効く。
        3 invocations:
        - A: start fail + stop fail（同 invocation の重複発火）
        - B: stop fail のみ
        - C: 成功
        真の failed invocations = 2 (A と B)"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            # A: 起動失敗 + その後 stop も failure（仕様外だが防御）
            {"event_type": "subagent_start", "subagent_type": "Plan", "success": False, "tool_use_id": "toolu_a", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_stop", "subagent_type": "Plan", "success": False, "subagent_id": "agent_a", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:10+00:00"},
            # B: 起動成功 → 実行失敗
            {"event_type": "subagent_start", "subagent_type": "Plan", "tool_use_id": "toolu_b", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:01:00+00:00"},
            {"event_type": "subagent_stop", "subagent_type": "Plan", "success": False, "subagent_id": "agent_b", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:01:30+00:00"},
            # C: 起動成功 → 実行成功
            {"event_type": "subagent_start", "subagent_type": "Plan", "tool_use_id": "toolu_c", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:02:00+00:00"},
            {"event_type": "subagent_stop", "subagent_type": "Plan", "success": True, "subagent_id": "agent_c", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:02:30+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = data["subagent_ranking"][0]
        assert item["count"] == 3
        assert item["failure_count"] == 2
        assert abs(item["failure_rate"] - (2 / 3)) < 1e-9

    def test_subagent_stop_failure_counted(self, tmp_path):
        """subagent_stop の success: false も failure_count に加算する"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "subagent_start", "subagent_type": "Explore", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "subagent_stop", "subagent_type": "Explore", "success": False, "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:10+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        item = data["subagent_ranking"][0]
        assert item["count"] == 1
        assert item["failure_count"] == 1


class TestSessionStats:
    """Issue #9: セッション・コンテキスト・摩擦サマリ"""

    def test_session_stats_counts_sessions(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "session_start", "source": "startup", "session_id": "s1", "project": "p", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "session_start", "source": "resume", "session_id": "s2", "project": "p", "timestamp": "2026-01-02T00:00:00+00:00"},
            {"event_type": "session_start", "source": "resume", "session_id": "s3", "project": "p", "timestamp": "2026-01-03T00:00:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        s = data["session_stats"]
        assert s["total_sessions"] == 3
        assert s["resume_count"] == 2
        assert abs(s["resume_rate"] - (2 / 3)) < 1e-9

    def test_session_stats_counts_restarted_session_once(self, tmp_path):
        """同じ session_id の resume / compact は session を増やさない (Issue #148)"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "session_start", "source": source, "session_id": sid, "project": "p",
             "timestamp": f"2026-01-01T0{hour}:00:00+00:00"}
            for hour, (sid, source) in enumerate([
                ("s1", "startup"), ("s1", "resume"), ("s1", "resume"), ("s1", "compact"),
                ("s2", "clear"), ("s2", "compact"),
                ("s3", "fork"),
            ])
        ]
        s = mod.build_dashboard_data(events)["session_stats"]
        assert s["total_sessions"] == 3
        assert s["resume_count"] == 1
        assert abs(s["resume_rate"] - (1 / 3)) < 1e-9

    def test_session_stats_ignores_session_start_without_session_id(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "session_start", "source": "resume", "session_id": "", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "session_start", "source": "resume", "timestamp": "2026-01-01T00:00:00+00:00"},
        ]
        s = mod.build_dashboard_data(events)["session_stats"]
        assert s["total_sessions"] == 0
        assert s["resume_count"] == 0

    def test_total_sessions_matches_compact_histogram_total(self, tmp_path):
        """session 数と compact histogram の合計が同じ母集団になる (Issue #148)"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "session_start", "source": "startup", "session_id": "s1", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "compact_start", "trigger": "auto", "session_id": "s1", "timestamp": "2026-01-01T01:00:00+00:00"},
            {"event_type": "session_start", "source": "compact", "session_id": "s1", "timestamp": "2026-01-01T01:00:01+00:00"},
            {"event_type": "session_start", "source": "clear", "session_id": "s2", "timestamp": "2026-01-01T02:00:00+00:00"},
            {"event_type": "session_start", "source": "startup", "session_id": "", "timestamp": "2026-01-01T03:00:00+00:00"},
            {"event_type": "compact_start", "trigger": "auto", "session_id": "s_no_start", "timestamp": "2026-01-01T04:00:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        assert data["session_stats"]["total_sessions"] == 2
        assert sum(data["compact_density"]["histogram"].values()) == 2

    def test_session_stats_zero_when_no_sessions(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        data = mod.build_dashboard_data([])
        s = data["session_stats"]
        assert s["total_sessions"] == 0
        assert s["resume_count"] == 0
        assert s["resume_rate"] == 0.0
        assert s["compact_count"] == 0
        assert s["permission_prompt_count"] == 0

    def test_session_stats_compact_count(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "compact_start", "trigger": "auto", "session_id": "s1", "project": "p", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "compact_end", "trigger": "auto", "session_id": "s1", "project": "p", "timestamp": "2026-01-01T00:00:10+00:00"},
            {"event_type": "compact_start", "trigger": "manual", "session_id": "s1", "project": "p", "timestamp": "2026-01-01T01:00:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        # compact_start のみカウント（pair で重複しない）
        assert data["session_stats"]["compact_count"] == 2

    def test_session_stats_permission_prompt_count(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "notification", "notification_type": "permission_prompt", "session_id": "s1", "project": "p", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "notification", "notification_type": "idle_prompt", "session_id": "s1", "project": "p", "timestamp": "2026-01-01T00:01:00+00:00"},
            {"event_type": "notification", "notification_type": "permission_prompt", "session_id": "s1", "project": "p", "timestamp": "2026-01-01T00:02:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        # permission_prompt のみカウント
        assert data["session_stats"]["permission_prompt_count"] == 2

    def test_session_stats_permission_prompt_accepts_short_form(self, tmp_path):
        """公式 hooks 仕様の短縮形 'permission' も permission_prompt と同じくカウント対象"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = [
            {"event_type": "notification", "notification_type": "permission", "session_id": "s1", "project": "p", "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "notification", "notification_type": "permission_prompt", "session_id": "s1", "project": "p", "timestamp": "2026-01-01T00:01:00+00:00"},
            {"event_type": "notification", "notification_type": "idle", "session_id": "s1", "project": "p", "timestamp": "2026-01-01T00:02:00+00:00"},
        ]
        data = mod.build_dashboard_data(events)
        assert data["session_stats"]["permission_prompt_count"] == 2


class TestHTTPEndpoints:
    def _start_server(self, mod):
        server = socketserver.TCPServer(("127.0.0.1", 0), mod.DashboardHandler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever)
        t.daemon = True
        t.start()
        return server, port

    def test_api_data_returns_json_with_correct_structure(self, tmp_path):
        usage_file = tmp_path / "usage.jsonl"
        write_events(usage_file, [
            {"event_type": "skill_tool", "skill": "commit", "project": "proj", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"},
        ])
        mod = load_dashboard_module(usage_file)
        server, port = self._start_server(mod)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/data") as resp:
                assert resp.status == 200
                assert "application/json" in resp.headers["Content-Type"]
                data = json.loads(resp.read())
                assert data["total_events"] == 1
                assert data["skill_ranking"][0]["name"] == "commit"
        finally:
            server.shutdown()
            server.server_close()

    def test_api_data_empty_when_no_file(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        server, port = self._start_server(mod)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/data") as resp:
                assert resp.status == 200
                data = json.loads(resp.read())
                assert data["total_events"] == 0
        finally:
            server.shutdown()
            server.server_close()

    def test_api_data_skips_invalid_json_lines(self, tmp_path):
        usage_file = tmp_path / "usage.jsonl"
        usage_file.write_text(
            '{"event_type": "skill_tool", "skill": "a", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"}\n'
            "not valid json\n"
            '{"event_type": "skill_tool", "skill": "b", "project": "p", "session_id": "s", "timestamp": "2026-01-01T00:01:00+00:00"}\n'
        )
        mod = load_dashboard_module(usage_file)
        server, port = self._start_server(mod)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/data") as resp:
                assert resp.status == 200
                data = json.loads(resp.read())
                assert data["total_events"] == 2
                names = [r["name"] for r in data["skill_ranking"]]
                assert "a" in names
                assert "b" in names
        finally:
            server.shutdown()
            server.server_close()

    def test_html_endpoint_returns_200(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        server, port = self._start_server(mod)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as resp:
                assert resp.status == 200
                assert "text/html" in resp.headers["Content-Type"]
                body = resp.read().decode("utf-8")
                assert "<!DOCTYPE html>" in body
        finally:
            server.shutdown()
            server.server_close()

    def test_html_endpoint_handles_any_path(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        server, port = self._start_server(mod)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/unknown") as resp:
                assert resp.status == 200
                assert "text/html" in resp.headers["Content-Type"]
        finally:
            server.shutdown()
            server.server_close()


class TestGraphDataTooltip:
    """Issue #17: sparkline と project stack のデータポイントに floating tooltip を追加。

    - sparkline の各 dot に hover で {date} / {events} を表示
    - stack の各 seg / legend に hover で {project} / {count} / {percent} を表示
    - native title= 属性は廃止（OS tooltip との重複表示を避ける）
    - 既存の `?` ヘルプポップアップとは視覚的に区別される
    """

    def test_template_has_data_tooltip_element(self, tmp_path):
        """共有 floating tooltip 要素 (#dataTooltip) が body に存在する。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        assert 'id="dataTooltip"' in template

    def test_template_has_data_tooltip_css(self, tmp_path):
        """data-tip 用の CSS クラス（.data-tip）が定義されている。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        assert ".data-tip" in template
        # fixed positioning でマウス追従できる
        assert "position: fixed" in template

    def test_data_tooltip_visually_distinct_from_help_pop(self, tmp_path):
        """データ tooltip は help-pop と別クラスで定義され、視覚的に区別できる。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        # help-pop と data-tip は別の class 名
        assert ".data-tip" in template
        assert ".help-pop" in template
        # data-tip は値中心なので mono フォントを使う
        assert "data-tip" in template

    def test_sparkline_dots_have_data_attributes(self, tmp_path):
        """sparkline の dot に data-tip="daily" + data-d / data-c が付与される。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        # JS の dots 生成箇所で data-tip="daily" を埋め込んでいる
        assert 'data-tip="daily"' in template
        assert "data-d=" in template
        assert "data-c=" in template

    def test_project_stack_has_data_attributes(self, tmp_path):
        """stack seg / legend の各行に data-tip="proj" + data-p / data-c / data-pct が付与される。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        assert 'data-tip="proj"' in template
        assert "data-p=" in template
        assert "data-pct=" in template

    def test_no_native_title_on_project_stack_segments(self, tmp_path):
        """seg と legend pn の native title= は削除済み（floating tooltip に置き換え）。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        # 削除前は `<div class="seg" title=` / `<div class="pn" title=` を含んでいた
        assert '<div class="seg" title=' not in template
        assert "class=\"seg\" title=" not in template
        assert "class=\"pn\" title=" not in template

    def test_data_tooltip_handler_attached(self, tmp_path):
        """delegated mouseover ハンドラで data-tip 要素を捕捉している。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        # mouseover/mousemove/mouseout のいずれか + data-tip セレクタ
        assert "mouseover" in template or "mouseenter" in template
        assert "mousemove" in template
        assert "[data-tip]" in template

    def test_data_tooltip_has_aria_label_for_accessibility(self, tmp_path):
        """hover 対象要素に aria-label を付与（最低限のキーボード/SR 対応）。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        # ranking 系（既存の `title=` 付き）はスコープ外。daily / proj に aria-label を付ける
        assert "aria-label" in template


class TestSparklineWiderHoverBand:
    """Issue #50: 日別利用件数推移の hover 判定領域拡張 + 値 0 の日も tooltip 表示。

    旧仕様では `<circle class="dot-hit" r="6">` のみが hover 対象だったため
    判定領域が狭く、また `if (d.count <= 0) return ''` で 0 件の日はそもそも
    レンダリングされず tooltip が出なかった。

    修正方針: 各日に対して全高 `<rect class="day-band">` を `data-tip="daily"`
    付きで配置し、0 件の日でも tooltip を出す。可視 dot は count>0 のみ残す
    （0 を可視化すると視覚的ノイズが大きいため）。
    """

    def test_sparkline_has_day_band_class(self, tmp_path):
        """sparkline に各日 1 つの全高 hit-band 要素 (.day-band) が存在する。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        assert 'class="day-band"' in template

    def test_sparkline_zero_count_day_emits_band(self, tmp_path):
        """`d.count <= 0` で band を return '' する旧スキップが残っていない。

        従来の dots 生成にあった早期 return ('') の文字列が、新しい band 生成
        パスから取り除かれていることを構造的にチェックする。
        """
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        # bands の生成ブロックを抽出
        # `const bands = days.map(` を起点に、対応する `).join('');` までを取り出して
        # その中に「count <= 0 で空文字 return」の早期 return が無いことを確認する
        bands_start = template.find("const bands = days.map(")
        assert bands_start > 0, "bands generation block が見つからない"
        bands_end = template.find(").join('');", bands_start)
        assert bands_end > bands_start
        bands_block = template[bands_start:bands_end]
        # 早期 return が残っていない（dot 用 visible 早期 return と区別するため band ブロックのみ）
        assert "d.count <= 0" not in bands_block, (
            "band 生成ブロックに 0 件スキップが残っている (Issue #50)"
        )

    def test_sparkline_band_uses_full_chart_height(self, tmp_path):
        """band の height は SVG の chart 領域全体（ticks 部除く）をカバーする。

        旧: r=6 の circle → 直径 12px の hit area。
        新: y=0 〜 height=H-pad_y の rect → 130px+ の full-height 帯。
        """
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        # rect 生成は band 本体に含まれる
        bands_start = template.find("const bands = days.map(")
        bands_end = template.find(").join('');", bands_start)
        bands_block = template[bands_start:bands_end]
        assert "<rect" in bands_block
        # height は (H - pad_y) を使う（chart 下端まで）
        assert "H - pad_y" in bands_block or "(H-pad_y)" in bands_block.replace(" ", "")

    def test_sparkline_band_carries_data_tip_daily(self, tmp_path):
        """band は data-tip="daily" + data-d / data-c で tooltip 経由できる。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        bands_start = template.find("const bands = days.map(")
        bands_end = template.find(").join('');", bands_start)
        bands_block = template[bands_start:bands_end]
        assert 'data-tip="daily"' in bands_block
        assert "data-d=" in bands_block
        assert "data-c=" in bands_block

    def test_sparkline_visible_dot_still_skipped_for_zero(self, tmp_path):
        """可視 dot (r=1.7 円) は count>0 のみ。0 件の日に dot を打つと視覚ノイズ。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        # dots block には d.count <= 0 のスキップが残る（band と区別）
        dots_start = template.find("const dots = days.map(")
        assert dots_start > 0
        dots_end = template.find(").join('');", dots_start)
        dots_block = template[dots_start:dots_end]
        assert "d.count <= 0" in dots_block, (
            "可視 dot は count>0 のみ描画する想定（旧スキップを保持）"
        )


class TestRankingRowHover:
    """Issue #50: スキル利用 / サブエージェント呼び出しランキングのグラフ部分にも
    hover tooltip を出す。

    旧仕様では `.rn` に native `title=` 属性があるだけで、`.gauge-bar`（バー）
    や行全体には hover で出る情報が無かった。floating data-tip 経由で
    名前 + count + failure 率 + avg duration をリッチに表示する。
    """

    def _render_rank_body(self, template):
        """renderRank 関数の本体（function 開始 → 末尾の `}` まで）を抽出する。"""
        start = template.find("function renderRank(elId, items, kind)")
        assert start > 0, "renderRank 関数が見つからない"
        # 次の関数 (renderRank 直後の renderRank caller) までで打ち切る
        end = template.find("renderRank('skillBody'", start)
        assert end > start, "renderRank の終端マーカーが見つからない"
        return template[start:end]

    def test_rank_row_has_data_tip_rank(self, tmp_path):
        """rank-row に data-tip="rank" 属性が付く。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        body = self._render_rank_body(template)
        assert 'data-tip="rank"' in body, "renderRank 内に data-tip='rank' がない"

    def test_rank_row_carries_data_attributes(self, tmp_path):
        """rank-row に tooltip 用 data-name / data-c / data-kind が付く。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        body = self._render_rank_body(template)
        assert "data-name=" in body
        assert "data-c=" in body
        assert "data-kind=" in body

    def test_dtip_build_handles_rank_kind(self, tmp_path):
        """dtipBuild が kind === 'rank' を handle するブランチを持つ。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        build_idx = template.find("function dtipBuild")
        assert build_idx > 0
        # function 終わり ('}') までを抽出するのは雑だが、十分な範囲を切り出して確認
        snippet = template[build_idx:build_idx + 2000]
        assert "kind === 'rank'" in snippet, "dtipBuild に rank kind の分岐がない"

    def test_rank_row_drops_native_title(self, tmp_path):
        """`.rn` の native `title=` 属性は削除済み（floating tooltip と二重表示を回避）。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        # 旧コード: `'<div class="rn" title="' + esc(it.name) + '">'`
        assert "'<div class=\"rn\" title=\"'" not in template, (
            "rank-row .rn に native title= が残っている (Issue #50)"
        )


class TestHelpPopupOverflow:
    """Issue #41: 右端 KPI (PERMISSION GATE) の help-pop が data-place="right"
    のまま viewport 外に飛び出して横スクロールを誘発するバグへの対策。

    旧仕様では placePop の auto-flip (`data-place="left"` への切替) は **click 時のみ**
    呼ばれていた。hover 表示は CSS `:hover` で発火するため flip されず、初期描画 /
    SSE refresh / resize 後に右端 popup が overflow したままになっていた。

    修正方針:
      1. `placeAllPops()` 共通 helper で全 popup を walk して placePop を呼ぶ
      2. loadAndRender 末尾で呼ぶ（kpiRow dynamic re-render に追従）
      3. resize handler を `data-open="true"` フィルタ無しの全 popup 対象に変更
    """

    def test_template_defines_place_all_pops_helper(self, tmp_path):
        """placeAllPops() helper が定義されている。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        assert "function placeAllPops()" in template

    def test_resize_handler_replaces_all_popups(self, tmp_path):
        """resize handler は全 popup を再配置する（旧 data-open="true" フィルタを撤廃）。

        旧仕様では hover 経由で表示される popup は data-open 属性を持たないため
        resize 時に flip されず、viewport 縮小で右端 popup が overflow したままだった。
        """
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        resize_marker = "addEventListener('resize'"
        idx = template.find(resize_marker)
        assert idx > 0, "resize handler が見つからない"
        # resize handler の body は短いので 400 char で十分カバーできる
        snippet = template[idx:idx + 400]
        assert "placeAllPops" in snippet, "resize handler から placeAllPops が呼ばれていない"
        # 旧フィルタが残っていないこと
        assert ".help-pop[data-open=\"true\"]" not in snippet, (
            "resize handler 内に旧 data-open フィルタが残存している"
        )

    def test_initial_render_invokes_place_all_pops(self, tmp_path):
        """kpiRow render 後・loadAndRender 末尾までに placeAllPops が呼ばれる
        （dynamic re-render 後の再配置）。"""
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        template = mod._HTML_TEMPLATE
        kpi_idx = template.find("getElementById('kpiRow').innerHTML")
        assert kpi_idx > 0, "kpiRow render 箇所が見つからない"
        end_marker = template.find("// end loadAndRender", kpi_idx)
        assert end_marker > kpi_idx, "loadAndRender 末尾マーカーが見つからない"
        body = template[kpi_idx:end_marker]
        assert "placeAllPops()" in body, (
            "kpiRow render 後 / loadAndRender 末尾までに placeAllPops() の呼び出しがない"
        )


# Issue #123 Phase 1: dashboard/server.py を責務単位のサブモジュールへ分割する
# リファクタリングの characterization / regression ガード。

# `build_dashboard_data` が返す /api/data JSON のトップレベルキーと値の型。
# docs/spec/dashboard-api.md の "形" JSON ブロックと verbatim 突合した正典スナップショット。
# 分割で 1 キーでも漏れ / 型変化が起きたら検出する。
_DASHBOARD_DATA_SCHEMA = {
    "last_updated": str,
    "total_events": int,
    "skill_ranking": list,
    "subagent_ranking": list,
    "skill_kinds_total": int,
    "subagent_kinds_total": int,
    "project_total": int,
    "daily_trend": list,
    "project_breakdown": list,
    "hourly_heatmap": dict,
    "skill_cooccurrence": list,
    "project_skill_matrix": dict,
    "subagent_failure_trend": list,
    "permission_prompt_skill_breakdown": list,
    "permission_prompt_subagent_breakdown": list,
    "compact_density": dict,
    "session_stats": dict,
    "health_alerts": list,
    "skill_invocation_breakdown": list,
    "skill_lifecycle": list,
    "skill_hibernating": dict,
    "session_breakdown": list,
    "model_distribution": dict,
    "period_applied": str,
}


class TestBuildDashboardDataSchemaCharacterization:
    """`build_dashboard_data` のトップレベルキー集合 + 型を 1 箇所に固める (Issue #123 Step 1.1)。"""

    def _sample_events(self) -> list[dict]:
        return [
            {"event_type": "skill_tool", "skill": "commit", "project": "proj",
             "session_id": "s1", "timestamp": "2026-01-01T00:00:00+00:00", "success": True},
            {"event_type": "user_slash_command", "skill": "/codex-review", "project": "proj",
             "session_id": "s1", "timestamp": "2026-01-01T00:01:00+00:00"},
            {"event_type": "subagent_start", "subagent_type": "Explore", "project": "proj",
             "session_id": "s1", "timestamp": "2026-01-01T00:02:00+00:00"},
            {"event_type": "subagent_stop", "subagent_type": "Explore",
             "session_id": "s1", "timestamp": "2026-01-01T00:03:00+00:00"},
            {"event_type": "session_start", "session_id": "s1",
             "timestamp": "2026-01-01T00:00:00+00:00"},
            {"event_type": "compact_start", "session_id": "s1", "project": "proj",
             "timestamp": "2026-01-01T00:04:00+00:00"},
            {"event_type": "notification", "notification_type": "permission",
             "session_id": "s1", "timestamp": "2026-01-01T00:05:00+00:00"},
        ]

    def test_empty_events_key_set_matches_spec(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        data = mod.build_dashboard_data([])
        assert set(data.keys()) == set(_DASHBOARD_DATA_SCHEMA), (
            "build_dashboard_data のキー集合が docs/spec/dashboard-api.md と乖離"
        )

    def test_populated_events_key_set_and_types_match_spec(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        data = mod.build_dashboard_data(self._sample_events())
        assert set(data.keys()) == set(_DASHBOARD_DATA_SCHEMA)
        for key, expected_type in _DASHBOARD_DATA_SCHEMA.items():
            assert isinstance(data[key], expected_type), (
                f"{key} の型が {expected_type.__name__} でない: {type(data[key]).__name__}"
            )

    def test_period_toggle_key_set_stable(self, tmp_path):
        mod = load_dashboard_module(tmp_path / "nonexistent.jsonl")
        events = self._sample_events()
        for period in ("all", "7d", "30d", "90d", "bogus"):
            data = mod.build_dashboard_data(events, period=period)
            assert set(data.keys()) == set(_DASHBOARD_DATA_SCHEMA), (
                f"period={period} でキー集合が変動した"
            )


class TestDashboardPackageLayout:
    """server.py 分割後のサブモジュール import パスと公開シンボルを pin (Issue #123 Step 1.2)。"""

    # サブモジュール名 → そのモジュールが公開すべき代表シンボル。
    _EXPECTED_SYMBOLS = {
        "dashboard.config": (
            "DATA_FILE", "ALERTS_FILE", "SERVER_JSON_PATH",
            "PORT", "IDLE_SECONDS", "POLL_INTERVAL", "TOP_N",
            "_PERIOD_DELTAS", "_resolve_port",
        ),
        "dashboard.aggregate": (
            "load_events", "load_health_alerts",
            "aggregate_skills", "aggregate_subagents", "aggregate_daily",
            "aggregate_projects", "aggregate_hourly_heatmap",
            "aggregate_permission_breakdowns", "aggregate_session_stats",
            "_filter_events_by_period", "_filter_usage_events",
        ),
        "dashboard.api": ("build_dashboard_data",),
        "dashboard.render": (
            "render_static_html", "_HTML_TEMPLATE",
            "_concat_main_js", "_build_html_template",
        ),
        "dashboard.http_runtime": (
            "DashboardHandler", "DashboardServer", "create_server",
            "run", "main", "SSEClient",
        ),
    }

    def test_submodules_import_and_expose_symbols(self):
        import importlib

        for module_name, symbols in self._EXPECTED_SYMBOLS.items():
            mod = importlib.import_module(module_name)
            for symbol in symbols:
                assert hasattr(mod, symbol), (
                    f"{module_name} が {symbol} を公開していない"
                )

    def test_repeated_loads_stay_isolated(self, tmp_path):
        """複数回 load した shim module が互いの env override を踏まないことを pin。

        分割前の単一ファイル server.py は 1 load = 完全独立インスタンスだった。
        shim がサブモジュールを共有 (キャッシュ / importlib.reload) すると、後続
        load が先行 load の load_events / DATA_FILE を書き換える cross-load
        leakage が起きる (codex review #123 Round 1 P2)。
        """
        usage_a = tmp_path / "a.jsonl"
        usage_b = tmp_path / "b.jsonl"
        write_events(usage_a, [{"event_type": "skill_tool", "skill": "alpha",
                                "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"}])
        write_events(usage_b, [{"event_type": "skill_tool", "skill": "beta",
                                "session_id": "s", "timestamp": "2026-01-01T00:00:00+00:00"}])
        mod_a = load_dashboard_module(usage_a)
        mod_b = load_dashboard_module(usage_b)
        # 後発 mod_b を load した後でも mod_a は自分の env (usage_a) を読み続ける
        assert mod_a.DATA_FILE == usage_a
        assert mod_b.DATA_FILE == usage_b
        assert mod_a.load_events()[0]["skill"] == "alpha"
        assert mod_b.load_events()[0]["skill"] == "beta"

    def test_submodules_attached_to_dashboard_package(self):
        """`import dashboard.server` 後にサブモジュールが親パッケージ属性として引ける。

        spec_from_file_location 経由の shim load は通常 import 機構の親 setattr を
        バイパスするため、shim が明示結線する (codex review #123 Round 2 P2)。
        `import dashboard.server` は sys.modules を汚染し他テストの
        `from dashboard import server` を stale 化させるので、クリーンな
        interpreter を subprocess で起動して検証する。
        """
        import subprocess
        import sys

        repo_root = Path(__file__).parent.parent
        code = (
            "import dashboard.server\n"
            "import dashboard\n"
            "missing = [n for n in ('config', 'aggregate', 'render', 'api', 'http_runtime')\n"
            "           if not hasattr(dashboard, n)]\n"
            "assert not missing, f'親パッケージ属性として結線されていない: {missing}'\n"
            "_ = dashboard.config.DATA_FILE\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=repo_root, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr

