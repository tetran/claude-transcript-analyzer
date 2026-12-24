"""analyzer/session.py — `session_start` から session を数える (Issue #148)

SessionStart hook は 1 つの session で複数回発火する (`resume` / `compact` は session_id を
引き継ぐ)。dashboard と reports が同じ数え方になるよう、数え方をここに集約する。
"""


def started_session_ids(events: list[dict]) -> set[str]:
    """`session_start` を観測した session_id の集合を返す。空の session_id は除く。"""
    return {
        ev["session_id"]
        for ev in events
        if ev.get("event_type") == "session_start" and ev.get("session_id")
    }


def count_sessions(events: list[dict]) -> dict:
    """一意な session_id で数えた total_sessions / resume_count / resume_rate を返す。"""
    total_sessions = len(started_session_ids(events))
    resume_count = len(started_session_ids(
        [ev for ev in events if ev.get("source") == "resume"]
    ))
    return {
        "total_sessions": total_sessions,
        "resume_count": resume_count,
        "resume_rate": (resume_count / total_sessions) if total_sessions else 0.0,
    }
