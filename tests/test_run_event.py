"""tests/test_run_event.py — 1 イベントの処理をまとめて動かす hooks/run_event.py (Issue #86)

実際の起動と同じく subprocess で動かす。保存先は環境変数で tmp に向ける。
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

_ROOT = Path(__file__).parent.parent
_HOOKS_DIR = _ROOT / "hooks"
_RUN_EVENT = _HOOKS_DIR / "run_event.py"


class _HealthzHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')

    def log_message(self, *_args, **_kwargs):
        pass


@pytest.fixture(name="dashboard_url", scope="module")
def _dashboard_url_fixture():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HealthzHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


class _Sandbox:
    """1 回分の保存先。ダッシュボードは稼働中、archive は実行済みに見せて、どちらも起動させない。"""

    def __init__(self, directory: Path, dashboard_url: str):
        directory.mkdir(parents=True, exist_ok=True)
        self.usage_file = directory / "usage.jsonl"
        self.alerts_file = directory / "health_alerts.jsonl"
        self.server_json = directory / "server.json"
        self.server_json.write_text(json.dumps({"pid": os.getpid(), "url": dashboard_url}), encoding="utf-8")
        # 起動すると usage.jsonl を lock し、test が終わった後まで残る
        state_file = directory / ".archive_state.json"
        this_month = datetime.now(timezone.utc).strftime("%Y-%m")
        state_file.write_text(json.dumps({"last_archived_month": this_month}), encoding="utf-8")
        inherited = {k: v for k, v in os.environ.items() if k != "DASHBOARD_DEBUG_HOOK_EVENT"}
        self.env = {
            **inherited,
            "USAGE_JSONL": str(self.usage_file),
            "USAGE_JSONL_LOCK": str(directory / "usage.jsonl.lock"),
            "HEALTH_ALERTS_JSONL": str(self.alerts_file),
            "ARCHIVE_DIR": str(directory / "archive"),
            "ARCHIVE_STATE_FILE": str(state_file),
            "DASHBOARD_SERVER_JSON": str(self.server_json),
            "DASHBOARD_PORT": "0",
            "DASHBOARD_IDLE_SECONDS": "30",
        }

    def run(self, script: Path, payload, **env) -> subprocess.CompletedProcess:
        stdin = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        return subprocess.run(
            [sys.executable, str(script)],
            input=stdin, capture_output=True, env={**self.env, **env}, timeout=60, check=False,
        )

    def events(self) -> list[dict]:
        return _read_jsonl(self.usage_file)

    def records(self) -> tuple[list[dict], list[dict]]:
        """Hook の実行時刻を除いた記録とアラート。"""
        return (
            [_without_run_time(e) for e in self.events()],
            [{k: v for k, v in a.items() if k != "timestamp"} for a in _read_jsonl(self.alerts_file)],
        )


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _without_run_time(event: dict) -> dict:
    # assistant_usage の timestamp は実行時刻でなく、transcript からの写し
    if event["event_type"] == "assistant_usage":
        return event
    return {k: v for k, v in event.items() if k != "timestamp"}


@pytest.fixture(name="make_sandbox")
def _make_sandbox_fixture(tmp_path, dashboard_url):
    return lambda name: _Sandbox(tmp_path / name, dashboard_url)


@pytest.fixture(name="sandbox")
def _sandbox_fixture(make_sandbox):
    return make_sandbox("sandbox")


@pytest.fixture(name="transcript")
def _transcript_fixture(tmp_path):
    """usage.jsonl に無い Skill の呼び出しと、使用量のある応答を 1 件ずつ持つ transcript。"""
    path = tmp_path / "transcript.jsonl"
    path.write_text(json.dumps({
        "type": "assistant", "uuid": "u1", "sessionId": "s1", "cwd": "/x/proj",
        "timestamp": "2026-03-01T10:00:00.000Z",
        "message": {
            "role": "assistant", "id": "msg_1", "model": "claude-sonnet-4-6",
            "usage": {"input_tokens": 10, "output_tokens": 5},
            "content": [{"type": "tool_use", "id": "t1", "name": "Skill", "input": {"skill": "a"}}],
        },
    }) + "\n", encoding="utf-8")
    return path


def _payload(event_name: str, **fields) -> dict:
    return {"session_id": "s1", "cwd": "/x/proj", "hook_event_name": event_name, **fields}


def _skill(event_name: str, **fields) -> dict:
    return _payload(event_name, tool_name="Skill", tool_input={"skill": "a"}, tool_use_id="t1", **fields)


def _subagent(event_name: str, tool_name: str, **fields) -> dict:
    return _payload(
        event_name, tool_name=tool_name, tool_input={"subagent_type": "Explore"}, tool_use_id="t1", **fields)


_ON_TOOL = ("record_skill", "record_subagent", "launch_dashboard")
_ON_TOOL_FAILURE = ("record_skill", "record_subagent")
_ON_PROMPT = ("record_skill", "launch_dashboard")

_SUBMIT = _payload("UserPromptSubmit", prompt="/foo", prompt_id="p1")
_EXPANSION = _payload(
    "UserPromptExpansion", expansion_type="slash_command", command_name="foo", prompt_id="p1")


class TestSameResultAsSeparateScripts:
    @pytest.mark.parametrize("payload, scripts, event_types, alert_count, announces_url", [
        (_skill("PostToolUse"), _ON_TOOL, ["skill_tool"], 0, False),
        (_subagent("PostToolUse", "Task"), _ON_TOOL, ["subagent_start"], 0, False),
        (_subagent("PostToolUse", "Agent"), _ON_TOOL, ["subagent_start"], 0, False),
        (_payload("PostToolUse", tool_name="Read"), _ON_TOOL, [], 0, False),
        (_skill("PostToolUseFailure", error="x"), _ON_TOOL_FAILURE, ["skill_tool"], 0, False),
        (_subagent("PostToolUseFailure", "Task", error="x"), _ON_TOOL_FAILURE, ["subagent_start"], 0, False),
        (_subagent("PostToolUseFailure", "Agent", error="x"), _ON_TOOL_FAILURE, ["subagent_start"], 0, False),
        (_SUBMIT, _ON_PROMPT, ["user_slash_command"], 0, False),
        (_EXPANSION, _ON_PROMPT, ["user_slash_command"], 0, False),
        (_payload("SessionStart", source="startup"),
         ("record_session", "launch_dashboard", "launch_archive"), ["session_start"], 0, True),
        (_payload("SessionEnd", reason="other"),
         ("record_session", "record_assistant_usage"), ["session_end", "assistant_usage"], 0, False),
        (_payload("Stop"), ("verify_session", "record_assistant_usage"), ["assistant_usage"], 1, False),
    ])
    def test_records_alerts_and_output(
        self, make_sandbox, transcript, dashboard_url,
        payload, scripts, event_types, alert_count, announces_url,
    ):
        payload = {**payload, "transcript_path": str(transcript)}
        separate, combined = make_sandbox("separate"), make_sandbox("combined")

        separate_runs = [separate.run(_HOOKS_DIR / f"{script}.py", payload) for script in scripts]
        combined_run = combined.run(_RUN_EVENT, payload)

        assert combined.records() == separate.records()
        assert combined_run.stdout == b"".join(run.stdout for run in separate_runs)
        assert (combined_run.returncode, combined_run.stderr) == (0, b"")
        # 空どうしの一致で通らないように、中身も確認する
        events, alerts = combined.records()
        assert [e["event_type"] for e in events] == event_types
        assert len(alerts) == alert_count
        assert (dashboard_url.encode() in combined_run.stdout) == announces_url

    @pytest.mark.parametrize("payloads", [(_SUBMIT, _EXPANSION), (_EXPANSION, _SUBMIT)])
    def test_slash_command_pair(self, make_sandbox, payloads):
        separate, combined = make_sandbox("separate"), make_sandbox("combined")
        for payload in payloads:
            separate.run(_HOOKS_DIR / "record_skill.py", payload)
            combined.run(_RUN_EVENT, payload)
        assert combined.records() == separate.records()
        assert [e["event_type"] for e in combined.events()] == ["user_slash_command", "slash_command_pair"]


@pytest.mark.skipif(sys.platform == "win32", reason="os.kill semantics differ on Windows")
class TestDashboardRevival:
    def test_any_tool_success_revives_the_dashboard(self, sandbox):
        sandbox.server_json.unlink()
        run = sandbox.run(_RUN_EVENT, _payload("PostToolUse", tool_name="Read"))
        info = _wait_for_server_json(sandbox.server_json)
        try:
            assert run.returncode == 0
            assert info is not None, "ダッシュボードが起動していない"
        finally:
            if info is not None:
                _stop_process(info["pid"])


def _wait_for_server_json(path: Path) -> dict | None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            time.sleep(0.05)
    return None


def _stop_process(pid: int) -> None:
    for signal_number in (15, 9):
        deadline = time.monotonic() + 3
        try:
            os.kill(pid, signal_number)
            while time.monotonic() < deadline:
                os.kill(pid, 0)
                time.sleep(0.05)
        except ProcessLookupError:
            return


class TestFailureIsolation:
    def test_later_steps_run_and_the_failure_is_reported(self, sandbox, dashboard_url):
        sandbox.usage_file.mkdir()
        run = sandbox.run(_RUN_EVENT, _payload("SessionStart", source="startup"))
        assert dashboard_url.encode() in run.stdout
        assert run.returncode == 1
        assert b"record_session.py" in run.stderr

    def test_a_script_that_cannot_be_imported_does_not_stop_the_others(self, sandbox, tmp_path):
        ignore = shutil.ignore_patterns("__pycache__")
        for package in ("hooks", "analyzer"):
            shutil.copytree(_ROOT / package, tmp_path / "plugin" / package, ignore=ignore)
        copied_hooks = tmp_path / "plugin" / "hooks"
        (copied_hooks / "record_skill.py").write_text("def broken(:\n", encoding="utf-8")
        run = sandbox.run(copied_hooks / "run_event.py", _subagent("PostToolUse", "Agent"))
        assert [e["event_type"] for e in sandbox.events()] == ["subagent_start"]
        assert run.returncode == 1
        assert b"SyntaxError" in run.stderr


class TestStartupEnvironment:
    def test_utf8_payload_does_not_depend_on_the_default_encoding(self, sandbox):
        payload = _payload("PostToolUse", tool_name="Skill", tool_input={"skill": "a", "args": "日本語"})
        stdin = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        run = sandbox.run(_RUN_EVENT, stdin, PYTHONIOENCODING="ascii")
        assert [e["args"] for e in sandbox.events()] == ["日本語"]
        assert run.returncode == 0

    @pytest.mark.skipif(sys.version_info < (3, 11), reason="PYTHONSAFEPATH は Python 3.11 から")
    def test_records_when_python_does_not_add_the_script_directory(self, sandbox):
        run = sandbox.run(_RUN_EVENT, _skill("PostToolUse"), PYTHONSAFEPATH="1")
        assert [e["event_type"] for e in sandbox.events()] == ["skill_tool"]
        assert run.returncode == 0


class TestUnusableInput:
    @pytest.mark.parametrize("stdin", [
        b"",
        b"not json {{{",
        b'{"hook_event_name": "Stop", "cwd": "\xff"}',
        b'[{"hook_event_name": "Stop"}]',
        b"{}",
        b'{"hook_event_name": "Bogus"}',
        b'{"hook_event_name": ["Stop"]}',
    ])
    def test_is_ignored_silently(self, sandbox, stdin):
        run = sandbox.run(_RUN_EVENT, stdin)
        assert (run.returncode, run.stdout, run.stderr) == (0, b"", b"")
        assert sandbox.records() == ([], [])
