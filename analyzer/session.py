"""analyzer/session.py — `session_start` から session を数える (Issue #148)

SessionStart hook は 1 つの session で複数回発火する (`resume` / `compact` は session_id を
引き継ぐ)。dashboard と reports が同じ数え方になるよう、数え方をここに集約する。
"""
from analyzer.cost import is_model_usage


def _is_activity(ev: dict) -> bool:
    if ev.get("event_type") == "assistant_usage":
        return is_model_usage(ev)
    # session_end は含めない: 放置していた session を閉じただけで件数が増えるため。
    return ev.get("event_type") != "session_end"


def started_session_ids(events: list[dict]) -> set[str]:
    """`session_start` を観測した session_id の集合を返す。空の session_id は除く。"""
    return {
        ev["session_id"]
        for ev in events
        if ev.get("event_type") == "session_start" and ev.get("session_id")
    }


def count_sessions(events: list[dict], period_events: list[dict] | None = None) -> dict:
    """一意な session_id で数えた total_sessions / resume_count / resume_rate を返す。

    events: 全期間の events。`session_start` を観測した session かどうかの判定に使う。
    period_events: 期間で絞った events。この中に活動を表す event (`session_end` と `<synthetic>` の
      `assistant_usage` 以外) がある session を数え、resume もこの中の発火だけを見る。None なら events と同じ。
    """
    if period_events is None:
        period_events = events
    # 期間内の session_start だけに絞らない: 期間より前に始まり期間内に assistant_usage がある
    # session は Sessions タブ (`aggregate_session_breakdown`) に出るため、件数から漏れる。
    active_ids = {ev.get("session_id") for ev in period_events if _is_activity(ev)}
    total_sessions = len(started_session_ids(events) & active_ids)
    resume_count = len(started_session_ids(
        [ev for ev in period_events if ev.get("source") == "resume"]
    ))
    return {
        "total_sessions": total_sessions,
        "resume_count": resume_count,
        "resume_rate": (resume_count / total_sessions) if total_sessions else 0.0,
    }
