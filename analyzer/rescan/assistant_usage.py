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
- Stop と SessionEnd は重なりうるので、最後の確認と追記は 1 つの排他 lock の中で行う。

silent contract: Stop hook をブロックしないため、parse error / IO error は
全て silent skip (= sys.exit(0))。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, NamedTuple

from analyzer.hot_append import append_selected_events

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


def _parse_events(lines: list[bytes], event_types: frozenset[str]) -> Iterator[dict]:
    markers = tuple(f'"{event_type}"'.encode() for event_type in event_types)
    for line in lines:
        # 全行の JSON parse は大きな usage.jsonl で遅いので、対象の種別を含む行だけ parse する
        if not any(marker in line for marker in markers):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("event_type") in event_types:
            yield ev


def _message_key(ev: dict) -> tuple[str, str]:
    return (ev.get("session_id") or "", ev.get("message_id") or "")


_USAGE_EVENT_TYPES = frozenset({"assistant_usage"})

# web-fetch の SubagentStart / SubagentStop は plugin の hook に届かないので、
# PostToolUse(Agent) 由来の subagent_start も見る (Issue #141)
_AGENT_ID_EVENT_TYPES = frozenset(
    {"subagent_start", "subagent_lifecycle_start", "subagent_stop"}
)


def _message_keys(lines: list[bytes]) -> set[tuple[str, str]]:
    return {
        key for key in map(_message_key, _parse_events(lines, _USAGE_EVENT_TYPES)) if all(key)
    }


def _valid_agent_ids(lines: list[bytes], session_id: str) -> set[str]:
    """当該 session の valid_agent_ids を返す (live hook 専用)。

    Issue #93 filter rule: subagent_type != "" の event に紐づく agent_id のみ。
    """
    return {
        ev["subagent_id"]
        for ev in _parse_events(lines, _AGENT_ID_EVENT_TYPES)
        if ev.get("session_id") == session_id and ev.get("subagent_id") and ev.get("subagent_type")
    }


def scan_dedup_keys(data_file: Path) -> set:
    """全期間の `(session_id, message_id)` dedup set を返す (rescan 用)。

    session 引数を取らない: rescan は全 session 横断で dedup する必要があるため。
    """
    try:
        return _message_keys(data_file.read_bytes().split(b"\n"))
    except OSError:
        return set()


class _Snapshot(NamedTuple):
    """ある時点の usage.jsonl から読み取った状態と、読み終えた位置。"""

    message_keys: set[tuple[str, str]]
    valid_agent_ids: set[str]
    inode: int | None  # file がまだ無ければ None
    offset: int  # 最後に読んだ完全な行の直後


def _read_snapshot(data_file: Path, session_id: str) -> _Snapshot:
    try:
        with data_file.open("rb") as f:
            inode = os.fstat(f.fileno()).st_ino
            content = f.read()
    except OSError:
        return _Snapshot(set(), set(), None, 0)
    # lock 無しで読むので、末尾は他の hook が書きかけの行かもしれない
    offset = content.rfind(b"\n") + 1
    lines = content[:offset].split(b"\n")
    return _Snapshot(_message_keys(lines), _valid_agent_ids(lines, session_id), inode, offset)


def _message_keys_added_since(data_file: Path, snapshot: _Snapshot) -> set[tuple[str, str]]:
    """snapshot より後に記録された message の key。追記と同じ排他 lock の中で呼ぶ。

    lock を短くするため、増えた分だけを読む。archive は file を差し替え、rescan の
    --overwrite は短く書き直すので、そのときは位置が意味を持たず、全体を読み直す。
    """
    try:
        with data_file.open("rb") as f:
            stat = os.fstat(f.fileno())
            if stat.st_ino == snapshot.inode and stat.st_size >= snapshot.offset:
                f.seek(snapshot.offset)
            return _message_keys(f.read().split(b"\n"))
    except OSError:
        return set()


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

    snapshot = _read_snapshot(data_file, session_id)
    existing_keys = set(snapshot.message_keys)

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
            if not agent_id or agent_id not in snapshot.valid_agent_ids:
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

    if not new_events:
        return

    def drop_recorded_meanwhile(events: list[dict]) -> list[dict]:
        recorded = _message_keys_added_since(data_file, snapshot)
        return [ev for ev in events if _message_key(ev) not in recorded]

    append_selected_events(data_file, new_events, drop_recorded_meanwhile)
