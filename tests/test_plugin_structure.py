"""tests/test_plugin_structure.py

プラグイン構造（.claude-plugin/plugin.json, hooks/hooks.json）を検証するテスト。
"""
import json
import re
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "hooks"))

import record_subagent  # noqa: E402
import run_event  # noqa: E402

# 処理が 1 つだけなので、run_event.py を通さないイベント
_SINGLE_SCRIPT_EVENTS = {
    "SubagentStart": "record_subagent.py",
    "SubagentStop": "record_subagent.py",
    "PreCompact": "record_session.py",
    "PostCompact": "record_session.py",
    "Notification": "record_session.py",
    "InstructionsLoaded": "record_session.py",
}


class TestPluginJson:
    def setup_method(self):
        self.plugin_json_path = PROJECT_ROOT / ".claude-plugin" / "plugin.json"

    def test_file_exists(self):
        assert self.plugin_json_path.exists(), ".claude-plugin/plugin.json が存在せんかった"

    def test_valid_json(self):
        content = self.plugin_json_path.read_text(encoding="utf-8")
        data = json.loads(content)
        assert isinstance(data, dict)

    def test_has_name(self):
        data = json.loads(self.plugin_json_path.read_text(encoding="utf-8"))
        assert "name" in data
        assert isinstance(data["name"], str)
        assert data["name"] != ""

    def test_has_description(self):
        data = json.loads(self.plugin_json_path.read_text(encoding="utf-8"))
        assert "description" in data
        assert isinstance(data["description"], str)
        assert data["description"] != ""

    def test_has_author(self):
        data = json.loads(self.plugin_json_path.read_text(encoding="utf-8"))
        assert "author" in data
        assert isinstance(data["author"], dict)
        assert "name" in data["author"]


class TestHooksJson:
    def setup_method(self):
        self.hooks_json_path = PROJECT_ROOT / "hooks" / "hooks.json"

    def test_file_exists(self):
        assert self.hooks_json_path.exists(), "hooks/hooks.json が存在せんかった"

    def test_valid_json(self):
        content = self.hooks_json_path.read_text(encoding="utf-8")
        data = json.loads(content)
        assert isinstance(data, dict)

    def test_has_hooks_key(self):
        data = json.loads(self.hooks_json_path.read_text(encoding="utf-8"))
        assert "hooks" in data

    def test_has_post_tool_use(self):
        data = json.loads(self.hooks_json_path.read_text(encoding="utf-8"))
        assert "PostToolUse" in data["hooks"]

    def test_has_user_prompt_submit(self):
        data = json.loads(self.hooks_json_path.read_text(encoding="utf-8"))
        assert "UserPromptSubmit" in data["hooks"]

    def test_has_user_prompt_expansion(self):
        """Issue #7: UserPromptExpansion でスラッシュコマンド展開を直接観測"""
        data = json.loads(self.hooks_json_path.read_text(encoding="utf-8"))
        assert "UserPromptExpansion" in data["hooks"]

    def test_has_stop(self):
        data = json.loads(self.hooks_json_path.read_text(encoding="utf-8"))
        assert "Stop" in data["hooks"]

    def _collect_commands(self, data: dict) -> list[str]:
        """hooks.json から全 command 文字列を収集する。"""
        commands = []
        for hook_list in data["hooks"].values():
            for entry in hook_list:
                for hook in entry.get("hooks", []):
                    if hook.get("type") == "command":
                        commands.append(hook["command"])
        return commands

    def test_plugin_root_var_used(self):
        """全コマンドが ${CLAUDE_PLUGIN_ROOT} を使っとることを確認する。"""
        data = json.loads(self.hooks_json_path.read_text(encoding="utf-8"))
        commands = self._collect_commands(data)
        assert len(commands) > 0
        for cmd in commands:
            assert "${CLAUDE_PLUGIN_ROOT}" in cmd, (
                f"コマンドに ${'{CLAUDE_PLUGIN_ROOT}'} が含まれとらんかった: {cmd}"
            )

    def _registrations(self) -> dict[str, list[dict]]:
        return json.loads(self.hooks_json_path.read_text(encoding="utf-8"))["hooks"]

    def test_each_event_starts_exactly_one_registered_script(self):
        """Issue #86: 1 イベントにつき Python の起動は 1 回。"""
        scripts = {
            event: [
                re.search(r"/hooks/(\w+\.py)", command).group(1)
                for command in self._collect_commands({"hooks": {event: entries}})
            ]
            for event, entries in self._registrations().items()
        }
        dispatched = {event: ["run_event.py"] for event in run_event.STEPS}
        single = {event: [script] for event, script in _SINGLE_SCRIPT_EVENTS.items()}
        assert scripts == {**dispatched, **single}

    def test_registered_scripts_exist(self):
        for command in self._collect_commands({"hooks": self._registrations()}):
            script = re.search(r"\$\{CLAUDE_PLUGIN_ROOT\}/([\w/]+\.py)", command).group(1)
            assert (PROJECT_ROOT / script).is_file(), command

    def test_post_tool_use_covers_every_tool(self):
        """Read や Bash の成功でもダッシュボードを復帰させるため、matcher で絞らない。"""
        assert all("matcher" not in entry for entry in self._registrations()["PostToolUse"])

    def test_failure_matcher_covers_every_recorded_tool(self):
        """matcher から漏れた tool の失敗は、エラーも出ずに記録されない。"""
        (entry,) = self._registrations()["PostToolUseFailure"]
        assert set(entry.get("matcher", "").split("|")) == {"Skill"} | record_subagent._SUBAGENT_TOOL_NAMES


class TestRunEventSteps:
    """run_event.py が、各イベントで必要な処理を漏らさない。"""

    @pytest.mark.parametrize("event", [
        "PostToolUse", "PostToolUseFailure", "UserPromptSubmit", "UserPromptExpansion",
    ])
    def test_skills_are_recorded(self, event):
        assert "record_skill" in run_event.STEPS[event]

    @pytest.mark.parametrize("event", ["PostToolUse", "PostToolUseFailure"])
    def test_subagents_are_recorded(self, event):
        assert "record_subagent" in run_event.STEPS[event]

    @pytest.mark.parametrize("steps", [s for s in run_event.STEPS.values() if "launch_dashboard" in s])
    def test_recording_does_not_wait_for_the_dashboard(self, steps):
        """応答しないダッシュボードの判定中に hook が打ち切られても、記録は残る。"""
        recorders = [step for step in steps if step.startswith("record_")]
        assert recorders
        assert max(map(steps.index, recorders)) < steps.index("launch_dashboard")

    def test_session_is_verified_on_stop(self):
        assert "verify_session" in run_event.STEPS["Stop"]

    @pytest.mark.parametrize("event", ["Stop", "SessionEnd"])
    def test_assistant_usage_is_collected(self, event):
        """Issue #141: 最後の Stop より後に終わった subagent の usage は SessionEnd で拾う。"""
        assert "record_assistant_usage" in run_event.STEPS[event]

    def test_archive_is_launched_on_session_start(self):
        """Issue #30 Phase C"""
        assert "launch_archive" in run_event.STEPS["SessionStart"]


class TestPhase30Files:
    """Issue #30 で追加された主要ファイルの存在確認。"""

    def test_archive_usage_script_exists(self):
        assert (PROJECT_ROOT / "scripts" / "archive_usage.py").exists()

    def test_launch_archive_hook_exists(self):
        assert (PROJECT_ROOT / "hooks" / "launch_archive.py").exists()

    def test_append_helper_exists(self):
        assert (PROJECT_ROOT / "analyzer" / "hot_append.py").exists()

    def test_launcher_common_exists(self):
        assert (PROJECT_ROOT / "analyzer" / "platform" / "process.py").exists()

    def test_archive_loader_exists(self):
        assert (PROJECT_ROOT / "analyzer" / "archive" / "loader.py").exists()

    def test_usage_archive_command_exists(self):
        assert (PROJECT_ROOT / "commands" / "usage-archive.md").exists()


class TestIssue52Files:
    """Issue #52 (ライブダッシュボード再起動) で追加された主要ファイルの存在確認。"""

    def test_restart_dashboard_script_exists(self):
        assert (PROJECT_ROOT / "scripts" / "restart_dashboard.py").exists()

    def test_restart_dashboard_command_exists(self):
        assert (PROJECT_ROOT / "commands" / "restart-dashboard.md").exists()

