"""analyzer/rescan/unrecorded.py — transcript から作った event のうち、まだ記録の無いものを選ぶ (Issue #150)

live hook の記録と rescan の event は、timestamp も項目も違う。両方が持つ ID で対応付ける。

| event_type | ID | 1 つの ID が表す起動 |
|---|---|---|
| skill_tool / subagent_start | tool_use_id | 1 回 |
| assistant_usage | message_id | 1 回 |
| session_start | session_id | 1 回とみなす (resume で複数回記録される) |
| user_slash_command | prompt_id | `/a /b` では複数回 |

session_id は対応付けに使わない: fork で写された履歴は、同じ ID のまま session_id だけが変わる。

ID の無い旧 event は、同じ session の同じ名前と 1 件ずつ対応付ける。timestamp は使わない: 旧 event の
時刻は tool の完了時や hook の実行時で、transcript の時刻との差に上限が無い。旧 event は二重に
記録されていることもあり、そのときは未記録の起動を足し損ねうる。重複は後から見分けて消せないが、
足りない分は transcript に残っているので、増やさない側に倒す。
"""
from collections import Counter
from typing import Callable, Hashable, Optional

from analyzer.slash_command import COMMAND_EVENT, PAIR_EVENT, resolve_slash_commands

_ID_FIELD = {
    "skill_tool": "tool_use_id",
    "subagent_start": "tool_use_id",
    "assistant_usage": "message_id",
    "session_start": "session_id",
    COMMAND_EVENT: "prompt_id",
}

_NAME_FIELD = {
    "skill_tool": "skill",
    "subagent_start": "subagent_type",
    COMMAND_EVENT: "skill",
}

RECORDED_EVENT_TYPES = frozenset(_ID_FIELD) | {PAIR_EVENT}

_Signature = Callable[[dict], Optional[Hashable]]


def _id(event: dict) -> Optional[str]:
    return event.get(_ID_FIELD[event["event_type"]]) or None


def _name(event: dict) -> str:
    return event.get(_NAME_FIELD.get(event["event_type"], ""), "")


def _by_id_and_name(event: dict) -> Optional[Hashable]:
    return (event["event_type"], _id(event), _name(event)) if _id(event) else None


def _by_id(event: dict) -> Optional[Hashable]:
    return (event["event_type"], _id(event)) if _id(event) else None


def _by_session_and_name(event: dict) -> Optional[Hashable]:
    if event["event_type"] not in _NAME_FIELD:
        return None
    # `/name` と打った記録は、transcript では `/plugin:name` に解決されていることがある
    short_name = _name(event).removeprefix("/").rsplit(":", 1)[-1]
    return (event["event_type"], event.get("session_id"), short_name)


def _drop_matched(
    events: list[dict], recorded: list[dict], signature: _Signature
) -> tuple[list[dict], list[dict]]:
    """signature が同じ組を 1 対 1 で取り除き、残った (events, recorded) を返す。"""

    def without(items: list[dict], budget: Counter) -> list[dict]:
        rest = []
        for item in items:
            key = signature(item)
            if key is not None and budget[key] > 0:
                budget[key] -= 1
            else:
                rest.append(item)
        return rest

    event_keys = Counter(map(signature, events))
    recorded_keys = Counter(map(signature, recorded))
    return without(events, recorded_keys), without(recorded, event_keys)


def _drop_repeated_ids(events: list[dict]) -> list[dict]:
    """1 つの ID が 1 回を表す event を、最初の 1 件に絞る。"""
    seen: set[Hashable] = set()
    rest = []
    for event in events:
        key = None if event["event_type"] == COMMAND_EVENT else _by_id(event)
        if key is None or key not in seen:
            rest.append(event)
            seen.add(key)
    return rest


def select_unrecorded(events: list[dict], recorded: list[dict]) -> list[dict]:
    """`events` のうち `recorded` に対応する記録の無いものを、元の順序で返す。

    `recorded` は RECORDED_EVENT_TYPES の event だけにすること。
    """
    rest = _drop_repeated_ids(events)
    unmatched = resolve_slash_commands(recorded)
    # `/a /b` で片方だけ記録がある場合に備え、名前も一致する組を先に取り除く。
    # 名前の違う組も対応付けるのは、submit だけの記録が解決前の名前や別名を持つため。
    for signature in (_by_id_and_name, _by_id):
        rest, unmatched = _drop_matched(rest, unmatched, signature)

    # 双方に ID があって一致しないものは別の起動なので、片方に ID が無い組だけを対応付ける
    without_id = [ev for ev in unmatched if not _id(ev)]
    with_id = [ev for ev in unmatched if _id(ev)]
    rest, _ = _drop_matched(rest, without_id, _by_session_and_name)
    return _drop_matched_without_id(rest, with_id)


def _drop_matched_without_id(events: list[dict], recorded: list[dict]) -> list[dict]:
    unidentified, _ = _drop_matched(
        [ev for ev in events if not _id(ev)], recorded, _by_session_and_name
    )
    kept = {id(ev) for ev in unidentified}
    return [ev for ev in events if _id(ev) or id(ev) in kept]
