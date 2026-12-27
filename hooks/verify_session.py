#!/usr/bin/env python3
"""hooks/verify_session.py

Stop hook: セッション終了時にトランスクリプトと usage.jsonl を照合し、
差分があれば ~/.claude/transcript-analyzer/health_alerts.jsonl に記録する。

差分はイベント種別ごとの件数で比較する（timestamp は除外）。
同一セッションで同一の差分が既にアラートとして記録済みの場合は重複記録しない。
"""

import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

# analyzer パッケージを import するため repo root を sys.path に追加
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from analyzer.rescan.assistant_usage import _parse_iso  # noqa: E402
from analyzer.rescan.transcripts import _extract_events_from_row  # noqa: E402

_DEFAULT_DATA_FILE = Path.home() / ".claude" / "transcript-analyzer" / "usage.jsonl"
_DEFAULT_ALERTS_FILE = (
    Path.home() / ".claude" / "transcript-analyzer" / "health_alerts.jsonl"
)

DATA_FILE = Path(os.environ.get("USAGE_JSONL", str(_DEFAULT_DATA_FILE)))
ALERTS_FILE = Path(os.environ.get("HEALTH_ALERTS_JSONL", str(_DEFAULT_ALERTS_FILE)))


def _read_jsonl(path: Path) -> list[dict]:
    """JSONL の object 行を返す。壊れた行 (書き込み途中の末尾など) は飛ばす。"""
    rows = []
    # errors="replace": 書き込み途中の末尾は、文字の途中で切れることもある
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def _load_usage_events_for_session(usage_file: Path, session_id: str) -> list[dict]:
    """usage.jsonl から指定 session_id のイベントを読み込む。"""
    if not usage_file.exists():
        return []
    return [ev for ev in _read_jsonl(usage_file) if ev.get("session_id") == session_id]


def _content(row: dict):
    message = row.get("message")
    return message.get("content") if isinstance(message, dict) else row.get("content")


def _blocks(row: dict) -> list[dict]:
    content = _content(row)
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _failed_tool_use_ids(rows: list[dict]) -> set[str]:
    return {
        block.get("tool_use_id", "")
        for row in rows
        for block in _blocks(row)
        if block.get("type") == "tool_result" and block.get("is_error")
    }


def _local_command_uuids(rows: list[dict]) -> set[str]:
    """prompt に展開されず、Claude Code の中だけで処理されたコマンドの行。

    直後の子の行が `<local-command-stdout>` になる。
    """
    return {
        row["parentUuid"]
        for row in rows
        if row.get("parentUuid") and str(_content(row)).startswith("<local-command-stdout>")
    }


def _only_tool_uses(row: dict, tool_use_ids: set[str]) -> dict:
    kept = [block for block in _blocks(row) if block.get("id") in tool_use_ids]
    return {**row, "message": {"content": kept}}


def _without_tool_uses(row: dict, tool_use_ids: set[str]) -> dict:
    if not any(block.get("id") in tool_use_ids for block in _blocks(row)):
        return row
    kept = [block for block in _blocks(row) if block.get("id") not in tool_use_ids]
    return {**row, "message": {**row["message"], "content": kept}}


def _recording_started_at(usage_events: list[dict]) -> datetime | None:
    """このセッションで hook が最初に記録した時刻。

    assistant_usage は除く: timestamp が hook の実行時刻でなく、transcript からの写し。
    """
    recorded_at = [
        _parse_iso(ev.get("timestamp", ""))
        for ev in usage_events
        if ev.get("event_type") != "assistant_usage"
    ]
    return min((t for t in recorded_at if t), default=None)


def _is_before(row: dict, started_at: datetime | None) -> bool:
    # 記録が 1 件も無いときは絞らない: hook が全く動いていない異常を見逃す
    if started_at is None:
        return False
    timestamp = _parse_iso(row.get("timestamp", ""))
    return timestamp is not None and timestamp < started_at


def _expected_events(rows: list[dict], usage_events: list[dict]) -> list[dict]:
    """transcript の行のうち、hook が記録したはずの event。次を除く。

    - 記録開始より前の履歴: fork 元からの写し、プラグイン導入前、archive 済みの分
    - 実行前に拒否された (入力の検証エラー / 権限の拒否)、または中断された tool:
      PostToolUse も PostToolUseFailure も発火しない
    - prompt に展開されないコマンド
    """
    # 記録済みの tool は、上の条件に当たっても除かない: usage 側だけが 1 件多くなり、
    # 別の記録漏れを打ち消す。transcript は呼び出し時刻、usage は完了後の時刻なので、
    # 記録開始をまたいで実行された tool は開始より前に見える
    recorded_ids = {ev["tool_use_id"] for ev in usage_events if ev.get("tool_use_id")}
    # PostToolUseFailure の記録だけが全滅しても検出できない: 発火しない拒否や中断と
    # 見分けられない
    unfired_ids = _failed_tool_use_ids(rows) - recorded_ids
    local_uuids = _local_command_uuids(rows)
    started_at = _recording_started_at(usage_events)
    return [
        event
        for row in rows
        if row.get("uuid") not in local_uuids
        for event in _extract_events_from_row(
            _only_tool_uses(row, recorded_ids)
            if _is_before(row, started_at)
            else _without_tool_uses(row, unfired_ids)
        )
    ]


def _alert_fingerprint(session_id: str, missing_types: list[str]) -> str:
    """重複アラート抑止用のフィンガープリントを返す。"""
    return session_id + ":" + ",".join(sorted(missing_types))


def _existing_fingerprints(alerts_file: Path) -> set[str]:
    """既存アラートのフィンガープリント集合を返す。"""
    if not alerts_file.exists():
        return set()
    return {
        _alert_fingerprint(alert.get("session_id", ""), alert.get("missing_types", []))
        for alert in _read_jsonl(alerts_file)
    }


def _project_from_cwd(cwd: str) -> str:
    """cwd の basename を project 名として返す (空 cwd は空文字)。"""
    if not cwd:
        return ""
    return Path(cwd).name


def _build_missing_samples(
    transcript_counter: Counter,
    usage_counter: Counter,
    missing_types: list[str],
) -> list[dict]:
    """欠損 type ごとに transcript_count / usage_count / delta を返す。

    Issue #51: 「skill_tool が 1 件欠けた」だけでなく「transcript には 3 件あったが
    usage には 2 件しかない」と分かるようにする。
    """
    samples: list[dict] = []
    for et in missing_types:
        t = transcript_counter.get(et, 0)
        u = usage_counter.get(et, 0)
        samples.append({
            "event_type": et,
            "transcript_count": t,
            "usage_count": u,
            "delta": t - u,
        })
    return samples


def handle_stop(
    session_id: str,
    cwd: str,
    transcript_path: Path,
    usage_file: Path | None = None,
    alerts_file: Path | None = None,
) -> None:
    """Stop hook の処理本体。トランスクリプトと usage.jsonl を照合してアラートを記録する。"""
    if usage_file is None:
        usage_file = DATA_FILE
    if alerts_file is None:
        alerts_file = ALERTS_FILE

    # アラートにはしない: 記録漏れではなく、transcript を保存しない設定でも起きる
    try:
        rows = _read_jsonl(transcript_path)
    except OSError as e:
        print(f"WARN: verify_session: cannot read transcript: {e}", file=sys.stderr)
        return

    usage_events = _load_usage_events_for_session(usage_file, session_id)
    transcript_events = _expected_events(rows, usage_events)

    # timestamp を除いたイベント種別ごとの件数で照合
    transcript_counter = Counter(ev.get("event_type", "") for ev in transcript_events)
    usage_counter = Counter(ev.get("event_type", "") for ev in usage_events)
    missing = transcript_counter - usage_counter

    if not missing:
        return

    missing_types = sorted(missing.keys())
    missing_count = sum(missing.values())

    # 同一セッション・同一差分のアラートが既にあれば重複記録しない
    fingerprint = _alert_fingerprint(session_id, missing_types)
    if fingerprint in _existing_fingerprints(alerts_file):
        return

    # Issue #51: alert に actionable な raw data を載せる。
    # - kind: 種別 enum (drop alert と区別 / consumer 側 dispatch 用)
    # - project / cwd: どこで起きたか即座に分かる
    # - transcript_path: 直接該当トランスクリプトを開ける
    # - missing_samples: 欠損 type ごとの transcript vs usage 件数比較
    # 人間向けの hint 文は **consumer 側 (dashboard / reports / docs)** に
    # `kind` ベースの mapping として持たせる方針。jsonl は raw data に徹する。
    alert = {
        "kind": "transcript_mismatch",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "session_id": session_id,
        "project": _project_from_cwd(cwd),
        "cwd": cwd,
        "transcript_path": str(transcript_path),
        "missing_count": missing_count,
        "missing_types": missing_types,
        "missing_samples": _build_missing_samples(
            transcript_counter, usage_counter, missing_types
        ),
    }
    # newline="\n" 固定で Windows text mode の \r\n 変換を抑止 (Issue #24)。
    alerts_file.parent.mkdir(parents=True, exist_ok=True)
    with alerts_file.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(alert, ensure_ascii=False) + "\n")


def handle(payload: dict) -> None:
    session_id = payload.get("session_id", "")
    cwd = payload.get("cwd", "")

    if not session_id:
        print("WARN: verify_session: session_id missing in payload", file=sys.stderr)
        return

    # cwd からは組み立てない: セッション中に cwd が変わると、別のディレクトリを指す
    transcript_path = payload.get("transcript_path", "")
    if not transcript_path:
        print("WARN: verify_session: transcript_path missing in payload", file=sys.stderr)
        return

    handle_stop(session_id=session_id, cwd=cwd, transcript_path=Path(transcript_path))


def main() -> None:
    try:
        payload = json.loads(sys.stdin.read())
    except (json.JSONDecodeError, ValueError) as e:
        print(f"WARN: verify_session: invalid JSON: {e}", file=sys.stderr)
        return
    handle(payload)


if __name__ == "__main__":
    main()
