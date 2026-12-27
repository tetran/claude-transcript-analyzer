#!/usr/bin/env python3
"""hooks/record_skill.py

PostToolUse(Skill) と UserPromptSubmit イベントを受け取り、
usage.jsonl にイベントを追記する。

Claude Code Hook として stdin から JSON を受け取る。
"""
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from analyzer.builtin_commands import BUILTIN_COMMANDS  # noqa: E402
from analyzer.hot_append import append_derived_event, append_event  # noqa: E402
from analyzer.slash_command import (  # noqa: E402
    COMMAND_EVENT,
    PAIR_EVENT,
    build_pair,
    find_unpaired_record,
)

_DEFAULT_PATH = Path.home() / ".claude" / "transcript-analyzer" / "usage.jsonl"
DATA_FILE = Path(os.environ.get("USAGE_JSONL", str(_DEFAULT_PATH)))

_COMMAND_NAME_RE = re.compile(r"<command-name>(/\S+)</command-name>")


def _project_from_cwd(cwd: str) -> str:
    return Path(cwd).name


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _enrich_with_post_tool_use_meta(event: dict, data: dict) -> None:
    if "duration_ms" in data:
        event["duration_ms"] = data["duration_ms"]
    if "permission_mode" in data:
        event["permission_mode"] = data["permission_mode"]
    if "tool_use_id" in data:
        event["tool_use_id"] = data["tool_use_id"]
    tool_response = data.get("tool_response")
    if isinstance(tool_response, dict) and "success" in tool_response:
        event["success"] = tool_response["success"]


def _enrich_with_failure_meta(event: dict, data: dict) -> None:
    event["success"] = False
    if "error" in data:
        event["error"] = data["error"]
    if "is_interrupt" in data:
        event["is_interrupt"] = data["is_interrupt"]
    if "duration_ms" in data:
        event["duration_ms"] = data["duration_ms"]
    if "permission_mode" in data:
        event["permission_mode"] = data["permission_mode"]
    if "tool_use_id" in data:
        event["tool_use_id"] = data["tool_use_id"]


def _handle_post_tool_use(data: dict) -> None:
    if data.get("tool_name") != "Skill":
        return
    tool_input = data.get("tool_input", {})
    event = {
        "event_type": "skill_tool",
        "skill": tool_input.get("skill", ""),
        "args": tool_input.get("args", ""),
        "project": _project_from_cwd(data.get("cwd", "")),
        "session_id": data.get("session_id", ""),
        "timestamp": _now_iso(),
    }
    _enrich_with_post_tool_use_meta(event, data)
    append_event(DATA_FILE, event)


def _handle_post_tool_use_failure(data: dict) -> None:
    if data.get("tool_name") != "Skill":
        return
    tool_input = data.get("tool_input") or {}
    event = {
        "event_type": "skill_tool",
        "skill": tool_input.get("skill", ""),
        "args": tool_input.get("args", ""),
        "project": _project_from_cwd(data.get("cwd", "")),
        "session_id": data.get("session_id", ""),
        "timestamp": _now_iso(),
    }
    _enrich_with_failure_meta(event, data)
    append_event(DATA_FILE, event)


# 使える文字を列挙しないのは、`/my.skill` のような名前まで落とさないため。名前に現れない 2 つ目の `/` でパスと見分ける。
_SLASH_COMMAND_RE = re.compile(r"/[A-Za-z0-9][^/]*")

# submit と expansion の間に別 session の Stop が assistant_usage をまとめて追記する。
# 16 KiB では足りない (実データの 1 回分は最大約 270 KB)。
_PAIRING_TAIL_BYTES = 512 * 1024


def _read_recent_slash_events() -> list[dict]:
    if not DATA_FILE.exists():
        return []
    try:
        with DATA_FILE.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            seek_pos = max(0, size - _PAIRING_TAIL_BYTES)
            f.seek(seek_pos)
            tail = f.read().decode("utf-8", errors="ignore")
    except OSError:
        return []
    events = []
    for line in tail.splitlines():
        if COMMAND_EVENT not in line and PAIR_EVENT not in line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def _pair_or_keep(event: dict) -> dict:
    recorded = find_unpaired_record(event, _read_recent_slash_events())
    return build_pair(event, recorded) if recorded else event


def _record_slash_command(command: str, source: str, data: dict) -> None:
    event = {
        "event_type": COMMAND_EVENT,
        "skill": command,
        "args": "",
        "source": source,
        "project": _project_from_cwd(data.get("cwd", "")),
        "session_id": data.get("session_id", ""),
        "timestamp": _now_iso(),
    }
    if data.get("prompt_id"):
        event["prompt_id"] = data["prompt_id"]
    append_derived_event(DATA_FILE, event, _pair_or_keep)


def _handle_user_prompt_expansion(data: dict) -> None:
    if data.get("expansion_type") != "slash_command":
        return
    raw_name = data.get("command_name", "")
    if not raw_name:
        return
    command = raw_name if raw_name.startswith("/") else "/" + raw_name
    if command in BUILTIN_COMMANDS:
        return
    _record_slash_command(command, "expansion", data)


def _handle_user_prompt_submit(data: dict) -> None:
    prompt = data.get("prompt", "")
    m = _COMMAND_NAME_RE.search(prompt)
    if m:
        command = m.group(1)
    else:
        stripped = prompt.lstrip()
        token = stripped.split()[0] if stripped.split() else ""
        if not _SLASH_COMMAND_RE.fullmatch(token):
            return
        command = token
    if command in BUILTIN_COMMANDS:
        return
    _record_slash_command(command, "submit", data)


def handle(data: dict) -> None:
    event_name = data.get("hook_event_name", "")
    if event_name == "PostToolUse":
        _handle_post_tool_use(data)
    elif event_name == "PostToolUseFailure":
        _handle_post_tool_use_failure(data)
    elif event_name == "UserPromptSubmit":
        _handle_user_prompt_submit(data)
    elif event_name == "UserPromptExpansion":
        _handle_user_prompt_expansion(data)


def main() -> None:
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        sys.exit(0)
    handle(data)


if __name__ == "__main__":
    main()

