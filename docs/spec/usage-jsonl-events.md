# `usage.jsonl` のイベント形式

`hooks/record_*.py` 各種が `~/.claude/transcript-analyzer/usage.jsonl`
(プラグイン稼働時) または `data/usage.jsonl` (テスト時) に追記する
**append-only event log** の event schema 仕様。

生 transcript (`~/.claude/projects/`) のフォーマットと Hook 入力 JSON の
schema は `docs/transcript-format.md` を参照。
Archive 互換性のための schema 進化規約 (tier 1/2/3 fingerprint, secondary_key
dispatch table) も `docs/transcript-format.md` に集約。

## 共通

- 1 イベント = 1 行 JSON (JSONL)。
- 共通フィールド: `event_type` / `project` / `session_id` / `timestamp` (ISO 8601 UTC `+00:00`)。
- PostToolUse 系には `duration_ms` / `permission_mode` / `tool_use_id` / `success` が付加される。
  `subagent_start` の `duration_ms` だけは意味が異なる (下記「`subagent_start` 注意」)。
- PostToolUseFailure 系には `success: false` と `error` / `is_interrupt` が付加される。
- rescan が書く `skill_tool` / `subagent_start` / `user_slash_command` には、共通フィールドと名前のほかに、
  live hook の記録と対応付ける ID (`tool_use_id` / `prompt_id`) だけがある。transcript に無ければキーごと省略。
  対応付けの規則は `docs/transcript-format.md` を参照 (Issue #150)。

## イベント代表例

```jsonc
// Skill ツール呼び出し（PostToolUse(Skill)）
{"event_type": "skill_tool", "skill": "user-story-creation", "args": "6",
 "project": "chirper", "session_id": "...", "timestamp": "2026-02-28T10:00:00+00:00",
 "duration_ms": 1234, "permission_mode": "acceptEdits", "tool_use_id": "toolu_...", "success": true}

// Skill ツール失敗（PostToolUseFailure(Skill)）
{"event_type": "skill_tool", "skill": "user-story-creation", "args": "6",
 "project": "chirper", "session_id": "...", "timestamp": "2026-02-28T10:00:01+00:00",
 "success": false, "error": "...", "is_interrupt": false}

// ユーザーの slash コマンド（UserPromptExpansion / UserPromptSubmit）
// 組み込みコマンドとその別名は、この event では記録しない (analyzer/builtin_commands.py)。/init のように Skill ツールからも
// 起動できるものは、その場合だけ skill_tool になる。同梱の Skill / Workflow は記録する。
// 1 回の起動で両 hook が発火しても 1 件だけ記録する (発火順は問わない)。同じ hook の連打は別々に記録する。
// source は先に記録した hook を示す "submit" / "expansion"。現行の Claude Code では通常 "submit"。
// skill は source="submit" なら入力されたままの名前、"expansion" なら解決後の名前 (例: "/plugin:name"。
// 同梱 Skill の別名も解決され、"/review" は "/code-review" になる)。
// 集計には下の slash_command_pair で読み替えた名前を使う。
// prompt_id は両 hook の対応付けに使う。payload に無い場合はキーごと省略。
// 対応付けの条件は docs/transcript-format.md を参照。
{"event_type": "user_slash_command", "skill": "/name", "args": "", "source": "submit",
 "project": "chirper", "session_id": "...", "timestamp": "2026-02-28T10:05:00+00:00",
 "prompt_id": "550e8400-..."}

// 後から来た hook と、上の記録との対応付け。**件数に数えない**。
// (session_id, timestamp, recorded_skill) が元の user_slash_command を指す。timestamp は元の記録と同じ値
// (この event の発生時刻ではない) で、archive でも必ず同じ月に移る。
// 読み手は analyzer/slash_command.py の resolve_slash_commands を通す
// (skill を resolved_skill に読み替え、この event を取り除く)。
{"event_type": "slash_command_pair", "recorded_skill": "/name", "resolved_skill": "/plugin:name",
 "project": "chirper", "session_id": "...", "timestamp": "2026-02-28T10:05:00+00:00"}

// Subagent 起動（PostToolUse(Task|Agent) のみが count に入る正規観測点）
// `tool_use_id` は live hook / rescan 共通 schema。
{"event_type": "subagent_start", "subagent_type": "Explore",
 "project": "chirper", "session_id": "...", "timestamp": "2026-02-28T10:06:00+00:00",
 "subagent_id": "ad0bcda7e68431379",  // 起動された agent の ID。payload に無ければキーごと省略
 "duration_ms": 90000,                // 実行時間。同期実行のみ。非同期起動と失敗では launch_duration_ms になる
 "permission_mode": "default", "tool_use_id": "toolu_..."}

// Subagent ライフサイクル開始（SubagentStart 経由・補助観測。count に入らない）
{"event_type": "subagent_lifecycle_start", "subagent_type": "Explore", "subagent_id": "ad0bcda7e68431379",
 "project": "chirper", "session_id": "...", "timestamp": "2026-02-28T10:06:00+00:00"}

// Subagent 終了（SubagentStop）
// 実 hook payload に duration_ms / success は **存在しない** (Issue #100 / #93)。
// 再開された agent は同じ subagent_id で start / stop を繰り返す。1 回の実行に stop が複数あれば、集計では最後の 1 件を使う。
{"event_type": "subagent_stop", "subagent_type": "Explore", "subagent_id": "ad0bcda7e68431379",
 "project": "chirper", "session_id": "...", "timestamp": "2026-02-28T10:07:30+00:00",
 "agent_transcript_path": "/Users/.../projects/.../agent_....jsonl"}

// セッション開始 / 終了
{"event_type": "session_start", "source": "startup", "model": "claude-opus-4-7",
 "project": "chirper", "session_id": "...", "timestamp": "2026-02-28T10:00:00+00:00"}
{"event_type": "session_end", "reason": "logout",
 "project": "chirper", "session_id": "...", "timestamp": "2026-02-28T11:00:00+00:00"}

// コンテキスト圧縮
{"event_type": "compact_start", "trigger": "auto",
 "project": "chirper", "session_id": "...", "timestamp": "2026-02-28T10:30:00+00:00"}
{"event_type": "compact_end", "trigger": "auto",
 "project": "chirper", "session_id": "...", "timestamp": "2026-02-28T10:30:05+00:00"}

// Notification（idle, 確認待ち等）
// notification_type は hook の値をそのまま記録する。`permission_prompt` / `idle_prompt` / `auth_success` など。
// 件数は dashboard / summary に出さない。period 内の活動の有無 (`session_stats`) の判定には使う。
{"event_type": "notification", "notification_type": "idle_prompt",
 "project": "chirper", "session_id": "...", "timestamp": "2026-02-28T10:45:00+00:00"}

// InstructionsLoaded（CLAUDE.md / .claude/rules/*.md / AGENTS.md のロード）
{"event_type": "instructions_loaded", "file_path": "/path/to/CLAUDE.md",
 "memory_type": "Project", "load_reason": "session_start",
 "project": "chirper", "session_id": "...", "timestamp": "2026-02-28T10:00:01+00:00"}

// assistant message ごとの token + model 観測（Stop / SessionEnd hook で main / per-subagent transcript から抽出）
// Issue #99 / v0.8.0〜。session 単位 cost (実測 token × 価格表) の入力源。
{"event_type": "assistant_usage",
 "project": "chirper", "session_id": "...", "timestamp": "2026-02-28T10:00:00+00:00",
 "model": "claude-sonnet-4-6",
 "input_tokens": 1234, "output_tokens": 567,
 "cache_read_tokens": 8900, "cache_creation_tokens": 1000,
 "cache_creation_1h_tokens": 700,  // cache_creation_tokens のうち 1h TTL 分。内訳欠損時 null
 "message_id": "msg_abc...",
 "service_tier": "standard",        // 任意。transcript の message.usage.service_tier。欠損時 null
 "inference_geo": "us-east",        // 任意。transcript の message.usage.inference_geo。欠損時 null
 "speed": "standard",               // transcript の message.usage.speed ("standard" | "fast")。欠損時 null
 "source": "main"}                  // "main" | "subagent" — どの transcript から拾ったか（集計軸）
```

### `session_start` 注意 (Issue #148)

`session_start` の行数は session 数と一致しない。SessionStart hook は 1 つの session で
複数回発火するため、session を数えるときは `analyzer.session` を経由して一意な `session_id` で数える。

| `source` | 発火する場面 | `session_id` |
|---|---|---|
| `startup` | 新しい session | 新しい |
| `clear` | `/clear` | 新しい |
| `resume` | `--resume` / `--continue` / `/resume` | **引き継ぐ** |
| `compact` | 自動または手動の compaction | **引き継ぐ** |
| `fork` | `--fork-session` / `/fork` / `/branch` など、既存 session からの分岐 | 新しい |

- 値と場面の出典: [hooks#sessionstart](https://code.claude.com/docs/en/hooks#sessionstart)
- `session_id` の列のうち、`startup` / `clear` / `resume` は実データで確認した (2026-12-24)。
  `resume` と `fork` は[公式の説明](https://code.claude.com/docs/en/how-claude-code-works#resume-or-fork-sessions)にも記載がある。
  `compact` は公式に明記が無く、手元の実データにも記録が無いため未確認 (Issue #148 の記述による)。
  違っていても、一意な `session_id` で数える集計の手順は変わらない
- rescan が書く `session_start` には `source` が無い

`session_end` の `reason` は `clear` / `resume` / `logout` / `prompt_input_exit` / `other`。
`bypass_permissions_disabled` は Claude Code v2.1.234 で廃止された。`resume` は `/resume` で
別の session に切り替えたときの値で、終わった側の session に付く。

### `subagent_start` 注意 (Issue #137)

- **`subagent_id`**: `tool_response.agentId`。payload 直下の `agent_id` は hook が発火した側の ID で、
  入れ子の起動では親 subagent を指すため使わない。
- **`duration_ms`** は実行時間、**`launch_duration_ms`** は起動処理だけの時間 (数 ms)。両方を同時には持たない。

  | PostToolUse の `tool_response.status` | 記録する field |
  |---|---|
  | `completed` (同期実行) | `duration_ms` = `totalDurationMs` (無ければ payload の `duration_ms`) |
  | `async_launched` / `teammate_spawned` など | `launch_duration_ms` = payload の `duration_ms` |
  | status 無し (古い版) | `duration_ms` = payload の `duration_ms` |
  | PostToolUseFailure | `launch_duration_ms` = payload の `duration_ms`。同期実行の途中で失敗した場合は、失敗までの実行時間が入る |

- 本 field の導入前に記録された event は `subagent_id` を持たず、非同期起動でも `duration_ms` に
  起動処理の時間が入っている。補正はしない。

### `subagent_stop` 注意

- **`subagent_type == ""` レコードが構造的に存在する**: SubagentStop hook は
  メインスレッド停止時にも誤発火することがあり、その場合 `subagent_type` が空。
  集計側 (`analyzer.subagent._bucket_events`) で `if not name: continue` により
  構造的に除外している。背景・観察値・diagnostic 手順は
  `docs/reference/subagent-invocation-pairing.md` の "Known artifact" 節を参照。
- **`duration_ms` / `success` は記録しない**: 実 hook payload に存在しないため
  `hooks/record_subagent.py:_handle_subagent_stop` はこれらを書き出さない。
- **`agent_transcript_path`**: SubagentStop hook 入力に含まれる場合のみ
  capture (filter validation 用 evidence)。aggregator では filter / dedup key
  として使わない (capture only)。

### `assistant_usage` 注意 (Issue #99 / v0.8.0〜)

- **同じ message の行が複数ある場合** (Issue #162): transcript には同じ `message.id` の行が複数書かれ、最初の行が
  書きかけの usage (`output_tokens` が 1 などの小さい値、`speed` なし) のことがある。1 つの transcript の中では、usage を読めた**最後の行**の値を使う。
  `timestamp` と記録の順序は、usage を読めた**最初の行**のもの。usage の無い行や不正な行では置き換えない。
  live hook と rescan で共通。
  - **既知の制約**: 記録の時点で書きかけの行しか無ければ、待たずにその値で記録する。`usage.jsonl` は追記のみなので、
    後から確定した行が書かれても更新しない (`--overwrite` を付けない rescan でも補正されない)。出力 token と cost が少なく残る
- **dedup key**: 記録済みの event に対しては、live hook も rescan も `message_id` で **first wins** (先に記録した方が残る)。session を見ないのは、
  fork 先の transcript に写された message を二重に数えないため。rescan 二重実行 /
  hook 再発火 / main + subagent 経路で同 `message_id` を二重観測しても 1 件に
  集約する idempotent 保証。live hook (`hooks/record_assistant_usage.py`) と
  rescan (`scripts/rescan_transcripts.py`) の両経路で同 schema を使う。既存 `usage.jsonl` を line 単位で scan して set 化してから新規分のみ append する。
  Stop と SessionEnd の hook は重なりうるため、live hook は追記の直前に排他 lock を取り、
  最初の scan より後に増えた分を読み直してから、新規分をまとめて書く。rescan も同じ手順を取る。
- **main と subagent の transcript に同じ message がある場合 (既知の制約)**: live hook は常に main の値を、rescan は
  `timestamp` (usage を読めた最初の行の時刻) が早い方の値を記録する。同時刻なら main の値になる。そのため、
  subagent 側の方が早く、かつ usage の値も違う場合に、両者の token と cost が一致しない (値が同じなら、
  違うのは `source` と `timestamp` だけ)。手元の transcript (2026-12-26) に、
  両方に現れる message は無い。
- **fork した session** (Issue #158): fork 先の transcript に写された fork 元の message は、`usage.jsonl` に
  記録があれば、fork 先では記録しない。どの session にも記録が無ければ (プラグイン導入前など)、
  先に hook が動いた session の分として 1 回だけ記録する。
- **archive 済みの session の fork (既知の制約)**: live hook は、Stop を遅くしないため archive を確認しない。
  archive に移った session を fork すると、fork 前の message が fork 先の session の分としてもう一度記録され、
  archive を含む集計 (`--include-archive`) では二重に計上されうる。rescan は archive も確認する。
- 本対応より前に二重に記録された event は補正しない。
- **transcript ↔ event field の key 名マッピング** (intentional な改名):

  | transcript の `message.usage.*` | event field |
  |---|---|
  | `input_tokens` | `input_tokens` |
  | `output_tokens` | `output_tokens` |
  | `cache_read_input_tokens` | `cache_read_tokens` |
  | `cache_creation_input_tokens` | `cache_creation_tokens` |
  | `cache_creation.ephemeral_1h_input_tokens` | `cache_creation_1h_tokens` |
  | `service_tier` | `service_tier` (passthrough) |
  | `inference_geo` | `inference_geo` (passthrough) |
  | `speed` | `speed` (文字列のみ passthrough) |

  cache 系のみ `_input_tokens` サフィックスを `_tokens` に統一する
  (`docs/reference/cost-calculation-design.md` §6 と整合)。
- **`cache_creation_1h_tokens`** (Issue #139): `cache_creation_tokens` は 5m + 1h の
  **合計**で、本 field はその**内数**。加算すると二重計上になる。5m 分は
  `cache_creation_tokens - cache_creation_1h_tokens` で求める。
  transcript に `cache_creation` 内訳が無い場合は `null` (観測された `0` と区別)。
  本 field の導入前に記録された event は key 自体を持たない。`null` / key 欠損は
  どちらも、cost 計算では全量を 5m として扱う。過去 event は rescan でも補完されない
  (dedup が first wins のため)。
- **`service_tier` / `inference_geo`**: transcript の `message.usage` から passthrough。
  値の正規化はしない (real-world data quirks をそのまま見せる方針)。観測欠損時は
  `null`。
- **`speed`** (Issue #151): request が実際に動いた速度。公式の値は `"standard"` / `"fast"`
  ([fast-mode](https://platform.claude.com/docs/en/build-with-claude/fast-mode)、2026-12-24 確認)。
  未知の文字列もそのまま記録し、文字列以外と欠損は `null` とする。cost 計算では `"fast"` だけを
  特別に扱い、それ以外 (`null`、未知の値、key 欠損) はすべて standard として計算する。
  - 本 field の導入前に記録された event は key 自体を持たない。過去 event は rescan でも
    補完されない (dedup が first wins のため)
  - 手元の transcript (2026-12-24) の assistant 行では、`"standard"` と、`<synthetic>` の `null`、
    古い行の key 欠損だけを確認した。`"fast"` の実例は未確認で、形は公式の説明による
- **`model: "<synthetic>"`** (Issue #149): Claude Code が API を呼ばずに作る assistant message
  (API エラーの表示など)。実際のモデルではない。記録はするが、**集計では必ず除く**。
  `event_type == "assistant_usage"` を直接数えず、`analyzer.cost.is_model_usage()` を使う。
  - 除く対象: message 数、token、cost、モデル表示、`service_tier`、割合の分母、期間内の活動の判定
  - 記録を止めない理由: 記録済みの event が usage.jsonl と archive にあり、集計側の除外は
    どのみち要る。記録側でも除くと、判定が 2 か所に増える
  - 実データ (2026-12-24、hot + archive の `assistant_usage` 40,659 件) では 48 件。token は
    すべて 0、`service_tier` / `inference_geo` はすべて `null`。ほかに `claude-` で始まらない値は無い
- **`source` field**: `"main"` (メイン session transcript = hook 入力
  `transcript_path`) / `"subagent"` (`<session_dir>/subagents/agent-<agent_id>.jsonl`)
  の 2 値。後段集計で軸として使う (= subagent invocation 単位の cost 帰属)。
- **per-subagent transcript の対象絞り込み**: Issue #93 で確定した
  `subagent_type == ""` filter rule 適用後の **type 入り invocation のみ**
  処理する (空 type の orphan invocation は除外)。判定に使う情報源 (Issue #141):
  - live hook: `subagent_start` / `subagent_lifecycle_start` / `subagent_stop` のいずれかに
    ある `subagent_id`。組み込みの `web-fetch` は plugin の hook に SubagentStart / SubagentStop が
    届かないため、`subagent_stop` だけでは漏れる。
  - rescan: main transcript の `toolUseResult.agentId`、または `agent-<agent_id>.meta.json` の
    `agentType` (入れ子の subagent は main transcript に現れない)。
- **収集の時点**: Stop と SessionEnd。Stop の時点で書き込まれていない message (実行中の
  background subagent、遅れて書かれる transcript の末尾) は、次の Stop か SessionEnd で拾う。
  SessionEnd が発火せずに終わった session や、SessionEnd より後に書かれた分は rescan で補う。
- **drop 条件 (silent skip)**:
  - `message_id` 欠損 → drop。dedup key を作れないため
  - token の値が整数でない → その行を drop。欠損と `null` だけは `0` として読む。
    小数、数字の文字列、空文字、`false` なども整数とみなさない
  - timestamp parse 失敗 / 空 → drop
  - naive datetime も UTC として扱わず drop (= 既存
    `analyzer.subagent._week_start_iso` の safety belt 規律とは別。本 event は
    transcript の `+00:00` 付き ISO のみを正とする)
- **archive tier 2 dispatch**: `assistant_usage` event は
  `(session_id, message_id)` の secondary key を持つので、`analyzer/archive/usage.py`
  の `_TIER2_DISPATCH` table に `assistant_usage` → `message_id` を additive で
  追記する (後続 archive 互換性確保)。

## 関連 reference

- `subagent_start` / `subagent_lifecycle_start` / `subagent_stop` の三本立て
  観測点が **なぜそうなっているか**、`(session, type)` バケットでの invocation
  同定アルゴリズム、failure / duration ペアリング、`frozenset(event_types)`
  フィルタの教訓は `docs/reference/subagent-invocation-pairing.md` を参照。
- 生 transcript ↔ usage.jsonl の照合 (Stop hook での verify_session) が依拠する
  Hook 入力 schema は `docs/transcript-format.md` を参照。
- `assistant_usage` の集計仕様 (4 token × per-1M-token rate / model 別集約 /
  Sonnet fallback) は `docs/reference/cost-calculation-design.md` §10 を参照。
