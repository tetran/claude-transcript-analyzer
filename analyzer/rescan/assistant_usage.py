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
- 1 つの transcript の中で同じ message の行が複数あれば、usage を読めた最後の行を使う。
  先の行は書きかけのことがある (Issue #162)。
- 記録済みの event に対しては `message_id` first-wins。既存 `usage.jsonl` を line scan
  して set 化、新規分のみ append。main / subagent 経路の二重観測も、fork 先の transcript に写された
  fork 元の message も、1 件に収束する (Issue #158)。
- Stop と SessionEnd は重なりうるので、最後の確認と追記は 1 つの排他 lock の中で行う。

silent contract: Stop hook をブロックしないため、parse error / IO error は
全て silent skip (= sys.exit(0))。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, NamedTuple

from analyzer.hot_append import append_selected_events
from analyzer.usage_log import Position, parse_events, read_later_lines, read_lines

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


def _token_count(value: object) -> int:
    if value is None:
        return 0
    # bool は int の subclass なので type で比較する
    if type(value) not in (int, float):
        raise TypeError(f"not a number: {value!r}")
    return int(value)


def _token_counts(usage: dict) -> dict[str, int] | None:
    """token 数を event field の名前で返す。欠損と null は 0、数値として読めない値があれば None。"""
    try:
        return {
            "input_tokens": _token_count(usage.get("input_tokens")),
            "output_tokens": _token_count(usage.get("output_tokens")),
            # transcript の `_input_tokens` サフィックスを event field では `_tokens` に統一
            "cache_read_tokens": _token_count(usage.get("cache_read_input_tokens")),
            "cache_creation_tokens": _token_count(usage.get("cache_creation_input_tokens")),
        }
    except (TypeError, ValueError, OverflowError):
        return None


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


def _speed(usage: dict) -> str | None:
    """`usage.speed`。未知の文字列はそのまま残し、文字列以外は None (= 未観測) とする。"""
    speed = usage.get("speed")
    return speed if isinstance(speed, str) else None


def _extract_assistant_usage(
    transcript_path: Path,
    *,
    session_id: str,
    project: str,
    source: str,
    on_unreadable: Callable[[Path, Exception], None] = lambda path, error: None,
) -> Iterator[dict]:
    """transcript から assistant_usage event 候補を、message ごとに 1 件 yield する。

    同じ message の行が複数あれば、usage を読めた最後の行の値を使う。timestamp と順序は、usage を
    読めた最初の行のもの。

    skip 規律:
    - JSON parse 失敗 → skip
    - `message.role != "assistant"` → skip
    - `message.usage` 欠損 → skip
    - token の値を数値として読めない → skip
    - `message.id` 欠損 → skip (dedup key を作れない)
    - timestamp parse 失敗 / naive → skip
    - 2 行目以降で `output_tokens` が整数でない → skip (読めた usage を残す)
    """
    try:
        # 書き込み途中の transcript は末尾が文字の途中で切れることがある。strict だと
        # 読み終えられず、書き終わった行まで失う
        text = transcript_path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        on_unreadable(transcript_path, e)
        return
    events: dict[str, dict] = {}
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
        token_counts = _token_counts(usage)
        if token_counts is None:
            continue
        msg_id = msg.get("id") or ""
        if not msg_id:
            continue
        dt = _parse_iso(rec.get("timestamp", ""))
        if dt is None:
            continue
        earlier = events.get(msg_id)
        if earlier and type(usage.get("output_tokens")) is not int:
            continue
        ts_iso = earlier["timestamp"] if earlier else dt.astimezone(timezone.utc).isoformat()

        events[msg_id] = {
            "event_type": "assistant_usage",
            "project": project,
            "session_id": session_id,
            "timestamp": ts_iso,
            "model": msg.get("model", "") or "",
            **token_counts,
            # cache_creation_tokens (5m + 1h の合計) のうち 1h TTL 分
            "cache_creation_1h_tokens": _cache_creation_1h_tokens(usage),
            "message_id": msg_id,
            "service_tier": usage.get("service_tier"),
            "inference_geo": usage.get("inference_geo"),
            "speed": _speed(usage),
            "source": source,
        }
    yield from events.values()


def _message_key(ev: dict) -> str:
    # session_id を含めない: fork で写された message は、session_id だけが変わる
    return ev.get("message_id") or ""


_USAGE_EVENT_TYPES = frozenset({"assistant_usage"})

# web-fetch の SubagentStart / SubagentStop は plugin の hook に届かないので、
# PostToolUse(Agent) 由来の subagent_start も見る (Issue #141)
_AGENT_ID_EVENT_TYPES = frozenset(
    {"subagent_start", "subagent_lifecycle_start", "subagent_stop"}
)


def _message_keys(lines: list[bytes]) -> set[str]:
    return {
        key for key in map(_message_key, parse_events(lines, _USAGE_EVENT_TYPES)) if key
    }


def _valid_agent_ids(lines: list[bytes], session_id: str) -> set[str]:
    """当該 session の valid_agent_ids を返す (live hook 専用)。

    Issue #93 filter rule: subagent_type != "" の event に紐づく agent_id のみ。
    """
    return {
        ev["subagent_id"]
        for ev in parse_events(lines, _AGENT_ID_EVENT_TYPES)
        if ev.get("session_id") == session_id and ev.get("subagent_id") and ev.get("subagent_type")
    }


class _Snapshot(NamedTuple):
    """ある時点の usage.jsonl から読み取った状態と、読み終えた位置。"""

    message_keys: set[str]
    valid_agent_ids: set[str]
    position: Position


def _read_snapshot(data_file: Path, session_id: str) -> _Snapshot:
    lines, position = read_lines(data_file)
    return _Snapshot(_message_keys(lines), _valid_agent_ids(lines, session_id), position)


def _message_keys_added_since(data_file: Path, snapshot: _Snapshot) -> set[str]:
    """snapshot より後に記録された message の key。追記と同じ排他 lock の中で呼ぶ。"""
    return _message_keys(read_later_lines(data_file, snapshot.position).lines)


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
            key = _message_key(ev)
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
                key = _message_key(ev)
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
