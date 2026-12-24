"""analyzer/usage_log.py — usage.jsonl を「読んだ位置」と一緒に読む。

重複を避けて追記する側は、全体を lock の外で読み、増えた分だけを排他 lock の中で読み直す。
lock の保持時間を file の大きさに比例させないため。
"""
import json
import os
from pathlib import Path
from typing import Iterable, Iterator, NamedTuple, Optional


class Position(NamedTuple):
    """読み終えた位置。"""

    inode: Optional[int]  # file がまだ無ければ None
    offset: int  # 最後に読んだ完全な行の直後


class LaterLines(NamedTuple):
    """ある位置より後の行。file が差し替わっていれば、新しい file の全行。"""

    lines: list[bytes]
    is_replaced: bool


def read_lines(data_file: Path) -> tuple[list[bytes], Position]:
    """完全な行だけを返す。lock 無しで読むと、末尾は他の hook が書きかけの行かもしれない。

    file が無い場合だけを「記録なし」とする。他の OSError (Windows で差し替えと重なったときの
    PermissionError など) まで空とみなすと、記録済みの分をすべて重複させる。live hook はその回の
    記録を見送るが、transcript に残っているので、次の Stop か rescan で戻る。
    """
    try:
        with data_file.open("rb") as f:
            inode = os.fstat(f.fileno()).st_ino
            content = f.read()
    except FileNotFoundError:
        return [], Position(None, 0)
    offset = content.rfind(b"\n") + 1
    return content[:offset].split(b"\n"), Position(inode, offset)


def read_later_lines(data_file: Path, position: Position) -> LaterLines:
    """`position` より後に書かれた行を返す。追記と同じ排他 lock の中で呼ぶ。

    archive と rescan の --overwrite は file を差し替える。そのときは位置が意味を持たない。
    """
    try:
        with data_file.open("rb") as f:
            stat = os.fstat(f.fileno())
            is_replaced = stat.st_ino != position.inode or stat.st_size < position.offset
            f.seek(0 if is_replaced else position.offset)
            return LaterLines(f.read().split(b"\n"), is_replaced)
    except FileNotFoundError:
        return LaterLines([], position.inode is not None)


def parse_events(lines: Iterable[bytes], event_types: frozenset[str]) -> Iterator[dict]:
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
