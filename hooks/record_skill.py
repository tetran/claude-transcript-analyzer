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

from analyzer.hot_append import append_event, append_event_unless  # noqa: E402

_DEFAULT_PATH = Path.home() / ".claude" / "transcript-analyzer" / "usage.jsonl"
DATA_FILE = Path(os.environ.get("USAGE_JSONL", str(_DEFAULT_PATH)))

BUILTIN_COMMANDS = frozenset([
    "/exit", "/clear", "/help", "/compact", "/mcp", "/config",
    "/model", "/resume", "/context", "/skills", "/hooks", "/fast",
])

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


_SLASH_COMMAND_RE = re.compile(r"^/[A-Za-z0-9][\w\-]*")

DEDUP_WINDOW_SECONDS = 5
# submit と expansion の間に別 session の Stop が assistant_usage をまとめて追記する。
# 16 KiB では足りない (実データの 1 回分は最大約 270 KB)。
_DEDUP_TAIL_BYTES = 512 * 1024


def _read_recent_slash_commands() -> list[dict]:
    if not DATA_FILE.exists():
        return []
    try:
        with DATA_FILE.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            seek_pos = max(0, size - _DEDUP_TAIL_BYTES)
            f.seek(seek_pos)
            tail = f.read().decode("utf-8", errors="ignore")
    except OSError:
        return []
    events = []
    for line in tail.splitlines():
        if '"user_slash_command"' not in line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def _seconds_between(event: dict, other: dict) -> float:
    try:
        delta = datetime.fromisoformat(event["timestamp"]) - datetime.fromisoformat(other["timestamp"])
    except (KeyError, TypeError, ValueError):
        return float("inf")
    return abs(delta.total_seconds())


def _is_same_command(submitted: str, expanded: str) -> bool:
    """`/name` と打つと expansion 側だけ `/plugin:name` に解決されることがある。"""
    return expanded == submitted or expanded.endswith(":" + submitted.removeprefix("/"))


def _is_same_invocation(event: dict, recorded: dict) -> bool:
    """1 回の起動を submit / expansion の両 hook が観測したものか。
    同じ hook 同士は連打 (別々の起動) なので一致させない。
    過去フォーマット (source 欄なし) は expansion 由来とみなす。"""
    if recorded.get("event_type") != "user_slash_command":
        return False
    if recorded.get("session_id") != event["session_id"]:
        return False
    is_submit = event["source"] == "submit"
    if (recorded.get("source") == "submit") == is_submit:
        return False
    # `/a /b` は 1 つの prompt_id で expansion が複数回発火するため、
    # prompt_id が一致していてもコマンド名の照合は省けない。
    submitted, expanded = (event, recorded) if is_submit else (recorded, event)
    if not _is_same_command(submitted.get("skill", ""), expanded.get("skill", "")):
        return False
    if event.get("prompt_id") and recorded.get("prompt_id"):
        return event["prompt_id"] == recorded["prompt_id"]
    return _seconds_between(event, recorded) <= DEDUP_WINDOW_SECONDS


def _record_slash_command(command: str, source: str, data: dict) -> None:
    event = {
        "event_type": "user_slash_command",
        "skill": command,
        "args": "",
        "source": source,
        "project": _project_from_cwd(data.get("cwd", "")),
        "session_id": data.get("session_id", ""),
        "timestamp": _now_iso(),
    }
    if data.get("prompt_id"):
        event["prompt_id"] = data["prompt_id"]
    append_event_unless(
        DATA_FILE,
        event,
        lambda: any(_is_same_invocation(event, ev) for ev in _read_recent_slash_commands()),
    )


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
        if not _SLASH_COMMAND_RE.match(token):
            return
        command = token
    if command in BUILTIN_COMMANDS:
        return
    _record_slash_command(command, "submit", data)


def main() -> None:
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        sys.exit(0)

    event_name = data.get("hook_event_name", "")
    if event_name == "PostToolUse":
        _handle_post_tool_use(data)
    elif event_name == "PostToolUseFailure":
        _handle_post_tool_use_failure(data)
    elif event_name == "UserPromptSubmit":
        _handle_user_prompt_submit(data)
    elif event_name == "UserPromptExpansion":
        _handle_user_prompt_expansion(data)


if __name__ == "__main__":
    main()

