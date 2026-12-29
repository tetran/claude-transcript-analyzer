# Claude Code トランスクリプトのファイル構造

このプロジェクトが解析対象とする Claude Code トランスクリプト（`.jsonl`）の場所と構造をまとめたドキュメント。

## ファイルの場所

```
~/.claude/projects/<project-dir>/<session-id>.jsonl
```

Windows では `%USERPROFILE%\.claude\projects\<project-dir>\<session-id>.jsonl` (Claude Code 本体の `HOME` 解決と同じ規約)。

### `<project-dir>` の命名規則

セッションを開始したディレクトリの絶対パスを正規化したもの。作業中に `cwd` が変わっても、`<project-dir>` は変わらない (`/cd` でセッションごと移した場合は確かめていない)。

**ASCII の英数字以外をすべて `-` に変換する。** `/`, `\`, `:`, `.` だけでなく、`_`・空白・記号・日本語も対象になる。先頭の `-` はそのまま残る。

```
/Users/foo/myapp                →  -Users-foo-myapp
/Users/foo/my_app               →  -Users-foo-my-app
/Users/foo/.worktrees/issue-1   →  -Users-foo--worktrees-issue-1
/Users/foo/a b@c+d~e:f\g        →  -Users-foo-a-b-c-d-e-f-g
/Users/foo/日本語               →  -Users-foo----
```

macOS の Claude Code v2.1.358 で、実際に作られたディレクトリ名から確かめた (Issue #142)。あわせて次の 2 点も観測した：

- BMP 外の文字 (絵文字など) は `-` 2 つになる (UTF-16 の単位で数える)
- 変換後の名前が長いと、先頭 200 文字に `-` と短い識別子が付いた形に切り詰められる (373 文字のパスで観測)。識別子の求め方は確かめていない

Windows の実機では確かめていない。同じ規則なら `C:\Users\foo\myapp` は `C--Users-foo-myapp` になる。

**この規則でパスを組み立てない。** 公式仕様に無く、変わりうる。hook では入力の `transcript_path` を使う。

### 非可逆性

**マッピングは非可逆 (lossy)。** `<project-dir>` の名前から元の絶対パスを一意に復元できない:

- `-Users-foo-my-app` は `/Users/foo/my-app` にも `/Users/foo/my_app` にも `/Users/foo/my/app` にも復号され得る
- ラウンドトリップが必要なツールは元の `cwd` を別の場所に保存する必要がある — トランスクリプト JSON 自身が `cwd` フィールドを持っているのでそれを使う

### `<session-id>`

Claude Code セッションごとに UUID 形式のファイルが1つ作られる。

Claude Code は、上書きや削除をする代わりに、同じセッションの以前の transcript を別名で残すことがある（[公式の表](https://code.claude.com/docs/en/claude-directory#application-data)、2026-12-29 確認）。

| ファイル名 | rescan での扱い |
|---|---|
| `<session-id>.orphaned-<timestamp>-<suffix>.jsonl` | 読む。`.orphaned-` より前を session ID とし、元のセッションの記録にまとめる (Issue #191) |
| `<session-id>.jsonl.superseded-<timestamp>` | 読まない |

---

## レコードの基本形式

各行が1つの JSON オブジェクト（JSONL 形式）。

```json
{
  "timestamp": "2026-02-28T10:00:00.000Z",
  "message": {
    "role": "user" | "assistant",
    "content": <string または array>
  }
}
```

---

## このプロジェクトが対象とするレコード

### 1. ユーザーの slash コマンド（`UserPromptSubmit`）

ユーザーが `/skill-name` を直接入力したとき、`role: "user"` のレコードに `<command-name>` タグが埋め込まれる。

```json
{
  "timestamp": "2026-02-28T10:00:00.000Z",
  "message": {
    "role": "user",
    "content": "<command-name>/user-story-creation</command-name>\n<command-message>Issue #6</command-message>\n..."
  }
}
```

- `content` は **文字列**
- スキル名は `<command-name>` と `</command-name>` の間に入る
- Claude Code 組み込みコマンド（`/exit`, `/clear`, `/help` など）は除外する（[除外すべき組み込みコマンド](#除外すべき組み込みコマンド)）

### 2. アシスタントによる Skill ツール呼び出し（`PostToolUse(Skill)`）

アシスタントが `Skill` ツールを使ったとき、`role: "assistant"` のレコードの `content` 配列に `tool_use` ブロックが入る。

```json
{
  "timestamp": "2026-02-28T10:05:00.000Z",
  "message": {
    "role": "assistant",
    "content": [
      {
        "type": "tool_use",
        "name": "Skill",
        "input": {
          "skill": "user-story-creation",
          "args": "6"
        }
      }
    ]
  }
}
```

- `content` は **配列**
- `block.name == "Skill"` で判別
- `input.skill` がスキル名、`input.args` がオプション引数

### 3. アシスタントによる Subagent 起動（`PostToolUse(Agent)`）

アシスタントが `Agent` ツール（Subagent）を使ったとき、`tool_use` ブロックのツール名が `"Agent"` になる。
v2.1.63 で `Task` から改名されたので、古い transcript では `"Task"` になる。

```json
{
  "timestamp": "2026-02-28T10:06:00.000Z",
  "message": {
    "role": "assistant",
    "content": [
      {
        "type": "tool_use",
        "name": "Agent",
        "input": {
          "subagent_type": "Explore",
          "description": "Explore controller patterns",
          "prompt": "Explore the existing controller patterns...",
          "run_in_background": false
        }
      }
    ]
  }
}
```

- `block.name` が `"Agent"` か `"Task"` で判別
- `input.subagent_type` がエージェント種別（`Explore`, `Plan`, `general-purpose` など）
- `input.run_in_background` でバックグラウンド実行かどうかがわかる

---

## 除外すべき組み込みコマンド

一覧は `analyzer/builtin_commands.py` の `BUILTIN_COMMANDS` だけに置く。hook の記録（`record_skill.py`）、件数の照合（`verify_session.py`）、rescan が同じものを使う。出典は公式の [Commands](https://code.claude.com/docs/en/commands) と、別名を説明する個別ページ（URL は同ファイルの docstring）。

対象は slash command としての起動だけ。`/init` や `/security-review` は `Skill` ツールからも起動でき、その場合は `skill_tool` として数える。

| 公式一覧での種類 | 扱い |
|---|---|
| 印の無いコマンドとその別名（`/login`, `/cost` など） | 数えない |
| 削除済みのコマンド（`/vim` など） | 数えない。古い版では打てるため |
| **Skill** / **Workflow** の印があるコマンドとその別名（`/code-review`, `/review`, `/deep-research` など） | 数える |
| 印は無いが、説明文から同梱 Skill と分かるもの（`/plugin-authoring`, `/ship:review`, `/ultrareview`） | 数える |

> **既知の制約**: 組み込みと同じ名前のユーザー定義 skill / command（例: `.claude/skills/usage/`）は、ユーザーが `/usage` と打って起動しても数えない。削除済みのコマンド（`/pr-comments` など）と同じ名前も含む。現行版では組み込みと衝突しないが、古い版と区別できないため。`UserPromptExpansion` の `command_source` では区別できる（v2.1.358 で組み込みは `builtin`、project の skill は `projectSettings`）が、`UserPromptSubmit` の payload と transcript のコマンドの行には区別が無く、hook だけが記録すると照合と rescan がずれる。`Skill` ツールからの起動と、`/plugin:usage` のように plugin 名の付く起動は数える。

---

## このプロジェクトでの利用方法

このプロジェクトは `.jsonl` を直接 parse するのではなく、**Claude Code Hooks** を使ってリアルタイムにイベントを収集する方式を採用している。

> Hook 仕様の出典は公式ドキュメント [Claude Code — Hooks](https://code.claude.com/docs/en/hooks) を参照。
> 本ドキュメントは v0.2 時点の実装が依存しているフィールドのみを抜粋している。

### 購読している Hook イベント

| Hook イベント | 収集対象 | スクリプト |
|--------------|---------|-----------|
| `PostToolUse(Skill)` | Skill ツール呼び出し成功 | `hooks/record_skill.py` |
| `PostToolUseFailure(Skill)` | Skill ツール失敗 | `hooks/record_skill.py` |
| `UserPromptSubmit` | ユーザー slash コマンド（通常は先に発火） | `hooks/record_skill.py` |
| `UserPromptExpansion` | ユーザー slash コマンド（submit で拾えない起動も観測） | `hooks/record_skill.py` |
| `PostToolUse(Task\|Agent)` | Subagent 起動成功 | `hooks/record_subagent.py` |
| `PostToolUseFailure(Task\|Agent)` | Subagent の失敗（主に起動時） | `hooks/record_subagent.py` |
| `SubagentStart` | Subagent ライフサイクル開始 | `hooks/record_subagent.py` |
| `SubagentStop` | Subagent ライフサイクル終了 | `hooks/record_subagent.py` |
| `SessionStart` / `SessionEnd` | セッション境界 | `hooks/record_session.py` |
| `PreCompact` / `PostCompact` | コンテキスト圧縮境界 | `hooks/record_session.py` |
| `Notification` | idle / 確認待ち等 | `hooks/record_session.py` |
| `InstructionsLoaded` | CLAUDE.md / `.claude/rules/*.md` / AGENTS.md のロード | `hooks/record_session.py` |
| `Stop` | 停止時の transcript ↔ usage 整合性チェック | `hooks/verify_session.py` |

処理が複数あるイベント（ダッシュボードや archive の起動を含む）は `hooks/run_event.py` だけを登録し、そこから上のスクリプトを順に呼ぶ。

収集されたイベントは `~/.claude/transcript-analyzer/usage.jsonl` に追記される（`USAGE_JSONL` 環境変数で差し替え可）。
過去セッションのトランスクリプトを遡って取り込みたい場合は `scripts/rescan_transcripts.py` を使う。

---

## Hook 入力 JSON の上位スキーマ

Hook スクリプトは標準入力で JSON を受け取る。共通フィールドと、本プロジェクトの実装が依存している付加フィールドを下記にまとめる。
※ 完全な仕様は [公式ドキュメント](https://code.claude.com/docs/en/hooks) を参照。

### 共通フィールド（全イベント）

| フィールド | 型 | 説明 |
|-----------|----|------|
| `hook_event_name` | string | `PostToolUse` / `SubagentStart` / `SessionStart` 等のイベント名 |
| `session_id` | string | セッション UUID |
| `cwd` | string | hook 発火時の作業ディレクトリの絶対パス。セッション中に変わりうる |
| `transcript_path` | string | 当該セッションの `.jsonl` への絶対パス。非同期に書かれるので、hook の時点で最新の内容が無いことがある |
| `prompt_id` | string | 処理中のユーザー prompt の UUID。最初のユーザー入力までは無い。古い Claude Code の payload にも無い |

### `PostToolUse` 固有フィールド

| フィールド | 型 | 説明 |
|-----------|----|------|
| `tool_name` | string | `Skill` / `Task` / `Agent` 等 |
| `tool_input` | object | ツールに渡された入力（`{"skill": "...", "args": "..."}` など） |
| `tool_response` | object | ツールの戻り値。`{"success": bool, ...}` を含む。Agent の形は下記 |
| `tool_use_id` | string | `toolu_...` 形式の ID。同一呼び出しを横串で結ぶ |
| `duration_ms` | number | ツール実行時間（ミリ秒） |
| `permission_mode` | string | `acceptEdits` / `bypassPermissions` / `default` / `plan` 等 |

**Agent tool の `tool_response`** (公式仕様と v2.1.358 の実 payload で確認)：

| フィールド | 説明 |
|-----------|------|
| `status` | 同期実行は `completed`、非同期起動は `async_launched` |
| `agentId` | 起動された subagent の ID。SubagentStart / SubagentStop の `agent_id` と同じ値 |
| `totalDurationMs` | 実行時間。`completed` のときだけある |

非同期起動の PostToolUse は起動直後に届くので、`duration_ms` は起動処理の時間 (数 ms) になる。
入れ子の起動では、payload 直下の `agent_id` は起動した側 (親) の ID になる。
transcript では同じ内容が `toolUseResult` に入る。

### `PostToolUseFailure` 固有フィールド

`PostToolUse` と同じフィールドに加え：

| フィールド | 型 | 説明 |
|-----------|----|------|
| `error` | string | エラーメッセージ |
| `is_interrupt` | bool | ユーザー介入による中断か |

`tool_response` は来ないため、本プロジェクトでは `success: false` を強制セットする。

### `UserPromptSubmit` / `UserPromptExpansion`

`UserPromptSubmit` は生 prompt を含み、本プロジェクトは `<command-name>` タグおよび先頭 `/<token>` を抽出する。
タグが無い場合、`/Users/foo/bar.txt` のように 2 つ目の `/` を含む token は、パスとみなして記録しない。
`UserPromptExpansion` は slash コマンド展開時に発火し、より構造化された情報を持つ：

| フィールド | 型 | 説明 |
|-----------|----|------|
| `expansion_type` | string | `slash_command` のみ採用 |
| `command_name` | string | スキル名（`/` プレフィクスは付かないことがある） |

1 回の起動で両方とも発火し、順序は Claude Code の版によって変わる（v2.1.358 の実測では submit が先）。
`record_skill.py` は `source: "expansion" | "submit"` と、payload にあれば `prompt_id` を付与し、先に来た hook が `user_slash_command` を記録する。後から来た hook は、次をすべて満たす記録があれば、代わりに**件数に数えない** `slash_command_pair` を追記する：

1. `session_id` が同じで、`source` が**反対側**（同じ hook 同士は連打なので、それぞれ記録する。`source` の無い旧記録は expansion とみなす）
2. コマンド名が対応する。`/name` と打つと expansion 側だけ `/plugin:name` に解決されることがあるため、この組も一致とみなす
3. 双方に `prompt_id` があれば、その値が一致する。どちらかに無ければ、`timestamp` の差が 5 秒以内。`prompt_id` が一致していて、名前の対応する記録が無ければ、2 を満たさなくてもよい（同梱 Skill の別名。`/review` と打つと expansion の `command_name` は `code-review` になる）
4. まだ他の hook と対応付けられていない（1 件の記録が打ち消す相手は 1 件だけ。`/a /a` や `/a /plugin:a` は 2 件になる）

`prompt_id` は仕様上「処理中のユーザー prompt の識別子」とだけ書かれ、両イベントで同値になるとは明記されていない。v2.1.358 の対話モードと headless の両方で同値になることを実測した。
対話モードで `/a /b` と続けて打つと、1 つの `prompt_id` に対して submit が 1 回、expansion がコマンドごとに発火する。submit が打ち消すのは 1 件だけで、名前の対応する expansion を優先する。

両 hook は別プロセスで動くので、確認と追記は `analyzer/hot_append.py` の `append_derived_event` が 1 つの排他 lock の中で行う。

**解決後の名前**: submit が先に記録した `skill` は入力されたままの名前（`/name`）で、追記のみのログでは書き換えられない。`slash_command_pair` が解決後の名前（`/plugin:name`、別名なら `/code-review`）を持ち、`analyzer/slash_command.py` の `resolve_slash_commands` が読み替える。dashboard と reports は event の読み込み時に必ずこれを通す。`usage.jsonl` を直接読む新しい読み手も同じ関数を通すこと。

> **既知の制約**: `prompt_id` が無い環境では、別名の起動は 2 件になる。また、submit だけが発火した起動と expansion だけが発火した同名の起動が 5 秒以内に続くと、1 回の起動とみなして 1 件少なく数える。
>
> **設計時の判断ルール**: write-time dedup を入れる前に「downstream の任意の count metric が 5% skip されたら何が壊れるか」を必ず先に問う。「count metric が壊れる」が答えなら write-time dedup を採用せず record + mark に倒す。schema 変更は rescan_transcripts / dashboard / exporter まで波及するため、**現 PR で fix せず次バージョンスコープに defer する**判断も併せて取る（後からの schema 変更コストの方が、確定的な undercount 1 ケースより高い）。

### `SubagentStart` / `SubagentStop`

| フィールド | 型 | 説明 |
|-----------|----|------|
| `agent_type` | string | サブエージェント種別 |
| `agent_id` | string | サブエージェント ID。再開 (resume) されると同じ ID で再び発火する |
| `agent_transcript_path` | string | per-subagent transcript のパス（Stop 時のみ） |

`duration_ms` / `success` は含まれない。組み込みの `web-fetch` は、managed settings 以外の hook には
両イベントとも発火しない（PostToolUse(Agent) は届く）。

> **設計メモ — 観測点の役割分担**
> `PostToolUse(Task\|Agent)` を **正規観測点** として `event_type: subagent_start` で記録する（count 集計の主ソース）。
> `SubagentStart` hook 由来は補助観測として `event_type: subagent_lifecycle_start` で別個に記録する。
> 集計側 (`analyzer.subagent`) は、同じ agent ID の両ソースを時間差に関係なく 1 件にまとめ、再開された agent は実行ごとに 1 件と数える。
> agent ID の無い旧 event は、`(session_id, subagent_type)` バケット内で
> 両ソースを timestamp 順マージし `INVOCATION_MERGE_WINDOW_SECONDS` (1 秒) 以内なら同一 invocation の重複扱い、
> それ以上離れていれば別 invocation として count する。これにより：
> - 両 hook 並列発火 → 1 invocation（重複統合）
> - PostToolUse 不在で lifecycle のみ → lifecycle 件数だけ invocation
> - 起動失敗 (start) と独立した lifecycle → 別 invocation として両方カウント
>
> ヘッドラインメトリクス (`total_events` / `daily_trend` / `project_breakdown`) も
> `analyzer.subagent.usage_invocation_events()` 経由で同じ invocation 同定を使い、
> 各 invocation の代表イベント (start を優先、無ければ lifecycle) 1 件だけを反映する。
> これで lifecycle-only invocation も headline に現れ、`subagent_ranking` と数字が必ず一致する。
> 詳細は `CLAUDE.md` の同名セクションを参照。
>
> **設計教訓 — frozenset(event_types) フィルタは dedup を担えない**:
> 過去に `subagent_ranking` と `total_events` で件数が食い違った（PR #12 codex review round 9-10 P2）。原因は前者が `aggregate_subagent_metrics` の invocation 同定経由、後者が `frozenset(event_types) ⊂ {whitelist}` の生イベントフィルタ経由で、後者に dedup 知識が無かった。`frozenset(event_types)` フィルタは **「include / exclude」しか表現できず dedup semantics を持てない** — 同じイベントログから 2 つ以上の view を出していて片方が dedup する場合、もう一方も同じ helper を経由させなければ silent な UI inconsistency が出る。
>
> **DRY 圧の発生源**: `aggregate_*_metrics()` がドメインに既にあるなら、ヘッドライン / total 系のメトリクスは **必ずそれ経由** で計算する。convention で揃える、ではなく shared helper を passing through することで構造的に揃える。
>
> **回帰防止テスト**: 同一 fixture に対して `headline_count == ranking_count` を assert する **cross-aggregator invariant test** を、dual-hook の各 flake モード（start-only / lifecycle-only / both-merged-within-1s / both-disjoint）について書く。per-aggregator の単体テストは pass しても cross が壊れているケースを catch する形。

### `SessionStart` / `SessionEnd`

| フィールド | 型 | 説明 |
|-----------|----|------|
| `source` | string | `SessionStart` の開始方法。`startup` / `resume` / `clear` / `compact` / `fork` |
| `model` | string | 使用モデル ID |
| `agent_type` | string | `claude --agent <name>` で起動したときの agent 名（`SessionStart`） |
| `reason` | string | `SessionEnd` の終了理由。`clear` / `resume` / `logout` / `prompt_input_exit` / `other` |

> `resume` / `compact` の `SessionStart` は元の `session_id` のまま発火する。session 数を行数で数えないこと
> (`docs/spec/usage-jsonl-events.md` の「`session_start` 注意」を参照)。

### `PreCompact` / `PostCompact`

| フィールド | 型 | 説明 |
|-----------|----|------|
| `trigger` | string | `auto` / `manual` 等 |

### `Notification`

| フィールド | 型 | 説明 |
|-----------|----|------|
| `notification_type` | string | `permission_prompt` / `idle_prompt` / `auth_success` 等。全種類は [公式の表](https://code.claude.com/docs/en/hooks#notification) を参照 |

> 件数は dashboard / summary に出さない。period 内の活動の有無 (`session_stats`) の判定には使う。
>
> `permission_prompt` は、承認依頼に約 6 秒答えないと発火する。すぐ答えた依頼は記録に残らない。

### `InstructionsLoaded`

| フィールド | 型 | 説明 |
|-----------|----|------|
| `file_path` | string | ロードされたファイル |
| `memory_type` | string | `User` / `Project` / `Local` / `Managed` |
| `load_reason` | string | `session_start` / `nested_traversal` / `path_glob_match` / `include` / `compact` |
| `globs` / `trigger_file_path` / `parent_file_path` | any | オプションのコンテキスト情報 |

> v2.1.346 から、Claude が `AGENTS.md` を直接読んだときにも発火する。

---

## Archive 互換性のための schema 進化規約 (Issue #30)

`scripts/archive_usage.py` は 180 日超の event を月単位 `.jsonl.gz` に gzip
圧縮して `~/.claude/transcript-analyzer/archive/YYYY-MM.jsonl.gz` に移す。
archive は **immutable** (一度書いた内容は追記される際に新フォーマット表現で
上書きされない) として扱われるため、event schema が時間方向に進化しても
古い archive を読めるよう、以下の規約を守る:

- ✅ **新フィールド追加 OK** — reader は `dict.get(key, default)` で欠損吸収する
- ✅ **値域追加 OK** — 例: `notification_type` に新しい種類が増える。
  同じ意味の新旧の値を集計するときは、reader 側で両方を受け付ける
- ❌ **フィールド rename / 削除は archive 互換性を壊す** — どうしても必要なら
  旧名も permanent に reader 側でケアする (新旧両方を読み続ける)
- ❌ **同名フィールドの意味変更は archive 互換性を壊す** — 同上

### 構造的 fingerprint と secondary_key dispatch

archive job は同じ event の重複登録を避けるため、以下の三段 fingerprint で
dedup する。fingerprint 衝突時は **既存 archive 側を採用** (immutability)
することで、schema 進化後の新フォーマット表現で古い archive を上書きしない。

| Tier | 適用条件 | Fingerprint key |
|------|---------|----------------|
| 1 | `tool_use_id` がある event 系 | `("t1", event_type, session_id, timestamp, tool_use_id)` |
| 2 | event_type が dispatch table にある (下記) | `("t2", event_type, session_id, timestamp, *secondary_values)` |
| 3 | tier 1/2 のいずれにも該当しない | `("t3", sha1(json.dumps(event, sort_keys=True)))` |

#### Tier 2 の secondary_key dispatch

| event_type | secondary key |
|-----------|---------------|
| `notification` | `notification_type` |
| `session_start` | `source`, `model` |
| `session_end` | `reason` |
| `compact_start` / `compact_end` | `trigger` |
| `instructions_loaded` | `file_path` |
| `subagent_lifecycle_start` | `subagent_type` |
| `subagent_stop` | `subagent_id` |
| `user_slash_command` | `skill`, `source` (旧 schema 欠落時は `"expansion"` で吸収) |
| `slash_command_pair` | `recorded_skill` |
| `skill_tool` | `skill` (tier 1 が tool_use_id 欠落時の fallback) |
| `subagent_start` | `subagent_type` (tier 1 が tool_use_id 欠落時の fallback) |

新しい event_type を追加する際は **dispatch table に追記**することで
tier 3 sha1 fallback の常時計算コストを避けられる。dispatch table は
`analyzer/archive/usage.py:_TIER2_DISPATCH` に集約。

### `scripts/rescan_transcripts.py` との運用注意

```bash
# デフォルト: まだ記録の無い event だけを追記する
python3 scripts/rescan_transcripts.py

# usage.jsonl を捨てて作り直す (Claude Code の session をすべて閉じてから実行する)
python3 scripts/rescan_transcripts.py --overwrite

# どちらも --dry-run を付けると、実際に書く件数だけを表示する
python3 scripts/rescan_transcripts.py --dry-run
```

デフォルトの追記は、何度実行しても、live hook の記録や archive に移った分と重なっても、件数が増えない (Issue #150)。対応付けの規則 (`analyzer/rescan/unrecorded.py`):

| event | 対応付ける ID | transcript での場所 |
|---|---|---|
| `skill_tool` / `subagent_start` | `tool_use_id` | `tool_use` block の `id` |
| `user_slash_command` | `prompt_id` | `turnPromptId`、無ければ `promptId` |
| `assistant_usage` | `message_id` | `message.id` |
| `session_start` | `session_id` | ファイル名（`.orphaned-` 以降を除く） |

- 件数は 1 対 1 で突き合わせる。同じ skill の連続実行や、1 つの `prompt_id` で 2 回起動する `/a /a` はそれぞれ残る。
- **ID の無い旧 event** は、同じ `session_id` の同じ名前と 1 件ずつ対応付ける。時刻は使わない。旧 event が二重に記録されている session では、記録漏れを足し損ねることがある (増やさない側に倒している)。
- **fork で写された履歴**は、fork 元の session の記録として 1 回だけ数える。写された行は `uuid` / `timestamp` / `tool_use` の `id` / `message.id` / `turnPromptId` が元のままで、`sessionId` と `promptId` だけが fork 先の値になる (v2.1.358 で確認)。
- **結果の行 (`tool_result`) が無い `tool_use`** は取り込まない。実行中の tool は完了後に live hook が記録するため、先に取り込むと 2 件になる。`PostToolUse` は `tool_result` の行が書かれる前に発火する (v2.1.358 で確認)。
- 既存の記録の読み取りは lock の外で行い、排他 lock の中では増えた分の確認と追記だけを行う。追記が途中で失敗したら、元の size に戻す。
- **読めない archive** があれば、何も書かずに中止する (exit 1)。archive 済みの分が分からないまま追記すると、その月が重複するため。

> **既知の制約**: fork 元の transcript が消えていると、次の場合に、写された起動が fork 先の起動として増える。
>
> - 写された slash コマンドの行に `turnPromptId` が無い (`/a /b` の先頭の行など)
> - 元の記録が ID の無い旧 event。session と名前で対応付けるので、`session_id` の変わった写しとは一致しない

`--overwrite` は、読めない transcript があるか、書く event が 1 件も無ければ (`--transcripts-dir` の打ち間違いなど)、`usage.jsonl` を変えずに中止する (exit 1)。読めなかった path は stderr に出す。

作り直す場合は、次の記録を失う。排他 lock で防げるのは、live hook の書き込みや archive job と混ざることだけ:

- transcript から作れない記録 (`notification` / `session_end` / `compact_*` / `instructions_loaded` / 所要時間や成否など) の全部
- subagent の中からの skill / subagent の起動の全部。rescan は `subagents/` を起動として読まないため、デフォルトの追記を実行しても戻らない
- transcript が残っていない過去の記録の全部 (archive 済みの分は archive に残る)
- transcript を読み始めてから `usage.jsonl` を差し替えるまでに live hook が書いた記録。このうち rescan が読む分は、続けてデフォルトの追記を実行すれば戻る

**rescan 直後に手動で `/usage-archive` を実行すると hot tier がすぐ整理される**
が、自動連動は意図的にしていない (rescan は手動運用ツールという位置付け)。

