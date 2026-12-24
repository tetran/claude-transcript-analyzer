"""analyzer/hot_append.py

usage.jsonl への lock 付き append (Issue #30 Phase A1 + codex 5th review P1
+ Issue #44 Windows 対応)。

並列耐性:
- archive job が LOCK_EX 中の場合、append 側は **blocking SH** で release を待つ
- archive_usage.py は context manager で必ず EX を release するため、待機は
  archive 実行時間で bounded (典型サブ秒、worst case で gzip rewrite 時間)
- POSIX (`fcntl.flock`) / Windows (`msvcrt.locking`) どちらも `_lock` モジュールが
  吸収するため OS による分岐はこのファイルから消えている (Issue #44)
- lock acquire 自体が `OSError` (signal 起因等の異常系) で失敗した場合のみ silent
  drop + alert で observability を確保

設計判断 (codex 5th review P1):
- 旧実装は `LOCK_SH | LOCK_NB × 5 retry × 100ms = 500ms upper-bound` で、それを
  超えると `_record_drop_alert` 経由で event を silent drop していた。これは
  launch_archive auto-launcher (Phase C) が SessionStart で archive_usage を
  起動するようになったあと、長期運用された大きな usage.jsonl の gzip rewrite
  が 500ms を超える現実的なケースで append-only 不変条件を破っていた。
- 設計判断: hook latency vs data loss のトレードオフで data loss を回避する側を
  選択。非競合時はマイクロ秒、競合時のみ archive 完了まで blocking 待ちで bounded。
- analyzer/archive/loader.py の blocking SH (codex 4th P2 #1) と意味論統一。

設計上の不変条件:
- 非競合 hot path の overhead は ~µs オーダー (lock acquire + write + release)
- 競合時の wait は EX の hold duration で bounded。EX を取るのは archive_usage.py と
  `append_derived_event` (slash コマンドの hook) / `append_selected_events` (assistant_usage の hook) と
  `exclusive_access` (rescan)。hook と rescan の追記は通常、ファイル末尾の読み取りと追記のみ
- record_*.py 全てがこのモジュール経由で append することで lock の取りこぼしを防ぐ
"""
import contextlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Optional

from analyzer.platform import lock as _lock


_DEFAULT_ALERTS_PATH = (
    Path.home() / ".claude" / "transcript-analyzer" / "health_alerts.jsonl"
)


def _resolve_lock_path(data_file: Path, lock_path: Optional[Path] = None) -> Path:
    """lock file のパスを解決する。

    優先度: 明示引数 > USAGE_JSONL_LOCK env > <data_file>.lock fallback。
    """
    if lock_path is not None:
        return lock_path
    env_value = os.environ.get("USAGE_JSONL_LOCK")
    if env_value:
        return Path(env_value)
    return Path(str(data_file) + ".lock")


def _resolve_alerts_path() -> Path:
    """health_alerts.jsonl のパスを解決する (HEALTH_ALERTS_JSONL env or default)。"""
    env_value = os.environ.get("HEALTH_ALERTS_JSONL")
    if env_value:
        return Path(env_value)
    return _DEFAULT_ALERTS_PATH


def _record_drop_alert(event: dict) -> None:
    """archive 中で append が drop された event を health_alerts.jsonl に 1 行記録。

    Issue #51: actionable な raw data を追加:
    - `kind: "append_drop"`: verify_session 由来 (`transcript_mismatch`) と区別
      (consumer 側 dispatch 用)
    - `project`: event.project があれば転載 (発生プロジェクト即特定)
    - `event_payload`: 失われた event 全体を保持 (lost forever 回避 / 手動復旧可)
    既存の `alert: "append_skipped_due_to_archive_lock"` は **backwards compat で維持**
    (古いツール / dashboard 表示が依存している可能性)。
    人間向けの recommended action 文は consumer 側 (dashboard / reports / docs) に
    `kind` ベースの mapping として持たせる方針。

    記録自体の失敗は silent (元の hook を破壊しない)。
    """
    try:
        alerts_path = _resolve_alerts_path()
        alerts_path.parent.mkdir(parents=True, exist_ok=True)
        alert = {
            "kind": "append_drop",
            "alert": "append_skipped_due_to_archive_lock",  # backwards compat
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "session_id": event.get("session_id", ""),
            "project": event.get("project", "") or "",
            "event_type": event.get("event_type", ""),
            "event_payload": event,
        }
        with alerts_path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(alert, ensure_ascii=False) + "\n")
    except OSError:
        pass


@contextlib.contextmanager
def exclusive_access(data_file: Path) -> Iterator[None]:
    """usage.jsonl を他の hook と archive job から守る排他 lock。rescan 用。

    hook と違い、lock を取れなければ OSError をそのまま上げる。手動で実行する rescan は、
    drop alert を残して黙って終わるより、失敗して再実行してもらう方がよい。
    """
    data_file.parent.mkdir(parents=True, exist_ok=True)
    with _lock.exclusive_lock(_resolve_lock_path(data_file)):
        yield


def write_event_lines(data_file: Path, events: list[dict]) -> None:
    """lock を取った状態で呼ぶこと。"""
    if not events:
        return
    lines = "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events)
    # newline="\n" 固定で Windows text mode の \r\n 変換を抑止 (Issue #24 踏襲)。
    with data_file.open("a", encoding="utf-8", newline="\n") as f:
        f.write(lines)


def append_or_restore(data_file: Path, events: list[dict]) -> None:
    """追記が途中で失敗したら、元の size に戻してから例外を上げる。

    書きかけの行が残ると、次の hook の行がそこに連結され、両方とも読めなくなる。
    **排他 lock** の中で呼ぶこと。共有 lock では、同時に書いた他の hook の行まで切り捨てる。
    """
    original_size = data_file.stat().st_size if data_file.exists() else 0
    try:
        write_event_lines(data_file, events)
    except BaseException:
        if data_file.exists():
            os.truncate(data_file, original_size)
        raise


def _append_under_lock(
    data_file: Path,
    events: list[dict],
    lock_path: Optional[Path],
    acquire: Callable[..., None],
    write: Callable[[Path, list[dict]], None],
) -> None:
    data_file.parent.mkdir(parents=True, exist_ok=True)

    lock_file = _resolve_lock_path(data_file, lock_path)

    fd = _lock.open_lock_file(lock_file)
    try:
        try:
            acquire(fd, blocking=True)
        except OSError:
            # 異常系: signal 起因等 / Windows LK_LOCK 10 秒超 retry 失敗。
            # silent drop よりは alert で観測可能にする。
            for event in events:
                _record_drop_alert(event)
            return

        try:
            write(data_file, events)
        finally:
            _lock.release(fd)
    finally:
        os.close(fd)


def append_event(
    data_file: Path,
    event: dict,
    *,
    lock_path: Optional[Path] = None,
) -> None:
    """usage.jsonl に event を 1 行追記する (lock 越し)。

    archive job (EX) と並行時は **blocking SH** で release を待ってから append する。
    archive_usage.py は context manager で必ず EX を release するため、待機は
    archive 実行時間で bounded。

    lock acquire が `OSError` で失敗した場合 (signal 起因等の異常系) のみ
    health_alerts.jsonl に drop alert を 1 行記録して silent return する。
    """
    _append_under_lock(data_file, [event], lock_path, _lock.acquire_shared, write_event_lines)


def append_derived_event(
    data_file: Path,
    event: dict,
    derive: Callable[[dict], dict],
    *,
    lock_path: Optional[Path] = None,
) -> None:
    """`derive(event)` の結果を追記する。`derive` が読む既存の記録と追記は不可分。

    SH では別プロセスの hook 同士が、互いの記録が無い状態を同時に読みうるため EX を取る。
    lock acquire 失敗時の扱いは `append_event` と同じ。
    """
    append_selected_events(
        data_file, [event], lambda events: [derive(ev) for ev in events], lock_path=lock_path
    )


def append_selected_events(
    data_file: Path,
    events: list[dict],
    select: Callable[[list[dict]], list[dict]],
    *,
    lock_path: Optional[Path] = None,
) -> None:
    """`select(events)` の結果をまとめて追記する。`select` が読む既存の記録と追記は不可分。

    EX を保持したまま `select` を呼ぶので、他の hook を待たせないよう読み取りは短くすること。
    lock acquire 失敗時の扱いは `append_event` と同じ。
    """
    _append_under_lock(
        data_file, events, lock_path, _lock.acquire_exclusive,
        lambda path, candidates: append_or_restore(path, select(candidates)),
    )
