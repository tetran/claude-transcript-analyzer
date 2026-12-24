"""analyzer/rescan/transcripts.py — 過去トランスクリプト遡及スキャンの共通コア。

~/.claude/projects/ 以下の過去のトランスクリプト（.jsonl）を遡って解析し、
usage.jsonl を一から作り直す（または追記する）ためのロジック。

Claude Code Hooks は導入後のイベントしか記録できないため、
このコアで過去の使用履歴を遡及して収集できる。CLI 起動口は
`scripts/rescan_transcripts.py`。
"""
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

from analyzer.builtin_commands import BUILTIN_COMMANDS
from analyzer.rescan.assistant_usage import (
    extract_assistant_usage,
    agent_id_from_filename,
    scan_dedup_keys,
)


def _scan_existing_session_ids(data_file: Path) -> set[str]:
    """既存 usage.jsonl の session_start session_id 集合を返す。"""
    ids: set[str] = set()
    if not data_file.exists():
        return ids
    try:
        text = data_file.read_text(encoding="utf-8")
    except OSError:
        return ids
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if ev.get("event_type") == "session_start":
            sid = ev.get("session_id", "") or ""
            if sid:
                ids.add(sid)
    return ids


def write_events_with_dedup(
    events: list[dict],
    output_path: Path,
    existing_keys: set | None = None,
) -> None:
    """assistant_usage / session_start を dedup して output_path に追記。

    - assistant_usage: (session_id, message_id) first-wins
    - session_start: session_id first-wins (rescan 2 回目 / live hook 共存で重複しない)
    - その他 event (skill_tool / subagent_start 等): dedup せず append
    existing_keys が None のとき output_path から自動取得する。
    """
    if existing_keys is None:
        existing_keys = scan_dedup_keys(output_path)
    existing_session_ids = _scan_existing_session_ids(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("a", encoding="utf-8", newline="\n") as f:
        seen_keys: set = set(existing_keys)
        seen_sessions: set = set(existing_session_ids)
        for ev in events:
            et = ev.get("event_type")
            if et == "assistant_usage":
                key = (ev.get("session_id", ""), ev.get("message_id", ""))
                if key in seen_keys:
                    continue
                seen_keys.add(key)
            elif et == "session_start":
                sid = ev.get("session_id", "") or ""
                if sid in seen_sessions:
                    continue
                seen_sessions.add(sid)
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")

_DEFAULT_DATA_FILE = Path.home() / ".claude" / "transcript-analyzer" / "usage.jsonl"
DATA_FILE = Path(os.environ.get("USAGE_JSONL", str(_DEFAULT_DATA_FILE)))

SUBAGENT_TOOL_NAMES = frozenset(["Task", "Agent"])

_COMMAND_NAME_RE = re.compile(r"<command-name>(/\S+)</command-name>")


def _project_from_cwd(cwd: str) -> str:
    return Path(cwd).name


def _parse_timestamp(ts: str) -> str:
    if not ts:
        return ts
    try:
        normalized = ts.replace("Z", "+00:00")
        return datetime.fromisoformat(normalized).isoformat()
    except (ValueError, AttributeError):
        return ts


def _optional(field: str, value: str | None) -> dict:
    return {field: value} if value else {}


def _extract_events_from_row(row: dict) -> list[dict]:
    row_type = row.get("type")
    session_id = row.get("sessionId", "")
    cwd = row.get("cwd", "")
    ts = _parse_timestamp(row.get("timestamp", ""))
    project = _project_from_cwd(cwd)

    events = []

    if row_type == "assistant":
        content = row.get("message", {}).get("content", [])
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") != "tool_use":
                    continue
                name = block.get("name", "")
                inp = block.get("input") or {}

                if name == "Skill":
                    args = inp.get("args")
                    if args is None:
                        args = ""
                    events.append({
                        "event_type": "skill_tool",
                        "skill": inp.get("skill", ""),
                        "args": args,
                        "project": project,
                        "session_id": session_id,
                        "timestamp": ts,
                        **_optional("tool_use_id", block.get("id")),
                    })
                elif name in SUBAGENT_TOOL_NAMES:
                    events.append({
                        "event_type": "subagent_start",
                        "subagent_type": inp.get("subagent_type", ""),
                        "project": project,
                        "session_id": session_id,
                        "timestamp": ts,
                        **_optional("tool_use_id", block.get("id")),
                    })

    elif row_type == "user":
        content = row.get("message", {}).get("content", "")
        if isinstance(content, str):
            m = _COMMAND_NAME_RE.search(content)
            if m:
                command = m.group(1)
                if command not in BUILTIN_COMMANDS:
                    events.append({
                        "event_type": "user_slash_command",
                        "skill": command,
                        "args": "",
                        "project": project,
                        "session_id": session_id,
                        "timestamp": ts,
                        # fork で写された行は、promptId だけが fork 先の値に書き換わる
                        **_optional("prompt_id", row.get("turnPromptId") or row.get("promptId")),
                    })

    return events


def _scan_transcript_file(path: Path) -> list[dict]:
    events = []
    try:
        with path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError as e:
                    print(f"WARN: JSON parse error in {path}: {e}", file=sys.stderr)
                    continue
                events.extend(_extract_events_from_row(row))
    except OSError as e:
        print(f"WARN: cannot read {path}: {e}", file=sys.stderr)
        return []
    return events


def _find_transcript_files(transcripts_dir: Path) -> list[Path]:
    if not transcripts_dir.exists():
        print(f"WARN: {transcripts_dir} does not exist", file=sys.stderr)
        return []
    result = []
    for f in transcripts_dir.rglob("*.jsonl"):
        if f.parent.name == "subagents":
            continue
        result.append(f)
    return result


def _derive_session_metadata(path: Path) -> tuple[str, str]:
    """transcript file の最初の有効行から (cwd, timestamp) を返す。

    cwd は _project_from_cwd() に渡してプロジェクト名を正確に導出するために使う。
    encoded path の replace("-", "/") による誤変換 (my-app → app 等) を回避する。
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return "", ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        cwd = row.get("cwd", "") or ""
        ts = row.get("timestamp", "") or ""
        if cwd and ts:
            return cwd, ts
    return "", ""


def derive_valid_agent_ids_from_transcript(main_transcript_path: Path) -> set[str]:
    """main transcript の Agent 呼び出しから valid_agent_ids を構築する。

    tool_use block の id (`toolu_...`) は agent id ではない。tool_result 行の
    `toolUseResult.agentId` を、呼び出し側の subagent_type と結び付ける。
    Issue #93 filter: subagent_type != "" の呼び出しだけを対象にする。
    """
    try:
        text = main_transcript_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    typed_tool_use_ids: set[str] = set()
    agent_id_by_tool_use_id: dict[str, str] = {}
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        content = (row.get("message") or {}).get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        for block in blocks:
            if block.get("type") == "tool_use" and block.get("name") in SUBAGENT_TOOL_NAMES:
                if (block.get("input") or {}).get("subagent_type"):
                    typed_tool_use_ids.add(block.get("id", ""))
        result = row.get("toolUseResult")
        agent_id = result.get("agentId") if isinstance(result, dict) else None
        if isinstance(agent_id, str) and agent_id:
            for block in blocks:
                if block.get("type") == "tool_result":
                    agent_id_by_tool_use_id[block.get("tool_use_id", "")] = agent_id
    return {
        agent_id for tool_use_id, agent_id in agent_id_by_tool_use_id.items()
        if tool_use_id in typed_tool_use_ids
    }


def _has_typed_meta(subagent_transcript_path: Path) -> bool:
    """`agent-<id>.meta.json` に agentType があるか。

    main transcript に呼び出しが残らない入れ子の subagent と、subagent_type を省略した
    呼び出しは、meta からしか判別できない。
    """
    try:
        meta = json.loads(
            subagent_transcript_path.with_suffix(".meta.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return False
    return isinstance(meta, dict) and bool(meta.get("agentType"))


def scan_assistant_usage_for_session(
    main_transcript_path: Path,
    session_id: str,
    project: str,
) -> list[dict]:
    """main + per-subagent transcript から assistant_usage event を yield する。

    - main transcript → source="main"
    - per-subagent transcript (Issue #93 filter 適用) → source="subagent"
    """
    events: list[dict] = []

    # main transcript
    for ev in extract_assistant_usage(
        main_transcript_path,
        session_id=session_id,
        project=project,
        source="main",
    ):
        events.append(ev)

    # per-subagent transcripts
    valid_agent_ids = derive_valid_agent_ids_from_transcript(main_transcript_path)
    sa_dir = main_transcript_path.with_suffix("") / "subagents"
    if sa_dir.is_dir():
        for sa_file in sorted(sa_dir.glob("agent-*.jsonl")):
            agent_id = agent_id_from_filename(sa_file)
            if not agent_id:
                continue
            if agent_id not in valid_agent_ids and not _has_typed_meta(sa_file):
                continue
            for ev in extract_assistant_usage(
                sa_file,
                session_id=session_id,
                project=project,
                source="subagent",
            ):
                events.append(ev)

    return events


def scan_all(transcripts_dir: Path) -> list[dict]:
    files = _find_transcript_files(transcripts_dir)
    all_events = []
    for f in files:
        print(f"Scanning {f} ...", file=sys.stderr)
        all_events.extend(_scan_transcript_file(f))
        session_id = f.stem
        cwd, first_ts = _derive_session_metadata(f)
        project = _project_from_cwd(cwd) if cwd else ""
        if first_ts:
            all_events.append({
                "event_type": "session_start",
                "session_id": session_id,
                "project": project,
                "timestamp": _parse_timestamp(first_ts),
            })
        all_events.extend(
            scan_assistant_usage_for_session(f, session_id=session_id, project=project)
        )

    def sort_key(ev: dict) -> str:
        ts = ev.get("timestamp", "")
        if not ts:
            return "\xff"  # timestamp なしは末尾
        return ts

    all_events.sort(key=sort_key)
    return all_events


def write_events(events: list[dict], output_path: Path, append: bool = False) -> None:
    # newline="\n" 固定で Windows text mode の \r\n 変換を抑止 (Issue #24)。
    output_path.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if append else "w"
    with output_path.open(mode, encoding="utf-8", newline="\n") as f:
        for ev in events:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
