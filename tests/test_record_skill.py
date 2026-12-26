"""tests/test_record_skill.py — record_skill.py のテスト"""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from analyzer.slash_command import resolve_slash_commands  # noqa: E402
from hooks import record_skill  # noqa: E402

SCRIPT = Path(__file__).parent.parent / "hooks" / "record_skill.py"


def run_script(stdin_data: dict, usage_jsonl: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["USAGE_JSONL"] = usage_jsonl
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=json.dumps(stdin_data),
        capture_output=True,
        text=True,
        env=env,
    )


def read_events(path: str) -> list[dict]:
    """件数に数える event だけを返す (hook の対応付け event は除く)。"""
    return [ev for ev in read_all_events(path) if ev["event_type"] != "slash_command_pair"]


def read_all_events(path: str) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    return [
        json.loads(line)
        for line in p.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def read_event_bytes(path: str) -> bytes:
    """raw bytes で読み出し (Windows での \\r\\n 混在検証用)。"""
    return Path(path).read_bytes()


class TestNewlineHandling:
    """Issue #24: usage.jsonl の append が `\\n` 固定で書かれること。
    Windows text mode のデフォルトでは `\\n` → `\\r\\n` 変換されるが、
    `_append_event` は `newline='\\n'` 指定で抑止する。POSIX では現状でも `\\r` は
    入らないため pass、Win CI で初めて failing → 修正で pass を保証。"""

    def test_appended_event_contains_no_carriage_return(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Skill",
            "tool_input": {"skill": "x", "args": ""},
            "session_id": "s",
            "cwd": "/Users/x/p",
        }
        result = run_script(stdin, usage_file)
        assert result.returncode == 0
        raw = read_event_bytes(usage_file)
        assert b"\r" not in raw, f"CR found in jsonl: {raw!r}"


class TestPostToolUseSkill:
    def test_skill_tool_event_is_appended(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Skill",
            "tool_input": {"skill": "user-story-creation", "args": "6"},
            "session_id": "abc123",
            "cwd": "/Users/kkoichi/Developer/personal/chirper",
        }
        result = run_script(stdin, usage_file)
        assert result.returncode == 0
        events = read_events(usage_file)
        assert len(events) == 1
        ev = events[0]
        assert ev["event_type"] == "skill_tool"
        assert ev["skill"] == "user-story-creation"
        assert ev["args"] == "6"
        assert ev["project"] == "chirper"
        assert ev["session_id"] == "abc123"
        assert "timestamp" in ev

    def test_skill_tool_args_defaults_to_empty_string(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Skill",
            "tool_input": {"skill": "my-skill"},
            "session_id": "s1",
            "cwd": "/Users/x/proj",
        }
        run_script(stdin, usage_file)
        events = read_events(usage_file)
        assert events[0]["args"] == ""

    def test_multiple_events_are_appended(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        for skill in ("skill-a", "skill-b"):
            stdin = {
                "hook_event_name": "PostToolUse",
                "tool_name": "Skill",
                "tool_input": {"skill": skill},
                "session_id": "s1",
                "cwd": "/p",
            }
            run_script(stdin, usage_file)
        events = read_events(usage_file)
        assert len(events) == 2
        assert events[0]["skill"] == "skill-a"
        assert events[1]["skill"] == "skill-b"

    def test_non_skill_tool_is_ignored(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
            "session_id": "s1",
            "cwd": "/p",
        }
        run_script(stdin, usage_file)
        events = read_events(usage_file)
        assert len(events) == 0


class TestPostToolUseSkillMetaFields:
    """Issue #6: PostToolUse の付加情報フィールド (duration_ms / success / permission_mode / tool_use_id)"""

    def test_all_meta_fields_are_recorded(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Skill",
            "tool_input": {"skill": "user-story-creation", "args": "6"},
            "tool_response": {"success": True},
            "session_id": "abc123",
            "cwd": "/Users/kkoichi/Developer/personal/chirper",
            "duration_ms": 1234,
            "permission_mode": "auto",
            "tool_use_id": "toolu_01ABC",
        }
        run_script(stdin, usage_file)
        events = read_events(usage_file)
        assert len(events) == 1
        ev = events[0]
        assert ev["duration_ms"] == 1234
        assert ev["success"] is True
        assert ev["permission_mode"] == "auto"
        assert ev["tool_use_id"] == "toolu_01ABC"

    def test_success_false_is_preserved(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Skill",
            "tool_input": {"skill": "my-skill"},
            "tool_response": {"success": False},
            "session_id": "s1",
            "cwd": "/p",
        }
        run_script(stdin, usage_file)
        events = read_events(usage_file)
        assert events[0]["success"] is False

    def test_meta_fields_are_omitted_when_absent(self, tmp_path):
        """既存ログとの後方互換: 付加フィールドが入力に無いときはイベントにも入れない"""
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Skill",
            "tool_input": {"skill": "my-skill"},
            "session_id": "s1",
            "cwd": "/p",
        }
        run_script(stdin, usage_file)
        events = read_events(usage_file)
        ev = events[0]
        for key in ("duration_ms", "success", "permission_mode", "tool_use_id"):
            assert key not in ev

    def test_tool_response_without_success_does_not_add_success(self, tmp_path):
        """tool_response はあるが success キーが無いケースでも success を入れない"""
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Skill",
            "tool_input": {"skill": "my-skill"},
            "tool_response": {"filePath": "/x"},
            "session_id": "s1",
            "cwd": "/p",
        }
        run_script(stdin, usage_file)
        events = read_events(usage_file)
        assert "success" not in events[0]

    def test_partial_meta_fields_only_added_when_present(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Skill",
            "tool_input": {"skill": "my-skill"},
            "session_id": "s1",
            "cwd": "/p",
            "duration_ms": 99,
        }
        run_script(stdin, usage_file)
        ev = read_events(usage_file)[0]
        assert ev["duration_ms"] == 99
        assert "success" not in ev
        assert "permission_mode" not in ev
        assert "tool_use_id" not in ev

    def test_existing_keys_remain_unchanged(self, tmp_path):
        """後方互換: 既存の key (event_type / skill / args / project / session_id / timestamp) は維持"""
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Skill",
            "tool_input": {"skill": "user-story-creation", "args": "6"},
            "tool_response": {"success": True},
            "session_id": "abc123",
            "cwd": "/Users/kkoichi/Developer/personal/chirper",
            "duration_ms": 12,
            "permission_mode": "default",
            "tool_use_id": "toolu_01ABC",
        }
        run_script(stdin, usage_file)
        ev = read_events(usage_file)[0]
        assert ev["event_type"] == "skill_tool"
        assert ev["skill"] == "user-story-creation"
        assert ev["args"] == "6"
        assert ev["project"] == "chirper"
        assert ev["session_id"] == "abc123"
        assert "timestamp" in ev


class TestPostToolUseFailureSkill:
    """Issue #8: PostToolUseFailure で skill_tool を success: false として記録"""

    def test_failure_records_skill_tool_with_success_false(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "PostToolUseFailure",
            "tool_name": "Skill",
            "tool_input": {"skill": "user-story-creation", "args": "6"},
            "tool_use_id": "toolu_01ABC",
            "error": "Skill not found",
            "duration_ms": 50,
            "permission_mode": "default",
            "session_id": "abc123",
            "cwd": "/Users/kkoichi/Developer/personal/chirper",
        }
        result = run_script(stdin, usage_file)
        assert result.returncode == 0
        ev = read_events(usage_file)[0]
        assert ev["event_type"] == "skill_tool"
        assert ev["skill"] == "user-story-creation"
        assert ev["args"] == "6"
        assert ev["success"] is False
        assert ev["error"] == "Skill not found"
        assert ev["duration_ms"] == 50
        assert ev["tool_use_id"] == "toolu_01ABC"
        assert ev["permission_mode"] == "default"
        assert ev["project"] == "chirper"
        assert ev["session_id"] == "abc123"

    def test_failure_for_non_skill_tool_is_ignored(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "PostToolUseFailure",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
            "error": "boom",
            "session_id": "s1",
            "cwd": "/p",
        }
        run_script(stdin, usage_file)
        assert read_events(usage_file) == []

    def test_failure_with_is_interrupt(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "PostToolUseFailure",
            "tool_name": "Skill",
            "tool_input": {"skill": "my-skill"},
            "error": "interrupted",
            "is_interrupt": True,
            "session_id": "s1",
            "cwd": "/p",
        }
        run_script(stdin, usage_file)
        ev = read_events(usage_file)[0]
        assert ev["success"] is False
        assert ev["is_interrupt"] is True

    def test_failure_without_error_still_records(self, tmp_path):
        """error フィールドが無くても success: false で記録される"""
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "PostToolUseFailure",
            "tool_name": "Skill",
            "tool_input": {"skill": "my-skill"},
            "session_id": "s1",
            "cwd": "/p",
        }
        run_script(stdin, usage_file)
        ev = read_events(usage_file)[0]
        assert ev["success"] is False
        assert "error" not in ev


class TestUserPromptSubmit:
    def test_custom_slash_command_is_recorded(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "<command-name>/patch-release</command-name>\nsome args",
            "session_id": "abc123",
            "cwd": "/Users/kkoichi/Developer/personal/chirper",
        }
        result = run_script(stdin, usage_file)
        assert result.returncode == 0
        events = read_events(usage_file)
        assert len(events) == 1
        ev = events[0]
        assert ev["event_type"] == "user_slash_command"
        assert ev["skill"] == "/patch-release"
        assert ev["project"] == "chirper"
        assert ev["session_id"] == "abc123"
        assert "timestamp" in ev

    def test_builtin_clear_command_is_ignored(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "<command-name>/clear</command-name>",
            "session_id": "s1",
            "cwd": "/p",
        }
        run_script(stdin, usage_file)
        events = read_events(usage_file)
        assert len(events) == 0

    def test_builtin_help_command_is_ignored(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "<command-name>/help</command-name>",
            "session_id": "s1",
            "cwd": "/p",
        }
        run_script(stdin, usage_file)
        events = read_events(usage_file)
        assert len(events) == 0

    def test_no_command_name_tag_is_ignored(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "Hello, tell me something interesting.",
            "session_id": "s1",
            "cwd": "/p",
        }
        run_script(stdin, usage_file)
        events = read_events(usage_file)
        assert len(events) == 0

    def test_plain_slash_command_is_recorded(self, tmp_path):
        """<command-name> タグなしのプレーンな slash コマンドも記録される"""
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "/codex-review ",
            "session_id": "abc123",
            "cwd": "/Users/kkoichi/Developer/personal/chirper",
        }
        result = run_script(stdin, usage_file)
        assert result.returncode == 0
        events = read_events(usage_file)
        assert len(events) == 1
        ev = events[0]
        assert ev["event_type"] == "user_slash_command"
        assert ev["skill"] == "/codex-review"
        assert ev["project"] == "chirper"
        assert ev["session_id"] == "abc123"

    def test_plain_slash_command_with_args_is_recorded(self, tmp_path):
        """プレーンな slash コマンドにスペース区切りで引数があっても記録される"""
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "/user-story-creation 42",
            "session_id": "s1",
            "cwd": "/p/proj",
        }
        run_script(stdin, usage_file)
        events = read_events(usage_file)
        assert len(events) == 1
        assert events[0]["skill"] == "/user-story-creation"

    def test_plain_builtin_slash_command_is_ignored(self, tmp_path):
        """プレーンな組み込みコマンドは記録しない"""
        usage_file = str(tmp_path / "usage.jsonl")
        for cmd in ["/clear", "/help", "/exit", "/compact"]:
            stdin = {
                "hook_event_name": "UserPromptSubmit",
                "prompt": cmd,
                "session_id": "s1",
                "cwd": "/p",
            }
            run_script(stdin, usage_file)
        events = read_events(usage_file)
        assert len(events) == 0

    def test_bare_slash_is_ignored(self, tmp_path):
        """裸の '/' はコマンドとして記録しない"""
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "/",
            "session_id": "s1",
            "cwd": "/p",
        }
        run_script(stdin, usage_file)
        events = read_events(usage_file)
        assert len(events) == 0

    def test_slash_followed_by_spaces_is_ignored(self, tmp_path):
        """'/ ' のようにスラッシュ後がスペースだけのものは記録しない"""
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "/   ",
            "session_id": "s1",
            "cwd": "/p",
        }
        run_script(stdin, usage_file)
        events = read_events(usage_file)
        assert len(events) == 0

    def test_leading_whitespace_slash_command_is_recorded(self, tmp_path):
        """先頭に空白があっても slash コマンドとして記録される"""
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "  /codex-review",
            "session_id": "s1",
            "cwd": "/p/proj",
        }
        run_script(stdin, usage_file)
        events = read_events(usage_file)
        assert len(events) == 1
        assert events[0]["skill"] == "/codex-review"

    @pytest.mark.parametrize("prompt", [
        "/Users/foo/bar.txt を読んで",
        "/tmp/x.log",
        "/tmp/",
        "  /Users/foo/bar.txt",
    ])
    def test_prompt_starting_with_path_is_ignored(self, tmp_path, prompt):
        """絶対パスで始まる prompt は slash コマンドとして記録しない (Issue #161)"""
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "UserPromptSubmit",
            "prompt": prompt,
            "session_id": "s1",
            "cwd": "/p/proj",
        }
        result = run_script(stdin, usage_file)
        assert result.returncode == 0
        assert read_events(usage_file) == []

    @pytest.mark.parametrize("prompt, skill", [
        ("/ship:review", "/ship:review"),
        ("/my-skill arg", "/my-skill"),
        ("/my-skill docs/a.md", "/my-skill"),
        ("/my.skill", "/my.skill"),
    ])
    def test_command_name_without_path_separator_is_recorded(self, tmp_path, prompt, skill):
        """2 つ目の '/' を含まない名前は、':' や '.' があっても、引数がパスでも記録する"""
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "UserPromptSubmit",
            "prompt": prompt,
            "session_id": "s1",
            "cwd": "/p/proj",
        }
        run_script(stdin, usage_file)
        assert [ev["skill"] for ev in read_events(usage_file)] == [skill]


class TestUserPromptExpansion:
    """Issue #7: UserPromptExpansion を観測ポイントとして追加（XML 正規表現脱却）"""

    def test_slash_command_expansion_is_recorded(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "UserPromptExpansion",
            "expansion_type": "slash_command",
            "command_name": "patch-release",
            "command_args": "",
            "command_source": "plugin",
            "prompt": "/patch-release",
            "session_id": "abc123",
            "cwd": "/Users/kkoichi/Developer/personal/chirper",
        }
        result = run_script(stdin, usage_file)
        assert result.returncode == 0
        events = read_events(usage_file)
        assert len(events) == 1
        ev = events[0]
        assert ev["event_type"] == "user_slash_command"
        assert ev["skill"] == "/patch-release"
        assert ev["project"] == "chirper"
        assert ev["session_id"] == "abc123"
        assert "timestamp" in ev

    def test_command_name_with_leading_slash_preserved(self, tmp_path):
        """command_name が既に '/' で始まっとっても二重にならん"""
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "UserPromptExpansion",
            "expansion_type": "slash_command",
            "command_name": "/patch-release",
            "session_id": "s1",
            "cwd": "/p",
        }
        run_script(stdin, usage_file)
        ev = read_events(usage_file)[0]
        assert ev["skill"] == "/patch-release"

    def test_mcp_prompt_expansion_is_ignored(self, tmp_path):
        """expansion_type が slash_command 以外（mcp_prompt 等）は記録せん"""
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "UserPromptExpansion",
            "expansion_type": "mcp_prompt",
            "command_name": "some-mcp-prompt",
            "session_id": "s1",
            "cwd": "/p",
        }
        run_script(stdin, usage_file)
        assert read_events(usage_file) == []

    def test_builtin_command_expansion_is_ignored(self, tmp_path):
        """組み込みコマンド（/clear など）の expansion は記録せん"""
        usage_file = str(tmp_path / "usage.jsonl")
        for name in ("clear", "help", "exit", "compact"):
            stdin = {
                "hook_event_name": "UserPromptExpansion",
                "expansion_type": "slash_command",
                "command_name": name,
                "session_id": "s1",
                "cwd": "/p",
            }
            run_script(stdin, usage_file)
        assert read_events(usage_file) == []

    def test_empty_command_name_is_ignored(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        stdin = {
            "hook_event_name": "UserPromptExpansion",
            "expansion_type": "slash_command",
            "command_name": "",
            "session_id": "s1",
            "cwd": "/p",
        }
        run_script(stdin, usage_file)
        assert read_events(usage_file) == []


class TestUserPromptExpansionDedup:
    """Issue #7: Expansion + Submit 連続発火でダブルカウントせん"""

    DEFAULT_CWD = "/Users/kkoichi/Developer/personal/chirper"

    def _expansion(self, name: str, session: str = "s1", cwd: str = DEFAULT_CWD) -> dict:
        return {
            "hook_event_name": "UserPromptExpansion",
            "expansion_type": "slash_command",
            "command_name": name,
            "session_id": session,
            "cwd": cwd,
        }

    def _submit(self, command: str, session: str = "s1", cwd: str = DEFAULT_CWD) -> dict:
        return {
            "hook_event_name": "UserPromptSubmit",
            "prompt": f"<command-name>{command}</command-name>",
            "session_id": session,
            "cwd": cwd,
        }

    def test_expansion_then_submit_records_only_once(self, tmp_path):
        """同一 session/command の連続発火 → 1 件のみ"""
        usage_file = str(tmp_path / "usage.jsonl")
        run_script(self._expansion("patch-release"), usage_file)
        run_script(self._submit("/patch-release"), usage_file)
        events = read_events(usage_file)
        assert len(events) == 1
        assert events[0]["event_type"] == "user_slash_command"
        assert events[0]["skill"] == "/patch-release"

    def test_submit_alone_still_records(self, tmp_path):
        """UserPromptExpansion が来ない経路では従来通り Submit から記録（fallback）"""
        usage_file = str(tmp_path / "usage.jsonl")
        run_script(self._submit("/codex-review"), usage_file)
        events = read_events(usage_file)
        assert len(events) == 1
        assert events[0]["skill"] == "/codex-review"

    def test_different_command_does_not_dedup(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        run_script(self._expansion("patch-release"), usage_file)
        run_script(self._submit("/codex-review"), usage_file)
        events = read_events(usage_file)
        assert len(events) == 2
        assert {e["skill"] for e in events} == {"/patch-release", "/codex-review"}

    def test_different_session_does_not_dedup(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        run_script(self._expansion("patch-release", session="sA"), usage_file)
        run_script(self._submit("/patch-release", session="sB"), usage_file)
        events = read_events(usage_file)
        assert len(events) == 2

    def test_two_unrelated_expansions_both_recorded(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        run_script(self._expansion("patch-release"), usage_file)
        run_script(self._expansion("codex-review"), usage_file)
        events = read_events(usage_file)
        assert len(events) == 2
        assert {e["skill"] for e in events} == {"/patch-release", "/codex-review"}

    def test_dedup_window_is_finite(self, tmp_path):
        """時間窓を越えた古い expansion とは dedup されへん（fallback で記録される）"""
        usage_file = str(tmp_path / "usage.jsonl")
        old_event = {
            "event_type": "user_slash_command",
            "skill": "/patch-release",
            "args": "",
            "project": "chirper",
            "session_id": "s1",
            "timestamp": "2020-01-01T00:00:00+00:00",
        }
        Path(usage_file).write_text(json.dumps(old_event) + "\n", encoding="utf-8")
        run_script(self._submit("/patch-release"), usage_file)
        events = read_events(usage_file)
        assert len(events) == 2

    def test_two_consecutive_submits_without_expansion_both_recorded(self, tmp_path):
        """Codex Finding A: UserPromptExpansion が来ない経路では submit 連打も
        両方記録される（dedup は expansion 由来との衝突に限定）"""
        usage_file = str(tmp_path / "usage.jsonl")
        run_script(self._submit("/patch-release"), usage_file)
        run_script(self._submit("/patch-release"), usage_file)
        events = read_events(usage_file)
        assert len(events) == 2
        assert all(e["skill"] == "/patch-release" for e in events)

    def test_submit_records_source_field(self, tmp_path):
        """submit 由来のレコードは source='submit' タグ付き"""
        usage_file = str(tmp_path / "usage.jsonl")
        run_script(self._submit("/codex-review"), usage_file)
        events = read_events(usage_file)
        assert events[0].get("source") == "submit"

    def test_expansion_records_source_field(self, tmp_path):
        """expansion 由来のレコードは source='expansion' タグ付き"""
        usage_file = str(tmp_path / "usage.jsonl")
        run_script(self._expansion("patch-release"), usage_file)
        events = read_events(usage_file)
        assert events[0].get("source") == "expansion"

    def test_plain_slash_command_after_expansion_is_deduped(self, tmp_path):
        """<command-name> タグ無しのプレーン slash コマンドも dedup 対象"""
        usage_file = str(tmp_path / "usage.jsonl")
        run_script(self._expansion("codex-review"), usage_file)
        plain_submit = {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "/codex-review",
            "session_id": "s1",
            "cwd": "/Users/kkoichi/Developer/personal/chirper",
        }
        run_script(plain_submit, usage_file)
        events = read_events(usage_file)
        assert len(events) == 1
        assert events[0]["skill"] == "/codex-review"

    def test_submit_then_expansion_records_only_once(self, tmp_path):
        """Issue #140: submit が先に発火する順序でも 1 件のみ"""
        usage_file = str(tmp_path / "usage.jsonl")
        run_script(self._submit("/patch-release"), usage_file)
        run_script(self._expansion("patch-release"), usage_file)
        assert [e["skill"] for e in read_events(usage_file)] == ["/patch-release"]

    def test_repeated_submit_expansion_pairs_count_each_invocation(self, tmp_path):
        """同じコマンドを続けて 2 回起動 → 2 件"""
        usage_file = str(tmp_path / "usage.jsonl")
        for _ in range(2):
            run_script(self._submit("/patch-release"), usage_file)
            run_script(self._expansion("patch-release"), usage_file)
        assert len(read_events(usage_file)) == 2

    def test_two_consecutive_expansions_without_submit_both_recorded(self, tmp_path):
        """expansion だけの経路では連打も両方記録される"""
        usage_file = str(tmp_path / "usage.jsonl")
        run_script(self._expansion("patch-release"), usage_file)
        run_script(self._expansion("patch-release"), usage_file)
        assert len(read_events(usage_file)) == 2

    def test_expansion_outside_window_of_old_submit_is_recorded(self, tmp_path):
        """時間窓を越えた古い submit とは dedup されない"""
        usage_file = str(tmp_path / "usage.jsonl")
        old_event = {
            "event_type": "user_slash_command",
            "skill": "/patch-release",
            "args": "",
            "source": "submit",
            "project": "chirper",
            "session_id": "s1",
            "timestamp": "2020-01-01T00:00:00+00:00",
        }
        Path(usage_file).write_text(json.dumps(old_event) + "\n", encoding="utf-8")
        run_script(self._expansion("patch-release"), usage_file)
        assert len(read_events(usage_file)) == 2

    def test_simultaneous_hooks_record_only_once(self, tmp_path, monkeypatch):
        """確認と追記の間に相手が割り込めるなら、両者が必ず確認後に出会って 2 件になる"""
        usage_file = tmp_path / "usage.jsonl"
        monkeypatch.setattr(record_skill, "DATA_FILE", usage_file)
        monkeypatch.setenv("USAGE_JSONL_LOCK", str(tmp_path / "usage.lock"))
        both_have_read = threading.Barrier(2)
        read_recent = record_skill._read_recent_slash_events

        def read_then_wait_for_other() -> list[dict]:
            events = read_recent()
            try:
                both_have_read.wait(timeout=1)
            except threading.BrokenBarrierError:
                pass
            return events

        monkeypatch.setattr(record_skill, "_read_recent_slash_events", read_then_wait_for_other)
        hooks = [
            threading.Thread(target=handler, args=(payload,))
            for handler, payload in (
                (record_skill._handle_user_prompt_submit, self._submit("/patch-release")),
                (record_skill._handle_user_prompt_expansion, self._expansion("patch-release")),
            )
        ]
        for hook in hooks:
            hook.start()
        for hook in hooks:
            hook.join(timeout=30)
        assert both_have_read.broken
        assert len(read_events(str(usage_file))) == 1


class TestPromptIdPairing:
    """Issue #140: 両イベント共通の prompt_id で同じ起動を対応付ける"""

    def _submit(self, prompt: str, prompt_id: str | None = "p1") -> dict:
        return {
            "hook_event_name": "UserPromptSubmit",
            "prompt": prompt,
            "session_id": "s1",
            "cwd": "/p/proj",
            **({"prompt_id": prompt_id} if prompt_id else {}),
        }

    def _expansion(self, name: str, prompt_id: str | None = "p1") -> dict:
        return {
            "hook_event_name": "UserPromptExpansion",
            "expansion_type": "slash_command",
            "command_name": name,
            "session_id": "s1",
            "cwd": "/p/proj",
            **({"prompt_id": prompt_id} if prompt_id else {}),
        }

    def _recorded_skills(self, tmp_path, *payloads: dict) -> list[str]:
        usage_file = str(tmp_path / "usage.jsonl")
        for payload in payloads:
            run_script(payload, usage_file)
        return [e["skill"] for e in read_events(usage_file)]

    def _counted_skills(self, tmp_path, *payloads: dict) -> list[str]:
        """集計で数える、解決後の名前"""
        usage_file = str(tmp_path / "usage.jsonl")
        for payload in payloads:
            run_script(payload, usage_file)
        return [e["skill"] for e in resolve_slash_commands(read_all_events(usage_file))]

    def _write_old_submit(self, usage_file: Path, trailing: str = "") -> None:
        old_event = {
            "event_type": "user_slash_command",
            "skill": "/patch-release",
            "args": "",
            "source": "submit",
            "project": "proj",
            "session_id": "s1",
            "timestamp": "2020-01-01T00:00:00+00:00",
            "prompt_id": "p1",
        }
        usage_file.write_text(json.dumps(old_event) + "\n" + trailing, encoding="utf-8")

    def test_prompt_id_is_recorded(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        run_script(self._submit("/a", "p1"), usage_file)
        run_script(self._expansion("b", "p2"), usage_file)
        assert [e["prompt_id"] for e in read_events(usage_file)] == ["p1", "p2"]

    def test_prompt_id_key_is_omitted_when_payload_lacks_it(self, tmp_path):
        usage_file = str(tmp_path / "usage.jsonl")
        run_script(self._submit("/a", None), usage_file)
        assert "prompt_id" not in read_events(usage_file)[0]

    def test_different_prompt_ids_are_separate_invocations(self, tmp_path):
        """時間窓の中でも prompt_id が違えば別の起動 (mixed-mode の undercount 防止)"""
        assert self._recorded_skills(
            tmp_path, self._expansion("a", "p1"), self._submit("/a", "p2")
        ) == ["/a", "/a"]

    def test_same_prompt_id_pairs_beyond_time_window(self, tmp_path):
        """他の submit hook が遅く expansion が時間窓より後に来ても 1 件"""
        usage_file = tmp_path / "usage.jsonl"
        self._write_old_submit(usage_file)
        run_script(self._expansion("patch-release"), str(usage_file))
        assert len(read_events(str(usage_file))) == 1

    def test_pairs_across_large_burst_from_other_session(self, tmp_path):
        """submit と expansion の間に別 session の Stop が大量追記しても 1 件"""
        usage_file = tmp_path / "usage.jsonl"
        burst = (json.dumps({"event_type": "assistant_usage", "pad": "x" * 300}) + "\n") * 900
        self._write_old_submit(usage_file, trailing=burst)
        run_script(self._expansion("patch-release"), str(usage_file))
        slash = [
            e for e in read_events(str(usage_file)) if e["event_type"] == "user_slash_command"
        ]
        assert len(slash) == 1

    def test_falls_back_to_time_window_when_only_one_side_has_prompt_id(self, tmp_path):
        assert self._recorded_skills(
            tmp_path, self._submit("/a", None), self._expansion("a", "p1")
        ) == ["/a"]

    def test_short_name_pairs_with_namespaced_expansion(self, tmp_path):
        """`/a` と打つと expansion の command_name は `plugin:a` になりうる"""
        assert len(self._recorded_skills(
            tmp_path, self._submit("/a"), self._expansion("plugin:a")
        )) == 1

    def test_short_name_pairs_when_expansion_comes_first(self, tmp_path):
        assert len(self._recorded_skills(
            tmp_path, self._expansion("plugin:a"), self._submit("/a")
        )) == 1

    def test_partial_name_match_is_not_paired_without_prompt_id(self, tmp_path):
        assert len(self._recorded_skills(
            tmp_path, self._submit("/a", None), self._expansion("plugin:not-a", None)
        )) == 2

    @pytest.mark.parametrize("expansion_first", [False, True])
    def test_alias_is_counted_once_by_its_resolved_name(self, tmp_path, expansion_first):
        """同梱 Skill の別名 `/review` は、expansion の command_name が `code-review` になる"""
        payloads = [self._submit("/review"), self._expansion("code-review")]
        assert self._counted_skills(
            tmp_path, *(reversed(payloads) if expansion_first else payloads)
        ) == ["/code-review"]

    def test_alias_is_not_paired_without_prompt_id(self, tmp_path):
        """名前も prompt_id も一致しなければ、別の起動と区別できない"""
        assert self._recorded_skills(
            tmp_path, self._submit("/review", None), self._expansion("code-review", "p1")
        ) == ["/review", "/code-review"]

    def test_stacked_alias_keeps_both_commands(self, tmp_path):
        """別名の submit が打ち消す expansion も 1 件だけ"""
        assert self._counted_skills(
            tmp_path,
            self._submit("/review /b"), self._expansion("code-review"), self._expansion("b"),
        ) == ["/code-review", "/b"]

    @pytest.mark.parametrize("expansions", [("a", "b"), ("b", "a")])
    @pytest.mark.parametrize("submit_position", [0, 1, 2])
    def test_stacked_commands_in_any_order(self, tmp_path, expansions, submit_position):
        payloads = [self._expansion(name) for name in expansions]
        payloads.insert(submit_position, self._submit("/a /b"))
        assert sorted(self._counted_skills(tmp_path, *payloads)) == ["/a", "/b"]

    def test_name_match_is_preferred_within_a_prompt(self, tmp_path):
        """名前の合う相手がいれば、先に記録された別名候補より優先する"""
        usage_file = str(tmp_path / "usage.jsonl")
        for payload in (self._expansion("b"), self._expansion("a"), self._submit("/a /b")):
            run_script(payload, usage_file)
        pairs = [
            json.loads(line)
            for line in Path(usage_file).read_text(encoding="utf-8").splitlines()
            if "slash_command_pair" in line
        ]
        assert [pair["recorded_skill"] for pair in pairs] == ["/a"]

    def test_stacked_commands_are_all_recorded(self, tmp_path):
        """`/a /b` は 1 つの prompt_id で expansion が 2 回来る → 2 件"""
        assert self._recorded_skills(
            tmp_path, self._submit("/a /b"), self._expansion("a"), self._expansion("b")
        ) == ["/a", "/b"]

    def test_repeated_stacked_command_counts_each(self, tmp_path):
        """1 件の submit が打ち消す expansion は 1 件だけ"""
        assert self._recorded_skills(
            tmp_path, self._submit("/a /a"), self._expansion("a"), self._expansion("a")
        ) == ["/a", "/a"]

    def test_stacked_same_short_name_keeps_both_commands(self, tmp_path):
        assert self._recorded_skills(
            tmp_path, self._submit("/a /p:a"), self._expansion("a"), self._expansion("p:a")
        ) == ["/a", "/p:a"]

    def test_expansion_only_invocation_after_a_pair_is_recorded(self, tmp_path):
        """prompt_id が無くても、対応付け済みの記録は次の起動を打ち消さない"""
        assert self._recorded_skills(
            tmp_path,
            self._submit("/a", None),
            self._expansion("a", None),
            self._expansion("a", None),
        ) == ["/a", "/a"]


class TestResolvedName:
    """Issue #140: `/a` の起動は、解決後の `/p:a` として集計される"""

    def _payloads(self, prompt_id: str | None) -> tuple[dict, dict]:
        common = {"session_id": "s1", "cwd": "/w/proj"}
        if prompt_id:
            common["prompt_id"] = prompt_id
        return (
            {**common, "hook_event_name": "UserPromptSubmit", "prompt": "/a"},
            {
                **common,
                "hook_event_name": "UserPromptExpansion",
                "expansion_type": "slash_command",
                "command_name": "p:a",
            },
        )

    @pytest.mark.parametrize("prompt_id", ["p1", None])
    @pytest.mark.parametrize("expansion_first", [False, True])
    def test_short_input_resolves_to_full_name(self, tmp_path, prompt_id, expansion_first):
        usage_file = str(tmp_path / "usage.jsonl")
        payloads = self._payloads(prompt_id)
        for payload in reversed(payloads) if expansion_first else payloads:
            run_script(payload, usage_file)
        resolved = resolve_slash_commands(read_all_events(usage_file))
        assert [(e["event_type"], e["skill"]) for e in resolved] == [("user_slash_command", "/p:a")]

    def test_pair_shares_timestamp_with_the_record(self, tmp_path):
        """archive は timestamp の月で移送するため、同じ値なら必ず一緒に動く"""
        usage_file = str(tmp_path / "usage.jsonl")
        for payload in self._payloads("p1"):
            run_script(payload, usage_file)
        recorded, pair = read_all_events(usage_file)
        assert pair["event_type"] == "slash_command_pair"
        assert pair["timestamp"] == recorded["timestamp"]


class TestEdgeCases:
    def test_invalid_json_exits_cleanly(self, tmp_path):
        env = os.environ.copy()
        env["USAGE_JSONL"] = str(tmp_path / "usage.jsonl")
        result = subprocess.run(
            [sys.executable, str(SCRIPT)],
            input="not valid json{{",
            capture_output=True,
            text=True,
            env=env,
        )
        assert result.returncode == 0

    def test_data_dir_is_created_if_missing(self, tmp_path):
        nested = tmp_path / "a" / "b" / "usage.jsonl"
        stdin = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Skill",
            "tool_input": {"skill": "my-skill"},
            "session_id": "s1",
            "cwd": "/p",
        }
        run_script(stdin, str(nested))
        assert nested.exists()
