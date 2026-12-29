"""analyzer/rescan/transcripts.py — 過去トランスクリプト遡及スキャンの共通コア。

~/.claude/projects/ 以下の過去のトランスクリプト（.jsonl）を遡って解析し、
まだ記録の無い分を usage.jsonl に追記する（または一から作り直す）ためのロジック。

Claude Code Hooks は導入後のイベントしか記録できないため、
このコアで過去の使用履歴を遡及して収集できる。CLI 起動口は
`scripts/rescan_transcripts.py`。
"""
import gzip
import json
import os
import re
import sys
import zlib
from datetime import datetime
from pathlib import Path

from analyzer.builtin_commands import BUILTIN_COMMANDS
from analyzer.hot_append import append_or_restore, exclusive_access, write_event_lines
from analyzer.rescan.assistant_usage import (
    extract_assistant_usage,
    agent_id_from_filename,
)
from analyzer.rescan.unrecorded import RECORDED_EVENT_TYPES, select_unrecorded
from analyzer.usage_log import Position, parse_events, read_later_lines, read_lines


class RescanAborted(Exception):
    """このまま続けると記録を失うか重複させるので、何も書かずに中止する。"""


class UnreadableFiles:
    """読めなかった transcript。見つけるたびに stderr に出し、--overwrite の可否の判断に使う。"""

    def __init__(self) -> None:
        self.paths: list[Path] = []

    def report(self, path: Path, error: Exception) -> None:
        print(f"WARN: cannot read {path}: {error}", file=sys.stderr)
        self.paths.append(path)


def _archived_events(data_file: Path) -> list[dict]:
    """archive 済みの event を返す。読めない archive を飛ばすと、その分が重複するので中止する。"""
    env_value = os.environ.get("ARCHIVE_DIR")
    archive_dir = Path(env_value) if env_value else data_file.parent / "archive"
    path = archive_dir
    events: list[dict] = []
    try:
        for name in sorted(os.listdir(archive_dir)):
            if not name.endswith(".jsonl.gz"):
                continue
            path = archive_dir / name
            with gzip.open(path, "rb") as f:
                events.extend(parse_events(f.read().split(b"\n"), RECORDED_EVENT_TYPES))
    except FileNotFoundError as e:
        if path != archive_dir:
            raise RescanAborted(f"cannot read archive {path}: {e}") from e
    except (OSError, EOFError, zlib.error) as e:
        raise RescanAborted(f"cannot read archive {path}: {e}") from e
    return events


def _recorded_events(data_file: Path) -> tuple[list[dict], Position]:
    """記録済みの event と、usage.jsonl を読み終えた位置を返す。

    archive job は archive に書いてから usage.jsonl を差し替える。lock 無しで読んでも移送中の
    event を見落とさないよう、usage.jsonl を先に読む。
    """
    lines, position = read_lines(data_file)
    hot = list(parse_events(lines, RECORDED_EVENT_TYPES))
    return hot + _archived_events(data_file), position


def select_for_append(events: list[dict], output_path: Path) -> list[dict]:
    """いま追記するとしたら書かれる event を返す。"""
    return select_unrecorded(events, _recorded_events(output_path)[0])


def write_events_with_dedup(events: list[dict], output_path: Path) -> int:
    """まだ記録の無い event だけを追記し、その件数を返す。

    再実行しても、live hook の記録や archive に移った分と重なっても、件数は増えない。
    対応付けの規則は `analyzer/rescan/unrecorded.py` を参照。
    """
    recorded, position = _recorded_events(output_path)
    candidates = select_unrecorded(events, recorded)
    if not candidates:
        return 0
    with exclusive_access(output_path):
        # live hook を待たせないよう、lock の中では増えた分だけを読む
        later = read_later_lines(output_path, position)
        if later.is_replaced:
            # archive に移った分は usage.jsonl に無いので、全部を読み直す。archive job と
            # ちょうど重なったときだけ起きる
            unrecorded = select_for_append(events, output_path)
        else:
            added = list(parse_events(later.lines, RECORDED_EVENT_TYPES))
            unrecorded = select_unrecorded(candidates, added)
        append_or_restore(output_path, unrecorded)
    return len(unrecorded)


def select_for_overwrite(
    events: list[dict], output_path: Path, unreadable: list[Path]
) -> list[dict]:
    """いま作り直すとしたら書かれる event を返す。既存の記録を捨ててよい状態でなければ中止する。"""
    if unreadable:
        raise RescanAborted(
            f"{len(unreadable)} transcript path(s) could not be read (see WARN above); "
            "overwriting would lose their records"
        )
    kept = select_unrecorded(events, _archived_events(output_path))
    if not kept:
        raise RescanAborted("no events to write; overwriting would only erase existing records")
    return kept


def overwrite_events(events: list[dict], output_path: Path, unreadable: list[Path]) -> int:
    """output_path の中身を捨て、archive に無い event で作り直し、その件数を返す。

    書く event が無いか、読めない transcript があれば、RescanAborted を上げて何も変えない。

    排他 lock が防ぐのは、live hook の書き込みや archive job との混ざり合いだけ。次は失われる:

    - transcript から作れない記録 (notification、session_end、compact、所要時間など) の全部
    - subagent の中からの skill / subagent の起動の全部 (subagents/ は起動として読まない)
    - transcript が残っていない過去の記録の全部
    - transcript を読んだ後、この関数が lock を取るまでに live hook が書いた記録
    """
    tmp = output_path.with_name(f"{output_path.name}.{os.getpid()}.tmp")
    with exclusive_access(output_path):
        kept = select_for_overwrite(events, output_path, unreadable)
        # 書き直さずに差し替える: live hook は inode の変化で、読み終えた位置が無効になったと知る
        try:
            tmp.write_bytes(b"")
            write_event_lines(tmp, kept)
            os.replace(tmp, output_path)
        finally:
            tmp.unlink(missing_ok=True)
    return len(kept)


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


def _finished_tool_use_ids(row: dict) -> set[str]:
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    blocks = content if isinstance(content, list) else []
    return {
        block.get("tool_use_id", "") for block in blocks
        if isinstance(block, dict) and block.get("type") == "tool_result"
    }


def _scan_transcript_file(
    path: Path,
    seen_uuids: set[str] | None = None,
    unreadable: UnreadableFiles | None = None,
) -> list[dict]:
    """`seen_uuids` にある行は、fork で写された履歴なので飛ばす。読んだ行はそこに加える。"""
    seen_uuids = set() if seen_uuids is None else seen_uuids
    events = []
    finished_ids: set[str] = set()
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
                finished_ids |= _finished_tool_use_ids(row)
                row_events = _extract_events_from_row(row)
                uuid = row.get("uuid")
                if row_events and uuid:
                    if uuid in seen_uuids:
                        continue
                    seen_uuids.add(uuid)
                events.extend(row_events)
    except (OSError, UnicodeDecodeError) as e:
        (unreadable or UnreadableFiles()).report(path, e)
        return []
    # 実行中の tool を記録すると、完了後に届く live hook の記録と 2 件になる
    return [ev for ev in events if "tool_use_id" not in ev or ev["tool_use_id"] in finished_ids]


def _find_transcript_files(
    transcripts_dir: Path, unreadable: UnreadableFiles | None = None
) -> list[Path]:
    if not transcripts_dir.exists():
        print(f"WARN: {transcripts_dir} does not exist", file=sys.stderr)
        return []
    unreadable = unreadable or UnreadableFiles()

    def report_directory(error: OSError) -> None:
        unreadable.report(Path(error.filename), error)

    # rglob は読めない directory を黙って飛ばす
    return [
        Path(directory) / name
        for directory, _, names in os.walk(transcripts_dir, onerror=report_directory)
        if Path(directory).name != "subagents"
        for name in names
        if name.endswith(".jsonl")
    ]


# Claude Code が上書きや削除の代わりに残した、同じ session の以前の transcript
# (`<session>.orphaned-<timestamp>-<suffix>.jsonl`)
_SET_ASIDE_MARK = ".orphaned-"


def _is_set_aside(path: Path) -> bool:
    return _SET_ASIDE_MARK in path.name


def _session_id_from_filename(path: Path) -> str:
    return path.stem.split(_SET_ASIDE_MARK, 1)[0]


def _derive_session_metadata(path: Path) -> tuple[str, str]:
    """transcript file の最初の有効行から (cwd, timestamp) を返す。

    cwd は _project_from_cwd() に渡してプロジェクト名を正確に導出するために使う。
    encoded path の replace("-", "/") による誤変換 (my-app → app 等) を回避する。
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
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


def _has_typed_meta(subagent_transcript_path: Path, unreadable: UnreadableFiles) -> bool:
    """`agent-<id>.meta.json` に agentType があるか。

    main transcript に呼び出しが残らない入れ子の subagent と、subagent_type を省略した
    呼び出しは、meta からしか判別できない。
    """
    meta_path = subagent_transcript_path.with_suffix(".meta.json")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as e:
        unreadable.report(meta_path, e)
        return False
    return isinstance(meta, dict) and bool(meta.get("agentType"))


def scan_assistant_usage_for_session(
    main_transcript_path: Path,
    session_id: str,
    project: str,
    unreadable: UnreadableFiles | None = None,
) -> list[dict]:
    """main + per-subagent transcript から assistant_usage event を yield する。

    - main transcript → source="main"
    - per-subagent transcript (Issue #93 filter 適用) → source="subagent"
    """
    events: list[dict] = []
    unreadable = unreadable or UnreadableFiles()

    # main transcript
    for ev in extract_assistant_usage(
        main_transcript_path,
        session_id=session_id,
        project=project,
        source="main",
        on_unreadable=unreadable.report,
    ):
        events.append(ev)

    # per-subagent transcripts
    valid_agent_ids = derive_valid_agent_ids_from_transcript(main_transcript_path)
    session_dir = main_transcript_path.with_name(_session_id_from_filename(main_transcript_path))
    sa_dir = session_dir / "subagents"
    if os.path.isdir(sa_dir):  # Path.is_dir は、親を読めないと例外を上げる
        for sa_file in sorted(sa_dir.glob("agent-*.jsonl")):
            agent_id = agent_id_from_filename(sa_file)
            if not agent_id:
                continue
            if agent_id not in valid_agent_ids and not _has_typed_meta(sa_file, unreadable):
                continue
            for ev in extract_assistant_usage(
                sa_file,
                session_id=session_id,
                project=project,
                source="subagent",
                on_unreadable=unreadable.report,
            ):
                events.append(ev)

    return events


def _fork_depth(path: Path) -> int:
    """fork を何回経た session か。会話より前にある `derived-from` 行で判定する。"""
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("type") in ("user", "assistant"):
                    return 0
                if row.get("type") == "derived-from":
                    parents = row.get("sessions") or []
                    return sum(p.get("via") == "fork" for p in parents if isinstance(p, dict))
    except OSError:
        pass
    return 0


def scan_all(transcripts_dir: Path, unreadable: UnreadableFiles | None = None) -> list[dict]:
    unreadable = unreadable or UnreadableFiles()
    # 写された履歴を元の session の記録として残すため、fork 元を先に読む。退避された transcript は
    # 後に読む: 途中で終わった tool の行を先に読むと、今の transcript にある完了済みの行が重複として飛ばされる
    files = sorted(
        _find_transcript_files(transcripts_dir, unreadable),
        key=lambda path: (_fork_depth(path), _is_set_aside(path)),
    )
    all_events = []
    seen_uuids: set[str] = set()
    for f in files:
        print(f"Scanning {f} ...", file=sys.stderr)
        all_events.extend(_scan_transcript_file(f, seen_uuids, unreadable))
        session_id = _session_id_from_filename(f)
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
            scan_assistant_usage_for_session(
                f, session_id=session_id, project=project, unreadable=unreadable,
            )
        )

    def sort_key(ev: dict) -> str:
        ts = ev.get("timestamp", "")
        if not ts:
            return "\xff"  # timestamp なしは末尾
        return ts

    all_events.sort(key=sort_key)
    return all_events
