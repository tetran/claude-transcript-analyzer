"""tests/test_slash_command_names.py — 短縮入力した slash コマンドの集計名 (Issue #140)

LLM が `p:a` を 3 回、ユーザーが `/a` と打って `/p:a` を 2 回起動した記録を、
実 hook に作らせて、すべての読み手が同じ名前で集計することを固定する。
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from analyzer.slash_command import resolve_slash_commands  # noqa: E402
from archive_test_helpers import read_archive, read_hot_tier  # noqa: E402

RECORD_SKILL = PROJECT_ROOT / "hooks" / "record_skill.py"


def _payloads() -> list[dict]:
    common = {"session_id": "s1", "cwd": "/w/proj"}
    tool_calls = [
        {
            **common,
            "hook_event_name": "PostToolUse",
            "tool_name": "Skill",
            "tool_input": {"skill": "p:a"},
            "tool_use_id": f"toolu_{i}",
        }
        for i in range(3)
    ]
    slash_commands = [
        payload
        for prompt_id in ("p1", "p2")
        for payload in (
            {**common, "hook_event_name": "UserPromptSubmit", "prompt": "/a", "prompt_id": prompt_id},
            {
                **common,
                "hook_event_name": "UserPromptExpansion",
                "expansion_type": "slash_command",
                "command_name": "p:a",
                "prompt_id": prompt_id,
            },
        )
    ]
    return tool_calls + slash_commands


@pytest.fixture(name="usage_file")
def _usage_file(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "usage.jsonl"
    monkeypatch.setenv("USAGE_JSONL", str(path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.setenv("ARCHIVE_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.delenv("USAGE_JSONL_LOCK", raising=False)
    for payload in _payloads():
        subprocess.run(
            [sys.executable, str(RECORD_SKILL)],
            input=json.dumps(payload),
            text=True,
            check=True,
            env=os.environ.copy(),
        )
    return path


@pytest.fixture(name="dashboard_data")
def _dashboard_data(usage_file, monkeypatch) -> dict:
    from dashboard import aggregate
    from dashboard.api import build_dashboard_data

    monkeypatch.setattr(aggregate, "DATA_FILE", usage_file)
    return build_dashboard_data(aggregate.load_events())


@pytest.fixture(name="summary")
def _summary(usage_file, monkeypatch):
    from reports import summary

    monkeypatch.setattr(summary, "DATA_FILE", usage_file)
    return summary


class TestDashboard:
    def test_surface_counts_short_input_under_resolved_name(self, dashboard_data):
        assert dashboard_data["skill_invocation_breakdown"] == [
            {"skill": "p:a", "mode": "dual", "tool_count": 3, "slash_count": 2, "autonomy_rate": 0.6}
        ]

    def test_lifecycle_total_includes_short_input(self, dashboard_data):
        assert [(r["skill"], r["count_total"]) for r in dashboard_data["skill_lifecycle"]] == [
            ("p:a", 5)
        ]

    def test_ranking_uses_resolved_name(self, dashboard_data):
        assert [(r["name"], r["count"]) for r in dashboard_data["skill_ranking"]] == [
            ("p:a", 3),
            ("/p:a", 2),
        ]

    def test_project_matrix_uses_resolved_name(self, dashboard_data):
        assert sorted(dashboard_data["project_skill_matrix"]["skills"]) == ["/p:a", "p:a"]

    def test_pairs_are_not_counted_as_events(self, dashboard_data):
        assert dashboard_data["total_events"] == 5


class TestReports:
    def test_summary_uses_resolved_name(self, summary):
        assert summary.aggregate_skills(summary.load_events()) == {"p:a": 3, "/p:a": 2}


class TestArchive:
    def test_names_survive_the_move_to_archive(self, usage_file, summary, tmp_path, archive_module):
        before = summary.load_events()
        month = before[0]["timestamp"][:7]
        archive_module.run_archive(
            datetime.now(timezone.utc) + timedelta(days=400),
            archive_module._resolve_paths(),
            retention_days=180,
        )

        assert read_hot_tier(usage_file) == []
        archived = read_archive(tmp_path / "archive", month)
        assert [e["event_type"] for e in archived].count("slash_command_pair") == 2
        assert summary.load_events(include_archive=True) == before


class TestVerifySession:
    def _alerts_for(self, usage_file: Path, tmp_path: Path, slash_rows: int) -> list[dict]:
        from hooks import verify_session

        transcript = verify_session._transcript_path(tmp_path / "home", "/w/proj", "s1")
        transcript.parent.mkdir(parents=True)
        row = {
            "type": "user",
            "sessionId": "s1",
            "cwd": "/w/proj",
            "timestamp": "2026-01-01T00:00:00.000Z",
            "message": {"role": "user", "content": "<command-name>/p:a</command-name>"},
        }
        transcript.write_text((json.dumps(row) + "\n") * slash_rows, encoding="utf-8")
        alerts_file = tmp_path / "alerts.jsonl"
        verify_session.handle_stop("s1", "/w/proj", tmp_path / "home", usage_file, alerts_file)
        return read_hot_tier(alerts_file)

    def test_two_invocations_match_two_records(self, usage_file, tmp_path):
        assert self._alerts_for(usage_file, tmp_path, slash_rows=2) == []

    def test_pairs_do_not_hide_a_missing_record(self, usage_file, tmp_path):
        alerts = self._alerts_for(usage_file, tmp_path, slash_rows=3)
        assert [a["missing_types"] for a in alerts] == [["user_slash_command"]]


class TestResolveSlashCommands:
    def test_events_without_pairs_are_unchanged(self):
        events = [
            {"event_type": "user_slash_command", "skill": "/a", "session_id": "s", "timestamp": "t1"},
            {"event_type": "session_start", "session_id": "s", "timestamp": "t0"},
        ]
        assert resolve_slash_commands(events) == events

    def test_does_not_mutate_input(self):
        events = [
            {"event_type": "user_slash_command", "skill": "/a", "session_id": "s", "timestamp": "t1"},
            {
                "event_type": "slash_command_pair",
                "recorded_skill": "/a",
                "resolved_skill": "/p:a",
                "session_id": "s",
                "timestamp": "t1",
            },
        ]
        resolve_slash_commands(events)
        assert events[0]["skill"] == "/a"

    def test_same_short_name_in_other_session_is_not_renamed(self):
        """後方一致でまとめず、対応付けのある起動だけを読み替える"""
        other = {"event_type": "user_slash_command", "skill": "/a", "session_id": "x", "timestamp": "t1"}
        pair = {
            "event_type": "slash_command_pair",
            "recorded_skill": "/a",
            "resolved_skill": "/p:a",
            "session_id": "s",
            "timestamp": "t1",
        }
        assert resolve_slash_commands([other, pair]) == [other]
