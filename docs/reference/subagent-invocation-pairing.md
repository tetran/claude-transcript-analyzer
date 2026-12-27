# Subagent invocation 単位の同定とペアリング — 設計判断

`analyzer.subagent.aggregate_subagent_metrics()` および `analyzer.subagent.usage_invocation_events()` が依拠する **invocation 単位 同定アルゴリズム** の設計根拠と、過去に踏み抜いた DRY trap の教訓。

event の正規 schema (`subagent_start` / `subagent_lifecycle_start` / `subagent_stop` のフィールド形) は `docs/spec/usage-jsonl-events.md` を参照。

## なぜ正規/補助の二重観測か

Subagent 起動 hook は **`PostToolUse(Task|Agent)`** を **正規観測点** とし `event_type: subagent_start` で記録する。`SubagentStart` hook 由来は **補助観測** として `event_type: subagent_lifecycle_start` で別 event_type に 分けて記録する。

二重観測する理由は、**どちらか片方だけだと flaky モードで取りこぼす**から:

| 発火モード | PostToolUse 単独 | SubagentStart 単独 | 二重観測 |
|---|:---:|:---:|:---:|
| 両方発火 (通常) | ✅ | ✅ | ✅ (1 invocation に統合) |
| PostToolUse のみ (lifecycle 落ち) | ✅ | ❌ | ✅ |
| lifecycle のみ (PostToolUse 落ち) | ❌ | ✅ | ✅ |
| 起動失敗 (start fail で stop 来ない) | ✅ | — | ✅ |

count に入れる正規観測点を 1 本に固定しないと double-count するし、 かといって PostToolUse だけにすると lifecycle のみで来る invocation を 取りこぼす。**event_type を分けて両方残し、aggregator 側で invocation 同定を担う** ことで取りこぼし・二重計上のどちらも避ける。

## Invocation 同定 — agent id がある event (Issue #137)

`subagent_id` を持つ event は、`_agent_runs()` が **run** (1 回の実行) に分け、**1 run = 1 invocation** と数える。

- 同じ ID の SubagentStart と PostToolUse は、**時間差に関係なく** 1 件。同期実行では SubagentStart が開始時、
  PostToolUse が完了時に届くので、時間窓では束ねられない
- 並行して起動した同 type の agent は、1 秒以内でも ID が違えば別の invocation
- 対応する SubagentStart が無い PostToolUse (hook の取りこぼし、`web-fetch`) も 1 件

### 再開 (resume) された agent は、実行のたびに 1 件と数える

再開されると、同じ ID で SubagentStart / SubagentStop がもう 1 組発火する。PostToolUse(Agent) は最初の起動の
1 回だけである。実データでは、再開を含む session で SubagentStart と SubagentStop の件数が一致し、
PostToolUse は agent 1 つにつき 1 件以下だった。つまり SubagentStart 1 回が実行 1 回に当たる。

agent 1 つを 1 件とする案は採らない。理由は次の 3 つ。

- 再開は新しい作業で、token も使う。後日の再開を 1 件目に含めると、その日の利用が daily trend や期間切替から消える
- 所要時間は実行ごとに測る (待機時間を含めない)。件数も実行ごとなら、1 件に対して sample は最大 1 つになる
- `subagent_id` の無い旧 event も、再開を別の件として数えてきた

そのため、件数は「Agent tool を呼んだ回数」より多くなりうる。

### 片方の hook にしか ID が無い場合

teammate の起動などで PostToolUse に `agentId` が無いときは、次節の時間窓で SubagentStart と合わせる。
失敗の event (`success: false`) は SubagentStart と合わせない。ほとんどは agent が生まれる前の起動の失敗だからである。
同期実行の subagent が文章を出力する前に API エラーで終わった場合は、SubagentStart も届いているので 2 件になる
(`docs/spec/dashboard-api.md` の「既知の制限」)。

## Invocation 同定 (旧 event) — `(session, type)` バケット内の timestamp 順マージ

`subagent_id` の無い event だけに使う (`_merge_by_time()`)。過去の件数を変えないため、規則は変えていない。

`(session_id, subagent_type)` バケットごとに `subagent_start` と `subagent_lifecycle_start` を **timestamp 順マージ** して invocation を 構築する。判定ルール:

```
INVOCATION_MERGE_WINDOW_SECONDS = 1.0

for each pair (start_ev, lifecycle_ev) in time-sorted bucket:
    if abs(start_ev.ts - lifecycle_ev.ts) <= 1s:
        → 同一 invocation の重複発火 (1 件にまとめる)
    else:
        → 別 invocation
```

- 1 秒以内に発火した start と lifecycle は **同一 invocation の重複扱い**
- それ以上離れていれば **別 invocation**
- これにより両方発火・lifecycle のみ・start のみ・disjoint な flaky パターンすべてを取りこぼさず・二重計上もせず数える

これは時系列近似で、既知のずれがある。1 秒を超える同期実行は 2 件に数えられ、同 type の並行起動でも
余分に数えることがある。そのため、旧 event を含む期間の件数は実態より多めに出る。

## 所要時間 — agent id による対応付け (Issue #137)

所要時間は run ごとに測る。

- 次の run が始まる前の **最後の** stop を、その run の終了とみなす。SubagentStop hook が停止を差し止めると、
  SubagentStart 無しで stop が再び届くため。同じ hook の多重発火なら間隔は短く、どれを選んでも差は小さい
- 所要時間は、同期実行なら `start.duration_ms` (`totalDurationMs`)、それ以外は開始から stop まで
- stop の無い run は **所要時間なし**。0 や `launch_duration_ms` で埋めない
- 再開までの待機時間はどの run にも含まれない

`subagent_id` の無い旧 event は、次節の時刻による対応付けのまま扱う。

## failure / duration 集計 — invocation 単位ペアリング

以下の時刻による対応付けは `subagent_id` の無い旧 event に使う (`_pair_by_time()`)。

`analyzer.subagent.aggregate_subagent_metrics()` に統一。 `(session_id, subagent_type)` でグルーピングし時系列順に start↔stop を **invocation 単位でペアリング** したうえで:

- 各 invocation について `start.success=False OR stop.success=False` のとき 1 failure として計上 (同 invocation の重複発火は構造的に 1 件に)
- 起動失敗 (start fail) で stop が来ないケースは「starts と stops の件数 不一致」を見て stop プールを消費しないペアリングに切り替える
- duration は **invocation ごと** に `stop.duration_ms` (end-to-end) を優先、 無ければ `start.duration_ms` (起動オーバーヘッド) を fallback とする (type 単位 fallback はバイアスになるため不採用)

## 設計教訓 — `frozenset(event_types)` フィルタは dedup を担えない

過去に `subagent_ranking` と `total_events` で件数が食い違った (PR #12 codex review round 9-10 P2)。原因は前者が `aggregate_subagent_metrics` の invocation 同定経由、後者が `frozenset(event_types) ⊂ {whitelist}` の **生イベントフィルタ経由** で、後者に dedup 知識が無かった。

`frozenset(event_types)` フィルタは **「include / exclude」しか表現できず dedup semantics を持てない**。同じイベントログから 2 つ以上の view を 出していて片方が dedup する場合、もう一方も同じ helper を経由させなければ silent な UI inconsistency が出る。

### DRY 圧の発生源

`aggregate_*_metrics()` がドメインに既にあるなら、ヘッドライン / total 系の メトリクスは **必ずそれ経由** で計算する。convention で揃える、ではなく shared helper を passing through することで構造的に揃える。

ヘッドラインメトリクス (`total_events` / `daily_trend` / `project_breakdown`) も `analyzer.subagent.usage_invocation_events()` 経由で同じ invocation 同定を使い、 各 invocation の代表イベント (start を優先、無ければ lifecycle) 1 件だけを 反映する。これで lifecycle-only invocation も headline に現れ、 `subagent_ranking` と数字が必ず一致する。

### 回帰防止テスト

同一 fixture に対して `headline_count == ranking_count` を assert する **cross-aggregator invariant test** を、dual-hook の各 flake モード (start-only / lifecycle-only / both-merged-within-1s / both-disjoint) について書く。per-aggregator の単体テストは pass しても cross が壊れている ケースを catch する形。

## Pair-with-stop helper + cross-bucket attribution

start↔stop ペアリングが mismatched count (`len(starts) != len(stops)`) の時、 **naive 順次消費** は time bucket をまたぐ誤帰属を起こす:

```
2 successful starts (W1=2026-04-22, W2=2026-04-29) + 1 stop(success=False) on W2.

sequential pairing:
  start[0] (W1) ← stop[0] (W2 failed)  → W1 が failure を貰う (誤)
  start[1] (W2) ← (no stop)            → W2 に failure 無し (誤)
```

合計 failure_count は保存されるが、時間で区切った集計では **時間バケット帰属が壊れる**。週次の failure trend (Issue #60 で追加、#184 で削除) の Codex Round 2 で発覚。trend が無くなった今も、期間切替 (`_filter_events_by_period`) が同じ対応付けを使うため、取り違えると別の期間の stop を取り込む。

### Timestamp-window pairing で fix

`start[i]` を `[start[i].ts, start[i+1].ts)` の窓内にある未消費 stop と ペアリング (最後の start は `[start[i].ts, +∞)`)。窓外の orphan stop は 自然に落ちる。

### 共有 helper `_pair_invocations_with_stops`

当時は `_process_bucket()` と、週次 trend 用の `_bucket_invocation_records()` (Issue #184 で削除) の **両方** が start↔stop ペアリングを必要としていた。Round 1 では「drift guard test (`test_failure_count_matches_metrics_failure_count`)」で 2 関数の出力一致を 固定していたが、**両方が同じバグを抱えていた** ため drift guard は何も catch しなかった (drift guard は drift を検出するが drift を防がない)。

Refactor: `_pair_invocations_with_stops(invocations, stops)` を抽出し `[(invocation, paired_stop_or_None), ...]` を返す single source of truth に。 両 consumer がこれを呼ぶ構造にして、drift 自体を不可能にした。現在の consumer は `_process_bucket()` と `dashboard/aggregate.py:_filter_events_by_period()`。

### 教訓

- **「件数保存」≠「帰属正確性」**。time bucket 集計の後では distribution ズレが見える。totals だけ assert する test では通り抜ける。
- **Drift guard tests は drift を検出するが防がない**。並行する 2 関数が 「同じ入力に対して同じ derived value で合意すべき」なら、合意の shape を 抽出する (pair-up / bucketing / predicate)。`[(item, partner_or_None), ...]` は pair-with-optional の典型 shape。
- **Mirror 実装は boundary case で必ず drift する。Default to reuse, not mirror**。canonical の if/else 構造に encode された invariant は耳コピで再現できない。helper を抽出して両 callsite から import するのが第一手。
- **Mirror がやむを得ないときは boundary-case property test を canonical / mirror 両側に通す** (`canonical(x) == mirror_pre(x) ⊆ mirror(x) ⊆ pre-cut(x)` 等の関係を assert)。「Keep in sync」コメントは drift を **検出** するが **防止** はしない (drift guard と同じ限界)。
- **Issue #85 の実例**: `dashboard/server.py:_filter_events_by_period` が `_pair_invocations_with_stops` を mirror した結果、codex review 5 round で 6 件の boundary-case drift を再発見した (anchor set に lifecycle-only 漏れ / sibling pull が invocation 境界越え / `ts > now` の future-dated stop を re-include / `len(starts) == len(stops)` 時の sequential zip fallback 欠落 / 帰属が representative ts の選び方で pre-cutoff に逸脱 / 期間切替時の live diff snapshot reset 漏れ)。review iteration で N>3 件の boundary bug が出たら shared canonical へ refactor の signal。
- **対称ヒューリスティクスの未対称見落し**: `if failed and not paired:` を 書いたら `if succeeded and not paired:` も書く (or 起き得ない理由を証明)。 片方だけ書くと残った分岐がバグの抜け穴になる。
- **「共通化は別 PR で」コメントは技術負債の前兆**。次の review で出るバグが まさにその refactor を要求する。≤30 行で済む helper extraction は defer しない。
- **Cross-bucket test fixture を入れる**: 週境界をまたぐ start/stop を test fixture に明示的に置き、bucket ごとの count を assert (totals だけ ではなく)。

## 代表イベントの timing semantics — start preferred, end-time trap

`usage_invocation_events()` は invocation あたり 1 件の **代表イベント** に dedup する。選択ロジック (`analyzer/subagent.py:84-85`):

```python
result.append(inv.get("start") or inv["lifecycle"])
```

**両 hook 発火時 (通常)**: 代表は `subagent_start` (PostToolUse 由来)。 **lifecycle のみ発火時 (rare)**: 代表は `subagent_lifecycle_start`。

### Timing semantic の罠 — `subagent_start.timestamp == END time`

`subagent_start` は `PostToolUse(Task|Agent)` hook で書かれる。 **同期実行の PostToolUse は invocation 完了時に発火** するので (非同期起動では起動直後)、`_now_iso()` で書かれる `timestamp` は **終了時刻**。`subagent_lifecycle_start` (SubagentStart hook 由来) のみが「真の開始時刻」。

代表イベント選択の含意:

| ケース | 代表 event_type | timestamp 意味 | 区間復元 |
|---|---|---|---|
| 同期実行 | `subagent_start` | END | `[end - duration_ms/1000, end]` |
| 非同期起動 | `subagent_start` | 起動直後 | `[開始, stop]` (stop が無ければ点区間) |
| lifecycle のみ (rare) | `subagent_lifecycle_start` | START | `[start, start + duration_ms/1000]` |

`event_type == "subagent_lifecycle_start"` を条件に start-time 処理を分岐 させると、**通常パスは never-fires**。本番データの大半は代表が `subagent_start` になることに留意。

### Week-bucketing は lifecycle 優先

時刻バケッティング (週境界、時刻ヒートマップ) では `lifecycle.timestamp` の方が「開始時刻」として正しい。週次 trend (Issue #184 で削除) は `lifecycle or start` の順に選んでいた。**週境界をまたぐ pair** (Sun 23:59 lifecycle + Mon 00:00 PostToolUse) は週 N に bucket されるべきで、 `start` 優先だと週 N+1 に誤分類される。開始時刻で区切る集計を新しく書くときも同じ順にする。

### `subagent_lifecycle_start` は `duration_ms` を持たない

`hooks/record_subagent.py:_handle_subagent_start` (SubagentStart hook handler) は `duration_ms` を **書かない**。`subagent_stop` のみが書く。Lifecycle-only invocation で `ev.duration_ms` を直読みすると `None` になるので、所要時間は対応する stop から取る。

新しい timing analytics を書く時は **lifecycle-only branch の test を別に 書く**。fixture が `duration_ms=N_000` を強制する scaffolding は本番 shape と乖離するので、`duration_ms` を omit した regression test を 1 本足す。

### 教訓

- `PostToolUse(<tool>)` の `_now_iso()` は **終了時刻**。event_type に `start` が入っていても発火時刻は完了時。field 名だけでなく hook の発火 タイミングを audit する。
- 代表イベントの選択 1 行 (`a or b`) に巨大な timing semantic が乗る。 downstream attribution が「両 hook = ?」branch を持つ時はその branch が fire する fixture を意識的に作る。

## Module responsibility boundary

本リポは **subagent 関連ロジックの owner module を type で分割** している。

| module | owns | imports / consumes |
|---|---|---|
| `analyzer/subagent.py` | invocation 同定 (`(session, type)` バケット, merge window), pair-with-stop, failure rules, interval semantics — 「subagent invocation 意味論」全部 | (lower-level: 他の module から import される側) |
| `dashboard/server.py` | dashboard 固有 filter, API response shape 構築 | `analyzer.subagent` を import |

### 規律: cross-cutting helper は **lower module** に置く

`analyzer/subagent.py` は `dashboard/server.py` と `reports/summary.py` の **両方** に既に依存される位置。新 helper を `dashboard/server.py` 側に 書くと、後で `reports/` でも要るとなった時に migration コスト (rewrite + import 配線) が発生する。

判断ルール: 「`reports/summary.py` がいつかこの helper を必要とする可能性 があるか?」 yes なら最初から `analyzer/subagent.py` に置いて dashboard が import する。

## Known artifact: SubagentStop hook の type 欠損 / agent_id 多重発火

Issue #93 (#100 で対応) のローカル観察で判明した Claude Code SubagentStop hook の anomaly。
本リポは aggregator 側 filter / dedup で 100% 救済する (post-hoc heuristic 不要)。

### 観測 (起票時 #93 + 全期間)

- **type='' (subagent_type 空文字)**: 起票時 137/238 (57.6%), 全期間 183/307 (59.6%)
- **agent_id 多重発火**: 全期間 3 組 / 最大 4 重複

### type='' の正体 — メインスレッド停止時の SubagentStop hook 誤発火

実 subagent 不在 / per-subagent transcript file (`~/.claude/projects/.../<agent_id>.jsonl`)
も filesystem 上に存在しない。**メインスレッド停止時に SubagentStop hook が
混信して発火している** と判定。Claude Code 本体側の bug 性が高いが、本リポでは
aggregation 時の `if not name: continue` (= `_bucket_events` の type='' 除外)
で構造的に弾く方針。`_handle_subagent_stop` で `agent_transcript_path` を新規 capture
することで「値の有無 = 実 subagent 由来か / メイン誤発火か」を後追い検証可能にする
(filter validation 用 evidence、aggregator では使わない)。

### `duration_ms` / `success` フィールドは実 payload に存在しない

#93 ローカル観察で SubagentStop hook の生 payload を確認したところ、
`duration_ms` も `success` も hook 入力に存在しない。`_handle_subagent_stop` の
`if "duration_ms" in data` / `if "success" in data` ガードは **常に False**
だったため、削除しても data loss なし (= aggregator は元々 stop の duration を
受け取っていなかった。`_invocation_duration` の stop fallback も実は never-hit)。

### agent_id 多重発火 = `(session_id, subagent_id)` min(timestamp) dedup で救済

> 以下は start 側に `subagent_id` が無い旧 event の扱い。ID がある場合、2 件目以降の stop は再開後の run の
> 終了かもしれないため、ここでは残し、run に分けた後で run ごとに 1 件を選ぶ (Issue #137)。

`_bucket_events` の `subagent_stop` 振り分け段で `(session_id, subagent_id)` を
dedup key とし、**timestamp 最小** の 1 件のみを採用する (2-pass)。`subagent_id`
が空 ("") の場合は dedup key を共有せず個別扱い (= 既存ペアリング挙動を破壊
しない)。type='' filter が先で agent_id dedup が後 — 順序を逆にすると `type=''`
stop の `agent_id` で `seen` を汚染して本物の subagent の dedup に干渉する
可能性がある。input-order first-wins ではなく min(timestamp) を採用する理由は
`scripts/rescan_transcripts.py --append` 経由で input order が timestamp 順と
乖離する可能性があるため。

`dashboard/server.py:_filter_events_by_period` (period 切替 7d/30d/90d 用 view
構築) は invocation/pair 構築を canonical 関数 (`_bucket_events` /
`_build_invocations` / `_pair_invocations_with_stops`) に **直接委譲** する形に
整理 (= 旧 mirror 実装は撤去、Issue #100 で実施)。`id(ev)` で events list 内の
index に逆引きして kept set 伝播に橋渡しする。これにより `_bucket_events` 側の
semantic 変更 (本 PR の dedup 追加など) は dashboard 経路にも自動反映される
(= 上記 Issue #85 教訓「mirror 実装は boundary case で必ず drift する」を構造的
に排除)。canonical の dedup が dashboard 経路に届くのは、dup stops が同 session
内で timestamp 近接 → period 境界跨ぎ問題が起きないため副作用ゼロ。

### `agent_transcript_path` capture の対称性

`agent_transcript_path` capture は **`SubagentStop` event のみ** に追加される。
`PostToolUseFailure(Task|Agent)` 経由で記録される `subagent_start (success=False)`
レコード等には含まれない (= 上流 hook payload にそもそも該当 field が無い)。
失敗 subagent の forensics は別シグナル (`subagent_start.success` / 直前 start
ペアリング等) を使う必要がある。

### 過去 data 救済範囲

- type='' event 183 件 + 多重 stop 7 件は aggregation 時 filter / dedup で
  100% 即時救済 (新規 backfill は不要)
- 過去 archive にも `duration_ms` / `success` が含まれる stop event が残るが、
  reader は付加 field を silent ignore するため互換問題なし
  (`_invocation_duration` は順に `stop.duration_ms` → `start.duration_ms` を
  なめるが、本変更後の新規 stop には `duration_ms` が来ない / 過去 stop には
  来ているケースもある混在を許容)

### 関連
- Issue #100 (本対応 PR) / Issue #93 (調査母体)
- `_handle_subagent_stop` capture 拡張: `hooks/record_subagent.py`
- dedup 実装: `analyzer.subagent._bucket_events`

## 関連 source

| 概念 | 実装場所 |
|---|---|
| 全集計が共有する invocation 列 | `analyzer.subagent._iter_buckets()` |
| invocation 同定 | `analyzer.subagent._build_invocations()` |
| agent id による run 分割 | `analyzer.subagent._agent_runs()` |
| 旧 event の時間窓マージ | `analyzer.subagent._merge_by_time()` |
| failure / duration ペアリング | `analyzer.subagent.aggregate_subagent_metrics()` |
| pair-with-stop (cross-bucket attribution) | `analyzer.subagent._pair_invocations_with_stops()` |
| ヘッドライン用代表イベント | `analyzer.subagent.usage_invocation_events()` |
| マージウィンドウ定数 | `analyzer.subagent.INVOCATION_MERGE_WINDOW_SECONDS = 1.0` |

