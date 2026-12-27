"""tests/test_hook_handle_entrypoints.py — 読み取り済みの payload を受け取る `handle(data)` (Issue #86)

1 プロセスで複数の処理を続けて動かすには、stdin を読むのが 1 度だけでなければならない。
各 hook script の `handle(data)` が、stdin に触れずに `main()` と同じ処理をすることを確認する。
"""
import importlib
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

_HOOKS_DIR = Path(__file__).parent.parent / "hooks"
sys.path.insert(0, str(_HOOKS_DIR))

_URL = "http://127.0.0.1:54321"
_DASHBOARD_EVENTS = ("SessionStart", "UserPromptExpansion", "UserPromptSubmit", "PostToolUse")


class _UnreadableStdin:
    """触れた時点で失敗する stdin。黙って捨てる script もあるので、触れた記録も残す。"""

    def __init__(self):
        self.touched = False

    def __getattr__(self, name):
        self.touched = True
        raise AssertionError(f"stdin.{name} に触れた")


@pytest.fixture(autouse=True)
def _stdin_must_stay_untouched(monkeypatch):
    stdin = _UnreadableStdin()
    monkeypatch.setattr(sys, "stdin", stdin)
    yield
    assert not stdin.touched, "handle(data) が stdin を読んだ"


@pytest.fixture(name="usage_file")
def _usage_file_fixture(tmp_path, monkeypatch):
    usage_file = tmp_path / "usage.jsonl"
    monkeypatch.setenv("USAGE_JSONL_LOCK", str(tmp_path / "usage.jsonl.lock"))
    monkeypatch.setenv("HEALTH_ALERTS_JSONL", str(tmp_path / "health_alerts.jsonl"))
    return usage_file


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _payload(event_name: str, **fields) -> dict:
    return {"hook_event_name": event_name, "session_id": "s1", "cwd": "/x/proj", **fields}


class TestRecordingScripts:
    @pytest.mark.parametrize("script, payload, event_type", [
        ("record_skill", _payload("PostToolUse", tool_name="Skill", tool_input={"skill": "a"}), "skill_tool"),
        ("record_skill", _payload("PostToolUseFailure", tool_name="Skill", tool_input={"skill": "a"}), "skill_tool"),
        ("record_skill", _payload("UserPromptSubmit", prompt="/foo"), "user_slash_command"),
        ("record_skill",
         _payload("UserPromptExpansion", expansion_type="slash_command", command_name="foo"), "user_slash_command"),
        ("record_subagent",
         _payload("PostToolUse", tool_name="Agent", tool_input={"subagent_type": "Explore"}), "subagent_start"),
        ("record_subagent",
         _payload("PostToolUseFailure", tool_name="Task", tool_input={"subagent_type": "Explore"}), "subagent_start"),
        ("record_subagent", _payload("SubagentStart", agent_type="Explore"), "subagent_lifecycle_start"),
        ("record_subagent", _payload("SubagentStop", agent_type="Explore"), "subagent_stop"),
        ("record_session", _payload("SessionStart", source="startup"), "session_start"),
        ("record_session", _payload("SessionEnd", reason="other"), "session_end"),
    ])
    def test_records_the_given_payload(self, usage_file, monkeypatch, script, payload, event_type):
        module = importlib.import_module(script)
        monkeypatch.setattr(module, "DATA_FILE", usage_file)
        module.handle(payload)
        assert [e["event_type"] for e in _read_jsonl(usage_file)] == [event_type]

    @pytest.mark.parametrize("script", ["record_skill", "record_subagent", "record_session"])
    def test_ignores_events_it_does_not_handle(self, usage_file, monkeypatch, script):
        module = importlib.import_module(script)
        monkeypatch.setattr(module, "DATA_FILE", usage_file)
        module.handle(_payload("Bogus"))
        assert not usage_file.exists()


class TestVerifySession:
    @pytest.fixture(name="verify_session")
    def _verify_session_fixture(self, tmp_path, usage_file, monkeypatch):
        module = importlib.import_module("verify_session")
        monkeypatch.setattr(module, "DATA_FILE", usage_file)
        monkeypatch.setattr(module, "ALERTS_FILE", tmp_path / "health_alerts.jsonl")
        return module

    def test_records_an_alert_for_a_missing_event(self, tmp_path, verify_session):
        transcript = tmp_path / "t.jsonl"
        block = {"type": "tool_use", "name": "Skill", "input": {"skill": "a"}}
        transcript.write_text(json.dumps({
            "type": "assistant", "sessionId": "s1", "cwd": "/x/proj",
            "timestamp": "2026-03-01T10:00:00.000Z",
            "message": {"role": "assistant", "content": [block]},
        }) + "\n", encoding="utf-8")
        verify_session.handle(_payload("Stop", transcript_path=str(transcript)))
        alerts = _read_jsonl(tmp_path / "health_alerts.jsonl")
        assert [a["missing_types"] for a in alerts] == [["skill_tool"]]

    @pytest.mark.parametrize("payload, missing_field", [
        ({"transcript_path": "/x/t.jsonl"}, "session_id"),
        ({"session_id": "s1"}, "transcript_path"),
    ])
    def test_warns_about_a_missing_field(self, verify_session, capsys, payload, missing_field):
        verify_session.handle(payload)
        assert f"{missing_field} missing in payload" in capsys.readouterr().err


class TestRecordAssistantUsage:
    @pytest.fixture(name="record_assistant_usage")
    def _record_assistant_usage_fixture(self):
        return importlib.import_module("record_assistant_usage")

    def test_passes_the_payload_to_the_collector(self, record_assistant_usage):
        payload = _payload("Stop")
        with mock.patch.object(record_assistant_usage, "handle_stop") as collect:
            record_assistant_usage.handle(payload)
        collect.assert_called_once_with(payload)

    def test_does_not_raise(self, record_assistant_usage):
        """SystemExit も出さない: 続く処理や、前の処理の失敗を示す終了コードまで消してしまう。"""
        with mock.patch.object(record_assistant_usage, "handle_stop", side_effect=RuntimeError("boom")):
            record_assistant_usage.handle(_payload("Stop"))


class TestLaunchDashboard:
    @pytest.fixture(name="launch_dashboard")
    def _launch_dashboard_fixture(self, tmp_path, monkeypatch):
        module = importlib.import_module("launch_dashboard")
        monkeypatch.setattr(module, "SERVER_JSON_PATH", tmp_path / "server.json")
        monkeypatch.setattr(module, "SPAWN_WAIT_TIMEOUT_SECONDS", 0.05)
        return module

    @staticmethod
    def _spawn_that_writes_server_json(module):
        def spawn():
            module.SERVER_JSON_PATH.write_text(json.dumps({"pid": 12345, "url": _URL}), encoding="utf-8")
            return mock.Mock(pid=12345)
        return mock.patch.object(module, "_spawn_server", side_effect=spawn)

    @pytest.mark.parametrize("event", _DASHBOARD_EVENTS)
    def test_spawns_and_announces_the_url(self, launch_dashboard, capsys, event):
        with self._spawn_that_writes_server_json(launch_dashboard) as spawn:
            launch_dashboard.handle(_payload(event))
        spawn.assert_called_once_with()
        assert json.loads(capsys.readouterr().out) == {"systemMessage": f"📊 Dashboard: {_URL}"}

    @pytest.mark.parametrize("event", _DASHBOARD_EVENTS)
    def test_running_server_is_announced_only_on_session_start(self, launch_dashboard, capsys, event):
        launch_dashboard.SERVER_JSON_PATH.write_text(json.dumps({"pid": 1, "url": _URL}), encoding="utf-8")
        with mock.patch.object(launch_dashboard, "_server_is_alive", return_value=True), \
             mock.patch.object(launch_dashboard, "_healthz_ok", return_value=True), \
             mock.patch.object(launch_dashboard, "_spawn_server") as spawn:
            launch_dashboard.handle(_payload(event))
        spawn.assert_not_called()
        assert bool(capsys.readouterr().out) == (event == "SessionStart")

    @pytest.mark.parametrize("payload", [{}, {"hook_event_name": 42}, {"hook_event_name": "Bogus"}])
    def test_unknown_event_spawns_silently(self, launch_dashboard, capsys, payload):
        with self._spawn_that_writes_server_json(launch_dashboard) as spawn:
            launch_dashboard.handle(payload)
        spawn.assert_called_once_with()
        assert capsys.readouterr().out == ""

    def test_writes_the_event_name_to_the_debug_log(self, launch_dashboard, tmp_path, monkeypatch):
        log_path = tmp_path / "debug.jsonl"
        monkeypatch.setenv("DASHBOARD_DEBUG_HOOK_EVENT", "1")
        monkeypatch.setenv("DASHBOARD_DEBUG_HOOK_EVENT_PATH", str(log_path))
        with self._spawn_that_writes_server_json(launch_dashboard):
            launch_dashboard.handle(_payload("WeirdValue"))
        assert [e["hook_event_name"] for e in _read_jsonl(log_path)] == ["WeirdValue"]

    def test_does_not_raise(self, launch_dashboard, capsys):
        with mock.patch.object(launch_dashboard, "_server_is_alive", side_effect=RuntimeError("boom")):
            launch_dashboard.handle(_payload("SessionStart"))
        assert capsys.readouterr().out == ""


class TestLaunchArchive:
    @pytest.fixture(name="launch_archive")
    def _launch_archive_fixture(self, tmp_path, monkeypatch):
        module = importlib.import_module("launch_archive")
        monkeypatch.setattr(module, "STATE_FILE", tmp_path / ".archive_state.json")
        return module

    @pytest.mark.parametrize("needs_archive", [True, False])
    def test_spawns_only_when_needed(self, launch_archive, needs_archive):
        with mock.patch.object(launch_archive, "_needs_archive", return_value=needs_archive), \
             mock.patch.object(launch_archive, "_spawn_archive_job") as spawn:
            launch_archive.handle(_payload("SessionStart"))
        assert spawn.called == needs_archive

    def test_does_not_raise(self, launch_archive):
        with mock.patch.object(launch_archive, "_needs_archive", side_effect=RuntimeError("boom")):
            launch_archive.handle(_payload("SessionStart"))
