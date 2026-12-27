"""analyzer/subagent.py — subagent イベントを invocation 単位で集計する共通ロジック。

dashboard/server.py と reports/summary.py の両方から利用される。
"""
from collections import Counter
from datetime import datetime
from typing import Iterator, NamedTuple

# subagent_start (PostToolUse 由来) と subagent_lifecycle_start (SubagentStart 由来) を
# 同一 invocation とみなすための時間ウィンドウ。Claude Code は両 hook をほぼ同時に発火するため
# 1 秒以内なら同一 invocation の両ソース発火とみなす。これより離れた場合は別 invocation 扱い。
INVOCATION_MERGE_WINDOW_SECONDS = 1.0


def _parse_ts(ts_str: str):
    if not ts_str:
        return None
    try:
        return datetime.fromisoformat(ts_str)
    except ValueError:
        return None


def _epoch(ev: dict) -> float | None:
    ts = _parse_ts(ev.get("timestamp", ""))
    return ts.timestamp() if ts is not None else None


def _merge_by_time(starts_sorted: list[dict], lifecycle_sorted: list[dict]) -> list[dict]:
    """subagent_id の無い旧 event を invocation に束ねる。

    starts と lifecycle を timestamp 順にマージし、`INVOCATION_MERGE_WINDOW_SECONDS` 以内かつ
    同じ source が未割当の隣接ペアを 1 invocation として束ねる。

    各 invocation は `{"start": ev?, "lifecycle": ev?}` を返す（どちらか必ず存在）。
    """
    tagged: list[tuple[str, dict]] = (
        [("start", e) for e in starts_sorted]
        + [("lifecycle", e) for e in lifecycle_sorted]
    )
    tagged.sort(key=lambda x: x[1].get("timestamp", ""))

    invocations: list[dict] = []
    last_ts = None
    for source, ev in tagged:
        ts = _parse_ts(ev.get("timestamp", ""))
        merged = False
        if invocations and ts is not None and last_ts is not None:
            last_inv = invocations[-1]
            if source not in last_inv and abs((ts - last_ts).total_seconds()) <= INVOCATION_MERGE_WINDOW_SECONDS:
                last_inv[source] = ev
                merged = True
        if not merged:
            invocations.append({source: ev})
        if ts is not None:
            last_ts = ts
    return invocations


class _AgentRun(NamedTuple):
    """1 つの agent id の 1 回の実行。再開 (resume) された agent は複数の run を持つ。"""

    begin: float
    lifecycle: dict | None = None
    start: dict | None = None
    stop: dict | None = None

    def duration_ms(self) -> float | None:
        """実行時間。まだ終わっていない run と stop が届かなかった run は None。"""
        reported = _reported_duration(self.start)
        if reported is not None:
            return reported
        return (_epoch(self.stop) - self.begin) * 1000 if self.stop else None


def _reported_duration(start: dict | None) -> float | None:
    """同期実行の `subagent_start` が持つ実行時間。非同期起動は None。"""
    duration = start.get("duration_ms") if start else None
    return float(duration) if isinstance(duration, (int, float)) else None


def _run_index_of_start(runs: list[_AgentRun], start: dict, stops: list[dict]) -> int | None:
    """PostToolUse が属する run の index。無ければ None。"""
    posted = _epoch(start)
    before = [i for i, run in enumerate(runs) if run.begin <= posted]
    if before:
        return before[-1]
    if not runs or _reported_duration(start) is not None:
        return None
    # 非同期起動では両 hook がほぼ同時に走り、PostToolUse が先に記録されることがある。
    # 間に stop があれば、最初の SubagentStart を取りこぼした後の再開なので別の run
    stopped_between = any(posted <= _epoch(stop) < runs[0].begin for stop in stops)
    return None if stopped_between else 0


def _agent_runs(starts: list[dict], lifecycles: list[dict], stops: list[dict]) -> list[_AgentRun]:
    """同じ agent id の event 群を run に分ける。timestamp が不正な event は渡さないこと。

    SubagentStart ごとに 1 run。再開のたびに SubagentStart と SubagentStop が 1 組ずつ
    発火し、PostToolUse は最初の 1 回だけなので、PostToolUse は時間差に関係なく直前の
    SubagentStart の run に属する。どの run にも属さない PostToolUse (hook の取りこぼし) も
    1 run とする。次の run が始まる前の最後の stop を、その run の終了とみなす: 他の hook が
    停止を差し止めると、SubagentStart 無しで stop が再び届く。
    """
    runs = [_AgentRun(begin=_epoch(ev), lifecycle=ev) for ev in sorted(lifecycles, key=_epoch)]
    for start in sorted(starts, key=_epoch):
        owner = _run_index_of_start(runs, start, stops)
        if owner is not None and runs[owner].start is None:
            runs[owner] = runs[owner]._replace(start=start)
        else:
            began = _epoch(start) - (_reported_duration(start) or 0.0) / 1000
            runs.append(_AgentRun(begin=began, start=start))
            runs.sort(key=lambda run: run.begin)
    for stop in sorted(stops, key=_epoch):
        owner = max((i for i, run in enumerate(runs) if run.begin <= _epoch(stop)), default=None)
        if owner is not None:
            runs[owner] = runs[owner]._replace(stop=stop)
    return runs


def _agent_id(ev: dict | None) -> str:
    return (ev.get("subagent_id") or "") if ev else ""


def _invocation_agent_ids(invocation: dict) -> set[str]:
    return {_agent_id(ev) for ev in invocation.values()} - {""}


def _runs_in_bucket(
    starts: list[dict], lifecycles: list[dict], stops: list[dict]
) -> list[_AgentRun]:
    by_agent: dict[str, tuple[list, list, list]] = {}
    for i, events in enumerate((starts, lifecycles, stops)):
        for ev in events:
            if _has_run(ev):
                by_agent.setdefault(_agent_id(ev), ([], [], []))[i].append(ev)
    return [run for evs in by_agent.values() for run in _agent_runs(*evs)]


def _has_run(ev: dict) -> bool:
    return bool(_agent_id(ev)) and _epoch(ev) is not None


def _build_invocations(
    starts_sorted: list[dict], lifecycle_sorted: list[dict], stops_sorted: list[dict]
) -> list[dict]:
    """1 バケットの event を invocation に束ねる。

    subagent_id を持つ event は 1 run を 1 invocation とし (`_agent_runs`)、持たない旧 event は
    時間窓で束ねる (`_merge_by_time`)。片方の hook にしか subagent_id が無い場合だけ、
    両者を時間窓で合わせる。

    各 invocation は `{"start": ev?, "lifecycle": ev?}` を返す（どちらか必ず存在）。
    """
    invocations = _merge_by_time(
        [ev for ev in starts_sorted if not _has_run(ev)],
        [ev for ev in lifecycle_sorted if not _has_run(ev)],
    )
    for run in _runs_in_bucket(starts_sorted, lifecycle_sorted, stops_sorted):
        halves = {"start": run.start, "lifecycle": run.lifecycle}
        members = {source: ev for source, ev in halves.items() if ev is not None}
        counterpart = next((i for i, inv in enumerate(invocations) if _completes(inv, members)), None)
        if counterpart is None:
            invocations.append(members)
        else:
            invocations[counterpart] = {**invocations[counterpart], **members}
    return invocations


def _completes(invocation: dict, members: dict) -> bool:
    """subagent_id の無い片側だけの invocation が、run の欠けた片側に当たるか。"""
    if len(invocation) != 1 or len(members) != 1 or invocation.keys() == members.keys():
        return False
    (other,), (member,) = invocation.values(), members.values()
    # 起動の拒否では agent が生まれないので、SubagentStart と対にならない
    if _agent_id(other) or other.get("success") is False or _epoch(other) is None:
        return False
    return abs(_epoch(other) - _epoch(member)) <= INVOCATION_MERGE_WINDOW_SECONDS


def _runs_by_invocation(invocations: list[dict], stops: list[dict]) -> dict[int, _AgentRun]:
    """invocation の index から run を引く表。subagent_id の無い invocation は含まない。"""
    index_by_event = {id(ev): i for i, inv in enumerate(invocations) for ev in inv.values()}
    runs = _runs_in_bucket(
        [inv["start"] for inv in invocations if "start" in inv],
        [inv["lifecycle"] for inv in invocations if "lifecycle" in inv],
        stops,
    )
    return {index_by_event[id(run.lifecycle or run.start)]: run for run in runs}


def usage_invocation_events(events: list[dict]) -> list[dict]:
    """各 subagent invocation の代表イベントを 1 件ずつ返す。

    `aggregate_subagent_metrics()` と同じ invocation 同定 (`_iter_buckets`) を使い、各 invocation について `subagent_start` があればそれを、無ければ
    `subagent_lifecycle_start` を採用する。元イベントの timestamp / project / subagent_type を
    そのまま保持するので、daily_trend / project_breakdown 集計の入力に使える。

    用途: dashboard / summary 側で headline メトリクス (total_events / daily_trend /
    project_breakdown) を集計するときに、aggregate_subagent_metrics の count と
    必ず一致する dedup 済みイベント列を得るためのヘルパー。
    """
    return [
        inv.get("start") or inv["lifecycle"]
        for _, _, invocations, _ in _iter_buckets(events)
        for inv in invocations
    ]


def _bucket_events(events: list[dict]) -> tuple[dict, dict, dict]:
    """events を `(session_id, subagent_type)` キーで starts / stops / lifecycle に振り分け。

    `subagent_type == ""` は構造的に除外 (Issue #100 / #93):
    SubagentStop hook はメインスレッド停止時にも誤発火し、その場合 type が空。
    実 subagent 不在 / per-subagent transcript file も不在 (#93 ローカル調査) なので
    aggregation 時 filter で 100% 即時救済できる。post-hoc heuristic ペアリングは
    対象不在 → 不採用。詳細は docs/reference/subagent-invocation-pairing.md
    "Known artifact" セクション参照。

    `subagent_stop` は `(session_id, subagent_id)` で **min(timestamp)** dedup
    (Issue #100 / #93): Claude Code が同 stop hook を最大 4 重発火する観察あり
    (3 組 / 全期間 7 件)。timestamp 最小の 1 件のみ採用 (rescan_transcripts.py
    --append 経由で input order が時間順と乖離しても正しく earliest を選ぶため
    2-pass 化)。subagent_id が空 ("") の場合は dedup key を共有せず個別扱い
    (= 既存ペアリング挙動を破壊しない)。
    start 側にも同じ subagent_id がある agent は dedup しない (Issue #137): 再開された agent は
    run ごとに stop を持つため、どの stop を使うかは run に分けた後の `_agent_runs` が決める。

    Key 設計: dedup は `(session_id, subagent_id)` で集約。Issue 本文の文言通り。
    `subagent_id` がグローバル一意であっても session_id を含めることで
    over-keying は無害 (false-collapse は発生しない); 仮にグローバル衝突が
    あった場合の防御も兼ねる。

    Order: type='' filter → agent_id dedup. 逆順だと type='' stop の
    subagent_id が earliest_ts_by_dedup を汚染し、本物 subagent の dedup key と
    衝突するリスク (本リポでは agent_id 衝突は希少だが構造的に防ぐ)。
    """
    identified_agents = {
        (ev.get("session_id", ""), ev.get("subagent_type", ""), _agent_id(ev))
        for ev in events
        if ev.get("event_type") in ("subagent_start", "subagent_lifecycle_start") and _agent_id(ev)
    }
    earliest_ts_by_dedup: dict = {}
    for ev in events:
        if ev.get("event_type") != "subagent_stop":
            continue
        if not ev.get("subagent_type", ""):
            continue
        sid = ev.get("subagent_id", "")
        if not sid:
            continue
        dedup_key = (ev.get("session_id", ""), sid)
        ts = ev.get("timestamp", "")
        cur = earliest_ts_by_dedup.get(dedup_key)
        if cur is None or ts < cur:
            earliest_ts_by_dedup[dedup_key] = ts

    starts_by_key: dict = {}
    stops_by_key: dict = {}
    lifecycle_by_key: dict = {}
    accepted_dedup_keys: set = set()
    for ev in events:
        et = ev.get("event_type")
        name = ev.get("subagent_type", "")
        if not name:
            continue
        key = (ev.get("session_id", ""), name)
        if et == "subagent_start":
            starts_by_key.setdefault(key, []).append(ev)
        elif et == "subagent_stop":
            sid = ev.get("subagent_id", "")
            if sid and (*key, sid) not in identified_agents:
                dedup_key = (ev.get("session_id", ""), sid)
                if ev.get("timestamp", "") != earliest_ts_by_dedup[dedup_key]:
                    continue
                if dedup_key in accepted_dedup_keys:
                    continue
                accepted_dedup_keys.add(dedup_key)
            stops_by_key.setdefault(key, []).append(ev)
        elif et == "subagent_lifecycle_start":
            lifecycle_by_key.setdefault(key, []).append(ev)
    return starts_by_key, stops_by_key, lifecycle_by_key


def _iter_buckets(events: list[dict]) -> Iterator[tuple[str, str, list[dict], list[dict]]]:
    """バケットごとに `(session_id, subagent_type, invocations, 時刻順の stops)` を返す。

    件数を出す集計はすべてこれを通し、invocation の同定がずれないようにする。
    """
    starts_by_key, stops_by_key, lifecycle_by_key = _bucket_events(events)
    for key in set(starts_by_key) | set(lifecycle_by_key):
        stops_sorted = sorted(stops_by_key.get(key, []), key=_ts_key)
        invocations = _build_invocations(
            sorted(starts_by_key.get(key, []), key=_ts_key),
            sorted(lifecycle_by_key.get(key, []), key=_ts_key),
            stops_sorted,
        )
        yield (*key, invocations, stops_sorted)


def _invocation_duration(start: dict | None, stop: dict | None) -> float | None:
    """subagent_id の無い invocation の duration: stop.duration_ms 優先、無ければ start.duration_ms。"""
    for ev in (stop, start):
        if ev is None:
            continue
        d = ev.get("duration_ms")
        if isinstance(d, (int, float)):
            return float(d)
    return None


def _pair_invocations_with_stops(
    invocations: list[dict], stops_sorted: list[dict]
) -> list[tuple[dict, dict | None]]:
    """invocation と stop を pairing し `[(invocation, paired_stop_or_None), ...]` を返す。

    subagent_id を持つ invocation は ID で対応付ける (`_agent_runs`)。持たない旧 event だけを、
    残った stop と時刻で対応付ける (`_pair_by_time`)。
    """
    identified = [bool(_invocation_agent_ids(inv)) for inv in invocations]
    known_ids = set().union(*(_invocation_agent_ids(inv) for inv in invocations))
    runs = _runs_by_invocation(invocations, stops_sorted)
    by_time = iter(_pair_by_time(
        [inv for inv, has_id in zip(invocations, identified) if not has_id],
        [stop for stop in stops_sorted if _agent_id(stop) not in known_ids],
    ))
    return [
        (inv, runs[i].stop if i in runs else None) if has_id else next(by_time)
        for i, (inv, has_id) in enumerate(zip(invocations, identified))
    ]


def _pair_by_time(
    invocations: list[dict], stops_sorted: list[dict]
) -> list[tuple[dict, dict | None]]:
    """subagent_id を持たない invocation と stop を時刻で pairing する。

    - 件数一致 (`paired_stops = True`) → sequential 1:1 (重複発火扱い、timestamp 検査なし)
    - 件数不一致:
      - `start.success=False` → 起動失敗で stop なしと扱い stop プール非消費
      - `start.success=True` → **timestamp-window pairing**: `start.ts` 以降かつ次 invocation
        の `start.ts` 未満 (最終 invocation は +∞) の未消費 stop を最初に採る。
        sequential 1:1 だと「2 succeeded starts (W1, W2) + 1 failed stop (W2)」のような
        入力で stop[0] が start[0] にマッチし failure が earlier 週へ shift する
        cross-week 誤 attribute が起きるため、timestamp で window を切って防ぐ

    Note: dashboard/server.py:_filter_events_by_period 第三段 mirrors this pairing rule.
          Keep in sync.
    """
    paired_stops = len(invocations) == len(stops_sorted)
    if paired_stops:
        return list(zip(invocations, stops_sorted))

    inv_ts: list = []
    for inv in invocations:
        rep = inv.get("start") or inv.get("lifecycle")
        ts = _parse_ts(rep.get("timestamp", "")) if rep else None
        inv_ts.append(ts)

    stop_consumed = [False] * len(stops_sorted)
    pairs: list[tuple[dict, dict | None]] = []
    for i, inv in enumerate(invocations):
        start = inv.get("start")
        if bool(start) and start.get("success") is False:
            pairs.append((inv, None))
            continue
        this_ts = inv_ts[i]
        next_ts = inv_ts[i + 1] if i + 1 < len(invocations) else None
        chosen_idx: int | None = None
        for j, stop in enumerate(stops_sorted):
            if stop_consumed[j]:
                continue
            stop_ts = _parse_ts(stop.get("timestamp", ""))
            if this_ts is not None and stop_ts is not None:
                if stop_ts < this_ts:
                    continue
                if next_ts is not None and stop_ts >= next_ts:
                    continue
            chosen_idx = j
            break
        if chosen_idx is not None:
            stop_consumed[chosen_idx] = True
            pairs.append((inv, stops_sorted[chosen_idx]))
        else:
            pairs.append((inv, None))
    return pairs


def _process_bucket(
    invocations: list[dict],
    stops_sorted: list[dict],
) -> tuple[int, list[float]]:
    """1 バケット (session×type) の invocation 群を処理し (failure_count, durations) を返す。

    Pairing は `_pair_invocations_with_stops` に委譲。失敗判定は invocation 単位の
    `start.success=False OR paired_stop.success=False`。余り stops は durations に
    積まない: invocation 単位集計なので、対応する invocation の無い stop の所要時間が
    平均に混ざらないようにする。
    """
    failures = 0
    durations: list[float] = []
    runs = _runs_by_invocation(invocations, stops_sorted)
    for i, (inv, stop) in enumerate(_pair_invocations_with_stops(invocations, stops_sorted)):
        start = inv.get("start")
        start_failed = bool(start) and start.get("success") is False
        stop_failed = bool(stop) and stop.get("success") is False
        if start_failed or stop_failed:
            failures += 1
        if _invocation_agent_ids(inv):
            inv_duration = runs[i].duration_ms() if i in runs else None
        else:
            inv_duration = _invocation_duration(start, stop)
        if inv_duration is not None:
            durations.append(inv_duration)
    return failures, durations


def _ts_key(ev: dict) -> str:
    return ev.get("timestamp", "")


def _build_metrics(
    type_count: Counter,
    failure_counter: Counter,
    invocation_durations: dict[str, list[float]],
) -> dict[str, dict]:
    """集計済みカウンタから返却用 metrics dict を組み立てる。"""
    metrics: dict[str, dict] = {}
    for name, count in type_count.items():
        failure = failure_counter.get(name, 0)
        durations = invocation_durations.get(name, [])
        metrics[name] = {
            "count": count,
            "failure_count": failure,
            "failure_rate": (failure / count) if count else 0.0,
            "avg_duration_ms": (sum(durations) / len(durations)) if durations else None,
        }
    return metrics


def session_subagent_counts(events: list[dict]) -> dict[str, int]:
    """各 session の subagent invocation 件数を返す (Issue #99 / v0.8.0〜)。

    `aggregate_subagent_metrics` と同じ invocation 同定 (`_bucket_events` +
    `_build_invocations`) を使い、`(session_id, subagent_type)` バケット内で
    dedup された invocation 数を session_id 単位で合計する。

    用途: dashboard `/api/data` の `session_breakdown[].subagent_count` に
    drift guard 整合させるための共通 helper。
    `sum(session_subagent_counts(events).values())
       == sum(m["count"] for m in aggregate_subagent_metrics(events).values())`
    が cross-aggregator invariant として保たれる
    (= type 軸合計 = session 軸合計)。

    返却: `{session_id: count}`。invocation を持たない session は dict に
    現れない (= 0 件は欠損として扱う)。
    """
    counts: Counter = Counter()
    for session_id, _, invocations, _ in _iter_buckets(events):
        counts[session_id] += len(invocations)
    return dict(counts)


def aggregate_subagent_metrics(events: list[dict]) -> dict[str, dict]:
    """subagent イベント列を invocation 単位でペアリングし、集計メトリクスを返す。

    invocation の同定:
      `(session_id, subagent_type)` でグルーピングする。subagent_id を持つ event は、同じ ID の
      開始と完了を時間差に関係なく 1 件にまとめ、再開された agent は実行ごとに 1 件とする。
      subagent_id の無い旧 event は、各バケット内で subagent_start (PostToolUse 由来) と
      subagent_lifecycle_start (SubagentStart 由来) を timestamp 順にマージ。
      `INVOCATION_MERGE_WINDOW_SECONDS` 以内に発火した「異なる source」は同一 invocation の重複扱い、
      それ以上離れていれば別 invocation。これにより両 hook 並列発火・lifecycle のみ・PostToolUse のみ・
      flaky の混在いずれも正しく invocation 数を出せる。

    failure 判定:
      各 invocation について `start.success=False OR stop.success=False` のとき 1 failure。
      starts と stops の件数が一致しない場合は「起動失敗で stop が来ない」シナリオとみなし
      stop プールを消費しないペアリングに切り替える。

    Duration:
      subagent_id を持つ invocation は、同期実行なら `start.duration_ms` (PostToolUse の
      totalDurationMs)、それ以外は開始から同じ subagent_id の stop までの時間。stop が無ければ
      所要時間なしとし、平均に含めない。
      subagent_id の無い旧 event は `stop.duration_ms` を優先し、無ければ `start.duration_ms`。

    返却フォーマット:
      {name: {"count": int, "failure_count": int, "failure_rate": float, "avg_duration_ms": float|None}}
    """
    type_count: Counter = Counter()
    failure_counter: Counter = Counter()
    invocation_durations: dict[str, list[float]] = {}
    for _, name, invocations, stops_sorted in _iter_buckets(events):
        failures, durations = _process_bucket(invocations, stops_sorted)
        type_count[name] += len(invocations)
        failure_counter[name] += failures
        if durations:
            invocation_durations.setdefault(name, []).extend(durations)

    return _build_metrics(type_count, failure_counter, invocation_durations)
