"""tests/test_builtin_commands.py — 組み込みコマンドの扱いが、記録・照合・rescan で揃うことのテスト (Issue #147)"""
import json

import pytest

from analyzer.rescan.transcripts import _extract_events_from_row
from hooks import record_skill, verify_session

NOT_COUNTED = [
    pytest.param("/login", id="built-in"),
    pytest.param("/usage", id="built-in-with-aliases"),
    pytest.param("/cost", id="alias-with-its-own-row"),
    pytest.param("/quit", id="alias-in-the-description"),
    pytest.param("/bashes", id="alias-worded-as-also-available"),
    pytest.param("/plugins", id="alias-missing-from-the-commands-page"),
    pytest.param("/marketplace", id="second-alias-missing-from-the-commands-page"),
    pytest.param("/extra-usage", id="former-name"),
    pytest.param("/init", id="built-in-expanded-into-a-prompt"),
    pytest.param("/vim", id="removed"),
    pytest.param("/design-login", id="removed-listed-with-others"),
    *(
        pytest.param(command, id=f"common-{command.removeprefix('/')}")
        for command in (
            "/mcp", "/config", "/model", "/resume", "/context", "/skills", "/hooks", "/fast",
        )
    ),
]

COUNTED = [
    pytest.param("/simplify", id="bundled-skill"),
    pytest.param("/deep-research", id="bundled-workflow"),
    pytest.param("/review", id="bundled-skill-alias-with-its-own-row"),
    pytest.param("/checkup", id="bundled-skill-alias-in-the-description"),
    pytest.param("/ship:steward", id="bundled-skill-alias-with-a-colon"),
    pytest.param("/ultrareview", id="bundled-skill-alias-not-marked-as-skill"),
    pytest.param("/plugin-authoring", id="built-in-plugin-skill"),
    pytest.param("/design", id="bundled-skill-with-removed-subcommands"),
    pytest.param("/my-plugin:usage", id="plugin-skill-named-like-a-built-in"),
]


def _transcript_row(command: str) -> dict:
    name = command.removeprefix("/")
    return {
        "type": "user",
        "sessionId": "s1",
        "cwd": "/p/proj",
        "timestamp": "2026-03-01T10:00:00.000Z",
        "message": {
            "role": "user",
            "content": f"<command-message>{name}</command-message>\n<command-name>{command}</command-name>",
        },
    }


@pytest.fixture
def record(tmp_path, monkeypatch):
    usage_file = tmp_path / "usage.jsonl"
    monkeypatch.setattr(record_skill, "DATA_FILE", usage_file)
    monkeypatch.setenv("USAGE_JSONL_LOCK", str(tmp_path / "usage.lock"))

    def recorded_skills(handler, **payload) -> list[str]:
        handler({"session_id": "s1", "cwd": "/p/proj", **payload})
        if not usage_file.exists():
            return []
        return [json.loads(line)["skill"] for line in usage_file.read_text(encoding="utf-8").splitlines()]

    return recorded_skills


def _submit(record, command: str) -> list[str]:
    return record(record_skill._handle_user_prompt_submit, prompt=f"{command} arg")


def _expand(record, command: str, source: str) -> list[str]:
    return record(
        record_skill._handle_user_prompt_expansion,
        expansion_type="slash_command",
        command_name=command.removeprefix("/"),
        command_source=source,
    )


def _missing_types(tmp_path, command: str) -> list[list[str]]:
    transcript, usage, alerts = (tmp_path / f"{n}.jsonl" for n in ("transcript", "recorded", "alerts"))
    transcript.write_text(json.dumps(_transcript_row(command)) + "\n", encoding="utf-8")
    verify_session.handle_stop("s1", "/p/proj", transcript, usage, alerts)
    if not alerts.exists():
        return []
    return [json.loads(line)["missing_types"] for line in alerts.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("command", NOT_COUNTED)
class TestNotCounted:
    def test_submit_is_not_recorded(self, record, command):
        assert _submit(record, command) == []

    def test_expansion_is_not_recorded(self, record, command):
        assert _expand(record, command, "builtin") == []

    def test_rescan_skips_it(self, command):
        assert _extract_events_from_row(_transcript_row(command)) == []

    def test_verify_does_not_expect_it(self, tmp_path, command):
        assert _missing_types(tmp_path, command) == []


@pytest.mark.parametrize("command", COUNTED)
class TestCounted:
    def test_submit_is_recorded(self, record, command):
        assert _submit(record, command) == [command]

    def test_expansion_is_recorded(self, record, command):
        assert _expand(record, command, "bundled") == [command]

    def test_rescan_extracts_it(self, command):
        assert [ev["skill"] for ev in _extract_events_from_row(_transcript_row(command))] == [command]

    def test_verify_expects_it(self, tmp_path, command):
        assert _missing_types(tmp_path, command) == [["user_slash_command"]]


def test_user_defined_skill_named_like_a_built_in_is_not_recorded(record):
    """transcript では組み込みと区別できないので、hook だけが記録すると照合と rescan がずれる"""
    assert _expand(record, "/usage", "projectSettings") == []
