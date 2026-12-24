"""analyzer/rescan/assistant_usage.py — transcript から token / model 観測を
集めて `assistant_usage` event を導出する共通コア (Issue #99)。

live Stop hook (`hooks/record_assistant_usage.py`) と rescan
(`analyzer/rescan/transcripts.py`) の両方から利用される。

収集経路:
- メイン session transcript (hook 入力 `transcript_path`) ← `source="main"`
- per-subagent transcript (`<session_dir>/subagents/agent-<agent_id>.jsonl`) ←
  `source="subagent"`。Issue #93 で確定した `subagent_type == ""` filter rule を
  適用し、type 入り invocation のみ対象とする。

live hook は Stop と SessionEnd の両方で動く (Issue #141)。Stop の時点では、実行中の
background subagent や書き込みが遅れた transcript の末尾がまだ読めない。次の Stop が
続きを拾うが、最後の Stop より後の分は SessionEnd でしか拾えない。

dedup:
- `(session_id, message_id)` first-wins。既存 `usage.jsonl` を line scan して
  set 化、新規分のみ append。同 message_id を main / subagent 経路で二重観測
  しても 1 件に収束。

silent contract: Stop hook をブロックしないため、parse error / IO error は
全て silent skip (= sys.exit(0))。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from analyzer.hot_append import append_event

_DEFAULT_PATH = Path.home() / ".claude" / "transcript-analyzer" / "usage.jsonl"
DATA_FILE = Path(os.environ.get("USAGE_JSONL", str(_DEFAULT_PATH)))


def _project_from_cwd(cwd: str) -> str:
    if not cwd:
        return ""
    return Path(cwd).name


def _parse_iso(ts: str) -> datetime | None:
    """ISO 8601 を parse し、tz-aware のみを valid とする (naive は drop / spec)。

    Python 3.11+ は `Z` suffix を fromisoformat で受けるが、それ以前のバージョン
    が混ざる環境でも動くよう Z → +00:00 fallback を持つ。
    """
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        if ts.endswith("Z"):
            try:
                dt = datetime.fromisoformat(ts[:-1] + "+00:00")
            except ValueError:
                return None
        else:
            return None
    if dt.tzinfo is None:
        return None  # naive は drop
    return dt


def _cache_creation_1h_tokens(usage: dict) -> int | None:
    """`cache_creation` 内訳から 1h TTL 分の cache write token を取り出す。

    内訳が無い / 値が整数でない transcript は None (= 未観測) とし、観測された 0 と区別する。
    """
    breakdown = usage.get("cache_creation")
    if not isinstance(breakdown, dict):
        return None
    tokens = breakdown.get("ephemeral_1h_input_tokens")
    if tokens is None:
        return 0
    # bool は int の subclass なので type で比較する
    return tokens if type(tokens) is int else None


def _extract_assistant_usage(
    transcript_path: Path,
    *,
    session_id: str,
    project: str,
    source: str,
) -> Iterator[dict]:
    """transcript の各 line から assistant_usage event 候補を yield する。

    skip 規律:
    - JSON parse 失敗 → skip
    - `message.role != "assistant"` → skip
    - `message.usage` 欠損 → skip
    - `message.id` 欠損 → skip (dedup key を作れない)
    - timestamp parse 失敗 / naive → skip
    """
    try:
        # 書き込み途中の transcript は末尾が文字の途中で切れることがある。strict だと
        # 読み終えられず、書き終わった行まで失う
        text = transcript_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        msg = rec.get("message")
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        usage = msg.get("usage")
        if not isinstance(usage, dict):
            continue
        msg_id = msg.get("id") or ""
        if not msg_id:
            continue
        dt = _parse_iso(rec.get("timestamp", ""))
        if dt is None:
            continue
        ts_iso = dt.astimezone(timezone.utc).isoformat()

        ev = {
            "event_type": "assistant_usage",
            "project": project,
            "session_id": session_id,
            "timestamp": ts_iso,
            "model": msg.get("model", "") or "",
            "input_tokens": int(usage.get("input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
            # transcript の `_input_tokens` サフィックスを event field では `_tokens` に統一
            "cache_read_tokens": int(usage.get("cache_read_input_tokens") or 0),
            "cache_creation_tokens": int(usage.get("cache_creation_input_tokens") or 0),
            # cache_creation_tokens (5m + 1h の合計) のうち 1h TTL 分
            "cache_creation_1h_tokens": _cache_creation_1h_tokens(usage),
            "message_id": msg_id,
            "service_tier": usage.get("service_tier"),
            "inference_geo": usage.get("inference_geo"),
            "source": source,
        }
        yield ev


def scan_dedup_keys(data_file: Path) -> set:
    """全期間の `(session_id, message_id)` dedup set を返す (rescan / live 共用)。

    session 引数を取らない: rescan は全 session 横断で dedup する必要があるため。
    """
    existing_keys: set = set()
    if not data_file.exists():
        return existing_keys
    try:
        text = data_file.read_text(encoding="utf-8")
    except OSError:
        return existing_keys
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if ev.get("event_type") == "assistant_usage":
            sid = ev.get("session_id", "") or ""
            mid = ev.get("message_id", "") or ""
            if sid and mid:
                existing_keys.add((sid, mid))
    return existing_keys


# web-fetch の SubagentStart / SubagentStop は plugin の hook に届かないので、
# PostToolUse(Agent) 由来の subagent_start も見る (Issue #141)
_AGENT_ID_EVENT_TYPES = frozenset(
    {"subagent_start", "subagent_lifecycle_start", "subagent_stop"}
)


def _scan_valid_agent_ids(data_file: Path, session_id: str) -> set:
    """当該 session の valid_agent_ids を返す (live hook 専用)。

    Issue #93 filter rule: subagent_type != "" の event に紐づく agent_id のみ。
    """
    valid_agent_ids: set = set()
    if not data_file.exists():
        return valid_agent_ids
    try:
        text = data_file.read_text(encoding="utf-8")
    except OSError:
        return valid_agent_ids
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if ev.get("event_type") in _AGENT_ID_EVENT_TYPES:
            if ev.get("session_id", "") != session_id:
                continue
            agent_id = ev.get("subagent_id", "") or ""
            sub_type = ev.get("subagent_type", "") or ""
            if agent_id and sub_type:
                valid_agent_ids.add(agent_id)
    return valid_agent_ids


def _scan_existing_state(data_file: Path, session_id: str) -> tuple[set, set]:
    """既存 `usage.jsonl` を 1 pass scan して dedup set + valid agent_ids を作る。

    live hook 振る舞い不変の wrapper。内部で scan_dedup_keys + _scan_valid_agent_ids に dispatch。
    """
    return scan_dedup_keys(data_file), _scan_valid_agent_ids(data_file, session_id)


extract_assistant_usage = _extract_assistant_usage


def _subagent_dir(transcript_path: Path) -> Path:
    """`<encoded-cwd>/<session_id>.jsonl` → `<encoded-cwd>/<session_id>/subagents/`."""
    return transcript_path.with_suffix("") / "subagents"


def _agent_id_from_filename(file_path: Path) -> str:
    """`agent-<agent_id>.jsonl` → `<agent_id>`. prefix が違えば空文字。"""
    stem = file_path.stem
    if stem.startswith("agent-"):
        return stem[len("agent-"):]
    return ""


agent_id_from_filename = _agent_id_from_filename


def handle_stop(payload: dict, *, data_file: Path | None = None) -> None:
    """Stop / SessionEnd hook の処理本体。transcript を読んで新規 assistant_usage を append。"""
    if data_file is None:
        data_file = DATA_FILE

    transcript_path_str = payload.get("transcript_path", "")
    if not transcript_path_str:
        return
    transcript_path = Path(transcript_path_str)

    session_id = payload.get("session_id", "") or ""
    if not session_id:
        return
    cwd = payload.get("cwd", "") or ""
    project = _project_from_cwd(cwd)

    existing_keys, valid_agent_ids = _scan_existing_state(data_file, session_id)

    new_events: list[dict] = []

    # main session transcript (source="main")
    if transcript_path.exists():
        for ev in _extract_assistant_usage(
            transcript_path,
            session_id=session_id,
            project=project,
            source="main",
        ):
            key = (ev["session_id"], ev["message_id"])
            if key in existing_keys:
                continue
            existing_keys.add(key)  # 同 transcript 内重複 + main↔subagent 二重観測の dedup
            new_events.append(ev)

    # per-subagent transcripts (source="subagent")
    sa_dir = _subagent_dir(transcript_path)
    if sa_dir.is_dir():
        for sa_file in sorted(sa_dir.glob("agent-*.jsonl")):
            agent_id = _agent_id_from_filename(sa_file)
            if not agent_id or agent_id not in valid_agent_ids:
                # Issue #93 filter rule: type 入り invocation のみ
                continue
            for ev in _extract_assistant_usage(
                sa_file,
                session_id=session_id,
                project=project,
                source="subagent",
            ):
                key = (ev["session_id"], ev["message_id"])
                if key in existing_keys:
                    continue
                existing_keys.add(key)
                new_events.append(ev)

    for ev in new_events:
        append_event(data_file, ev)
