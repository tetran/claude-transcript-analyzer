#!/usr/bin/env python3
"""hooks/record_subagent.py

PostToolUse(Task/Agent) イベントを受け取り、usage.jsonl にイベントを追記する。

Claude Code Hook として stdin から JSON を受け取る。
"""
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from analyzer.hot_append import append_event  # noqa: E402

_DEFAULT_PATH = Path.home() / ".claude" / "transcript-analyzer" / "usage.jsonl"
DATA_FILE = Path(os.environ.get("USAGE_JSONL", str(_DEFAULT_PATH)))


def _project_from_cwd(cwd: str) -> str:
    return Path(cwd).name


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


_SUBAGENT_TOOL_NAMES = {"Task", "Agent"}


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _duration_fields(data: dict) -> dict:
    """PostToolUse payload から所要時間の field を作る (Issue #137)。

    `duration_ms` は subagent の実行時間、`launch_duration_ms` は起動処理だけの時間。
    起動直後に返る status (async_launched / teammate_spawned 等) は後者になる。
    """
    tool_response = data.get("tool_response")
    response = tool_response if isinstance(tool_response, dict) else {}
    # status が無いのは、非同期起動が無かった頃の payload
    if response.get("status", "completed") != "completed":
        return {"launch_duration_ms": data["duration_ms"]} if "duration_ms" in data else {}
    if _is_number(response.get("totalDurationMs")):
        return {"duration_ms": response["totalDurationMs"]}
    return {"duration_ms": data["duration_ms"]} if "duration_ms" in data else {}


def _launched_agent_fields(data: dict) -> dict:
    """起動された subagent の ID。

    payload 直下の `agent_id` は使わない: 入れ子の起動では親 subagent の ID が入る。
    """
    tool_response = data.get("tool_response")
    agent_id = tool_response.get("agentId") if isinstance(tool_response, dict) else None
    return {"subagent_id": agent_id} if isinstance(agent_id, str) and agent_id else {}


def _enrich_with_post_tool_use_meta(event: dict, data: dict) -> None:
    event.update(_launched_agent_fields(data))
    event.update(_duration_fields(data))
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
        # duration_ms にはしない: 失敗の多くは起動の拒否 (type 不明 / 同時実行数の上限等) で、
        # 同期実行の途中で API エラーになった失敗も届くが、payload に段階を示す field は無い
        event["launch_duration_ms"] = data["duration_ms"]
    if "permission_mode" in data:
        event["permission_mode"] = data["permission_mode"]
    if "tool_use_id" in data:
        event["tool_use_id"] = data["tool_use_id"]


def _handle_post_tool_use(data: dict) -> None:
    if data.get("tool_name") not in _SUBAGENT_TOOL_NAMES:
        return
    tool_input = data.get("tool_input") or {}
    event = {
        "event_type": "subagent_start",
        "subagent_type": tool_input.get("subagent_type", ""),
        "project": _project_from_cwd(data.get("cwd", "")),
        "session_id": data.get("session_id", ""),
        "timestamp": _now_iso(),
    }
    _enrich_with_post_tool_use_meta(event, data)
    append_event(DATA_FILE, event)


def _handle_post_tool_use_failure(data: dict) -> None:
    if data.get("tool_name") not in _SUBAGENT_TOOL_NAMES:
        return
    tool_input = data.get("tool_input") or {}
    event = {
        "event_type": "subagent_start",
        "subagent_type": tool_input.get("subagent_type", ""),
        "project": _project_from_cwd(data.get("cwd", "")),
        "session_id": data.get("session_id", ""),
        "timestamp": _now_iso(),
    }
    _enrich_with_failure_meta(event, data)
    append_event(DATA_FILE, event)


def _handle_subagent_start(data: dict) -> None:
    """SubagentStart hook: ライフサイクル開始の補助記録。
    PostToolUse(Task|Agent) 経由の `subagent_start` と二重カウントしないよう
    別 event_type `subagent_lifecycle_start` を使う。集計の count には入らない。"""
    event = {
        "event_type": "subagent_lifecycle_start",
        "subagent_type": data.get("agent_type", ""),
        "project": _project_from_cwd(data.get("cwd", "")),
        "session_id": data.get("session_id", ""),
        "timestamp": _now_iso(),
    }
    if data.get("agent_id"):
        event["subagent_id"] = data["agent_id"]
    append_event(DATA_FILE, event)


def _handle_subagent_stop(data: dict) -> None:
    """SubagentStop hook payload を usage.jsonl に記録する。

    Issue #100 (#93 調査結果): 実 SubagentStop payload に `duration_ms` / `success`
    は存在しないため記録しない (=「常に False で読み捨てられていた」ガードを撤去)。
    `agent_transcript_path` が来ていれば capture (filter validation 用 evidence)。
    """
    event = {
        "event_type": "subagent_stop",
        "subagent_type": data.get("agent_type", ""),
        "subagent_id": data.get("agent_id", ""),
        "project": _project_from_cwd(data.get("cwd", "")),
        "session_id": data.get("session_id", ""),
        "timestamp": _now_iso(),
    }
    if "agent_transcript_path" in data:
        event["agent_transcript_path"] = data["agent_transcript_path"]
    append_event(DATA_FILE, event)


def handle(data: dict) -> None:
    event_name = data.get("hook_event_name", "")
    if event_name == "PostToolUse":
        _handle_post_tool_use(data)
    elif event_name == "PostToolUseFailure":
        _handle_post_tool_use_failure(data)
    elif event_name == "SubagentStart":
        _handle_subagent_start(data)
    elif event_name == "SubagentStop":
        _handle_subagent_stop(data)


def main() -> None:
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        sys.exit(0)
    handle(data)


if __name__ == "__main__":
    main()

