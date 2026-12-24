"""tests/test_rescan_dedup.py — rescan を繰り返しても、live hook と重なっても、件数が増えないことのテスト (Issue #150)"""
import gzip
import json
import os
import subprocess
import sys
import threading
from collections import Counter
from pathlib import Path

import pytest

from analyzer.platform import lock
from analyzer.rescan import transcripts
from analyzer.rescan.transcripts import scan_all, write_events_with_dedup
from hooks import record_skill, record_subagent

_CWD = "/p/proj"
_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "rescan_transcripts.py"


@pytest.fixture(autouse=True)
def usage_file(tmp_path, monkeypatch):
    path = tmp_path / "data" / "usage.jsonl"
    monkeypatch.setenv("USAGE_JSONL", str(path))
    monkeypatch.setenv("HEALTH_ALERTS_JSONL", str(tmp_path / "data" / "alerts.jsonl"))
    for name in ("USAGE_JSONL_LOCK", "ARCHIVE_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(record_skill, "DATA_FILE", path)
    monkeypatch.setattr(record_subagent, "DATA_FILE", path)
    return path


@pytest.fixture
def projects(tmp_path):
    return tmp_path / "projects"


# ---- transcript の行 ----

def _row(row_type: str, uuid: str, second: int, session: str = "s1", **fields) -> dict:
    return {
        "type": row_type, "uuid": uuid, "sessionId": session, "cwd": _CWD,
        "timestamp": f"2026-12-01T10:00:{second:02d}.000Z", **fields,
    }


def _slash_row(command: str, prompt_id: str | None, uuid: str, second: int = 0, *,
               turn_prompt_id: str | None = None, session: str = "s1") -> dict:
    ids = {"promptId": prompt_id, "turnPromptId": turn_prompt_id or prompt_id} if prompt_id else {}
    content = f"<command-message>x</command-message>\n<command-name>{command}</command-name>"
    return _row("user", uuid, second, session, message={"role": "user", "content": content}, **ids)


def _tool_row(name: str, tool_input: dict, tool_use_id: str, uuid: str, second: int = 0, *,
              session: str = "s1") -> dict:
    block = {"type": "tool_use", "name": name, "id": tool_use_id, "input": tool_input}
    return _row("assistant", uuid, second, session, message={"role": "assistant", "content": [block]})


def _skill_row(skill: str, tool_use_id: str, uuid: str, second: int = 0, **kw) -> dict:
    return _tool_row("Skill", {"skill": skill}, tool_use_id, uuid, second, **kw)


def _agent_row(agent_type: str, tool_use_id: str, uuid: str, second: int = 0, **kw) -> dict:
    return _tool_row("Agent", {"subagent_type": agent_type}, tool_use_id, uuid, second, **kw)


def _message_row(message_id: str, uuid: str, second: int = 0, *, session: str = "s1") -> dict:
    return _row("assistant", uuid, second, session, message={
        "role": "assistant", "id": message_id, "model": "claude-sonnet-4-6",
        "usage": {"input_tokens": 1, "output_tokens": 1}, "content": [],
    })


def _fork_marker(parents: list[str]) -> dict:
    return {"type": "derived-from", "v": 1, "sessions": [{"id": p, "via": "fork"} for p in parents]}


# ---- live hook ----

def _live_submit(command: str, prompt_id: str | None = None, session: str = "s1") -> None:
    ids = {"prompt_id": prompt_id} if prompt_id else {}
    record_skill._handle_user_prompt_submit({"prompt": command, "session_id": session, "cwd": _CWD, **ids})


def _live_expansion(command: str, prompt_id: str | None = None, session: str = "s1") -> None:
    ids = {"prompt_id": prompt_id} if prompt_id else {}
    record_skill._handle_user_prompt_expansion({
        "expansion_type": "slash_command", "command_name": command.removeprefix("/"),
        "session_id": session, "cwd": _CWD, **ids,
    })


def _live_skill(skill: str, tool_use_id: str) -> None:
    record_skill._handle_post_tool_use({
        "tool_name": "Skill", "tool_input": {"skill": skill}, "session_id": "s1", "cwd": _CWD,
        "tool_use_id": tool_use_id,
    })


def _live_agent(agent_type: str, tool_use_id: str) -> None:
    record_subagent._handle_post_tool_use({
        "tool_name": "Agent", "tool_input": {"subagent_type": agent_type}, "session_id": "s1",
        "cwd": _CWD, "tool_use_id": tool_use_id,
    })


# ---- helper ----

def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _write_transcript(projects: Path, rows: list[dict], session: str = "s1") -> None:
    _write_jsonl(projects / "-p-proj" / f"{session}.jsonl", rows)


def _events(usage_file: Path) -> list[dict]:
    if not usage_file.exists():
        return []
    return [json.loads(line) for line in usage_file.read_text(encoding="utf-8").splitlines()]


def _counts(usage_file: Path) -> Counter:
    return Counter(ev["event_type"] for ev in _events(usage_file))


def _skills(usage_file: Path, event_type: str = "user_slash_command") -> list[str]:
    return [ev["skill"] for ev in _events(usage_file) if ev["event_type"] == event_type]


def _rescan(projects: Path, usage_file: Path) -> None:
    write_events_with_dedup(scan_all(projects), usage_file)


_SESSION = [
    _slash_row("/a", "p1", "u1", 1),
    _slash_row("/a", "p2", "u2", 2),
    _skill_row("k", "toolu_1", "u3", 3),
    _skill_row("k", "toolu_2", "u4", 4),
    _agent_row("Explore", "toolu_3", "u5", 5),
    _agent_row("Explore", "toolu_4", "u6", 6),
    _message_row("m1", "u7", 7),
]
_SESSION_COUNTS = Counter(
    user_slash_command=2, skill_tool=2, subagent_start=2, assistant_usage=1, session_start=1,
)


class TestIdsFromTranscript:
    """live hook の記録と突き合わせる値を、transcript から取り出す"""

    def _event(self, row: dict) -> dict:
        (event,) = transcripts._extract_events_from_row(row)
        return event

    def test_skill_tool_has_tool_use_id(self):
        assert self._event(_skill_row("k", "toolu_1", "u1"))["tool_use_id"] == "toolu_1"

    def test_slash_command_has_prompt_id(self):
        assert self._event(_slash_row("/a", "p1", "u1"))["prompt_id"] == "p1"

    def test_copied_slash_command_keeps_the_original_prompt_id(self):
        """fork の写しは promptId だけが fork 先の値に変わり、turnPromptId は元の値のまま"""
        row = _slash_row("/a", "p-fork", "u1", turn_prompt_id="p1")
        assert self._event(row)["prompt_id"] == "p1"

    def test_prompt_id_without_turn_prompt_id(self):
        """`/a /b` の先頭の行や古い版の行には turnPromptId が無い"""
        row = _slash_row("/a", "p1", "u1")
        del row["turnPromptId"]
        assert self._event(row)["prompt_id"] == "p1"

    def test_prompt_id_key_is_omitted_when_absent(self):
        assert "prompt_id" not in self._event(_slash_row("/a", None, "u1"))
