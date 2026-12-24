"""analyzer/slash_command.py — slash コマンド 1 起動を観測した 2 件の hook の対応付け (Issue #140)

1 回の起動を UserPromptSubmit と UserPromptExpansion の両方が観測する。先に来た hook が
`user_slash_command` を記録し、後に来た hook は件数に数えない `slash_command_pair` を残す。

- `/name` と打つと expansion 側だけが `/plugin:name` を知る。別名 (`/review` など) も同じ。先に記録した行は追記のみの
  ログでは直せないため、読み手が `resolve_slash_commands` で読み替える
- 対応付けの有無がログに残るので、1 件の記録が打ち消す相手は 1 件に限られる

対応付けは `(session_id, timestamp, recorded_skill)` で元の記録を指す。timestamp を元の記録と
同じ値にするのは、archive が timestamp の月で移送するため (別の月に分かれると読み替えが壊れる)。
"""
from datetime import datetime
from typing import Optional

COMMAND_EVENT = "user_slash_command"
PAIR_EVENT = "slash_command_pair"

PAIRING_WINDOW_SECONDS = 5


def _record_key(command: dict) -> tuple:
    return (command.get("session_id"), command.get("timestamp"), command.get("skill"))


def _paired_record_key(pair: dict) -> tuple:
    return (pair.get("session_id"), pair.get("timestamp"), pair.get("recorded_skill"))


def _seconds_between(command: dict, other: dict) -> float:
    try:
        delta = datetime.fromisoformat(command["timestamp"]) - datetime.fromisoformat(other["timestamp"])
    except (KeyError, TypeError, ValueError):
        return float("inf")
    return abs(delta.total_seconds())


def _is_submit(command: dict) -> bool:
    """過去フォーマット (source 欄なし) は expansion 由来とみなす。"""
    return command.get("source") == "submit"


def _is_same_command(submitted: str, expanded: str) -> bool:
    """`/name` と打つと expansion 側だけ `/plugin:name` に解決されることがある。"""
    return expanded == submitted or expanded.endswith(":" + submitted.removeprefix("/"))


def _shares_prompt(command: dict, recorded: dict) -> bool:
    return bool(command.get("prompt_id")) and command["prompt_id"] == recorded.get("prompt_id")


def _is_opposite_hook(command: dict, recorded: dict) -> bool:
    """同じ hook 同士は連打 (別々の起動) なので一致させない。"""
    return (
        recorded.get("session_id") == command["session_id"]
        and _is_submit(recorded) != _is_submit(command)
    )


def _is_same_named_invocation(command: dict, recorded: dict) -> bool:
    submitted, expanded = (command, recorded) if _is_submit(command) else (recorded, command)
    if not _is_same_command(submitted.get("skill", ""), expanded.get("skill", "")):
        return False
    if command.get("prompt_id") and recorded.get("prompt_id"):
        return _shares_prompt(command, recorded)
    return _seconds_between(command, recorded) <= PAIRING_WINDOW_SECONDS


def find_unpaired_record(command: dict, recent_events: list[dict]) -> Optional[dict]:
    """`command` と同じ起動を先に記録した行を返す。対応付け済みの行は除く。

    同梱 Skill の別名は、submit と expansion で名前が全く違う (`/review` と `/code-review`)。
    名前の合う記録が無ければ、prompt_id だけで対応付ける。
    """
    paired = {_paired_record_key(ev) for ev in recent_events if ev.get("event_type") == PAIR_EVENT}
    candidates = [
        ev
        for ev in recent_events
        if ev.get("event_type") == COMMAND_EVENT
        and _record_key(ev) not in paired
        and _is_opposite_hook(command, ev)
    ]
    same_named = (ev for ev in candidates if _is_same_named_invocation(command, ev))
    # `/a /b` は 1 つの prompt_id で expansion が複数回発火する。submit は 1 件だけなので、
    # 名前の違う expansion と組になっても、件数と解決後の名前の組は変わらない。
    same_prompt = (ev for ev in candidates if _shares_prompt(command, ev))
    return next(same_named, None) or next(same_prompt, None)


def build_pair(command: dict, recorded: dict) -> dict:
    expanded = recorded if _is_submit(command) else command
    return {
        "event_type": PAIR_EVENT,
        "recorded_skill": recorded["skill"],
        "resolved_skill": expanded["skill"],
        "project": recorded.get("project", ""),
        "session_id": recorded["session_id"],
        "timestamp": recorded["timestamp"],
    }


def resolve_slash_commands(events: list[dict]) -> list[dict]:
    """slash コマンドを解決後の名前に読み替え、対応付け event を取り除く。集計前に必ず通す。"""
    resolved_skills = {
        _paired_record_key(ev): ev["resolved_skill"]
        for ev in events
        if ev.get("event_type") == PAIR_EVENT and ev.get("resolved_skill")
    }

    def resolve(ev: dict) -> dict:
        if ev.get("event_type") != COMMAND_EVENT:
            return ev
        skill = resolved_skills.get(_record_key(ev), ev.get("skill"))
        return ev if skill == ev.get("skill") else {**ev, "skill": skill}

    return [resolve(ev) for ev in events if ev.get("event_type") != PAIR_EVENT]
