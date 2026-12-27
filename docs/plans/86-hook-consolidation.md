# Issue #86 — Hook 登録を 1 イベント 1 コマンドにまとめる

## 目的と範囲

`hooks/hooks.json` を 13 イベント・22 コマンドから **13 イベント・13 コマンド** にする。記録内容、ダッシュボードの自動復帰、URL 通知は変えない。

対象外: 記録する event の追加・削除、既存 handler の判定条件、`usage.jsonl` の schema、`commands/*.md`。

## 調査結果 (2026-12-27)

試作の dispatcher を、実データのコピーで現行の Hook と比較した。記録・アラート・stdout は、Hook の実行時刻を除いて一致した。

| イベント | 現行 (並列) | 統合後 |
|---|---:|---:|
| `PostToolUse` (`Read`) | 209ms | 175ms |
| `SessionEnd` (約 10MB の transcript) | 300ms | 289ms |
| `Stop` (約 10MB の transcript) | 311ms | 407ms |

中央値、macOS、各 7 回。`Stop` は照合と使用量の取り込みが直列になる分だけ遅くなる。

Hook の仕様 (https://code.claude.com/docs/en/hooks):

- 同じイベントの Hook は並列に動く。
- 英数字と `|` だけの matcher は完全一致の列挙。`PostToolUseFailure` も tool 名で絞れる。
- `SessionEnd` の既定の制限時間は 1.5 秒。plugin 側の `timeout` では延びない。
- stdout が有効な JSON object なら、exit 1 でも成功として扱われる。出力が無い exit 1 は、処理を妨げない error として表示される。

## 設計

### D1. 複数の処理を持つ 7 イベントだけを `hooks/run_event.py` に向ける

| イベント | 実行順 |
|---|---|
| `PostToolUse` | `record_skill` → `record_subagent` → `launch_dashboard` |
| `PostToolUseFailure` (matcher `Skill\|Task\|Agent`) | `record_skill` → `record_subagent` |
| `UserPromptSubmit` / `UserPromptExpansion` | `record_skill` → `launch_dashboard` |
| `SessionStart` | `record_session` → `launch_dashboard` → `launch_archive` |
| `SessionEnd` | `record_session` → `record_assistant_usage` |
| `Stop` | `verify_session` → `record_assistant_usage` |

残りの 6 イベント (`SubagentStart` / `SubagentStop` / `PreCompact` / `PostCompact` / `Notification` / `InstructionsLoaded`) は既に 1 コマンドなので変えない。

- **記録を先にする。** ダッシュボードが応答しないと、起動判定に最大約 700ms かかる。`SessionEnd` は制限時間が短いので、軽い `session_end` の記録を先に済ませる。
- tool 名の判定は既存の handler に任せ、dispatcher には持たせない。
- `PostToolUseFailure` は現行どおり記録だけを行い、ダッシュボードは起動しない。

### D2. 各 script に、読み取り済みの payload を受け取る入口を作る

stdin は 1 度しか読めないので、`main()` を「stdin を読む」と「処理する」に分ける。

| script | 入口 | 内容 |
|---|---|---|
| `record_skill` / `record_subagent` / `record_session` | `handle(data)` | 現在の `main()` のイベント名による分岐 |
| `verify_session` | `handle(data)` | 必須 field の確認と `handle_stop` の呼び出し |
| `record_assistant_usage` | `handle(data)` | `handle_stop` を呼び、例外は現行どおり黙って捨てる。`sys.exit(0)` でなく `return` にする (`SystemExit` は dispatcher の `except Exception` を抜け、前の処理の失敗も消す) |
| `launch_dashboard` | `handle(data)` | イベント名の検証と debug log の後、起動判定 |
| `launch_archive` | `handle(data)` | payload は使わず、現在の `main()` と同じ処理 |

`main()` は残し、同じ処理を呼ぶ。`launch_dashboard.py` は `scripts/restart_dashboard.py` と手動起動が、他は既存の subprocess テストが使う。`launch_dashboard.main()` の「先頭 4KB だけ読む」経路も、直接起動用に変えない。

### D3. dispatcher

```python
STEPS = {
    "PostToolUse": ("record_skill", "record_subagent", "launch_dashboard"),
    ...
}

def _run_step(name: str, data: dict) -> bool:
    try:
        importlib.import_module(name).handle(data)
        return True
    except Exception:
        traceback.print_exc()
        return False
```

- import も `try` の中で行う。1 つの script が壊れていても、残りを動かすため。
- `from hooks import ...` は使わない。`hooks/` は `__init__.py` の無い namespace package で、利用者の環境に同名の package があるとそちらが優先される。代わりに `hooks/` を明示的に `sys.path` へ加え、module 名だけで import する。Python が自動で加える分には頼らない (`PYTHONSAFEPATH` があると加わらない)。
- stdin は `json.loads(sys.stdin.buffer.read())` で bytes のまま読む。文字列で読むと、Windows の既定の文字コードで日本語の payload が `UnicodeDecodeError` になりうる。今は記録だけが失敗するが、読み取りを共有すると全処理が止まる。今そこで失敗・文字化けする payload は、正しく記録されるようになる。
- 不正な JSON (復号できない bytes を含む)、object でない JSON、未知のイベントは、何もせず exit 0。

### D4. 失敗した処理があれば、残りを実行してから exit 1 で終える

現行の `record_*.py` は例外で exit 1 になり、Claude Code に Hook の失敗として出る。exit 0 にすると記録の失敗に気付けなくなる。exit 2 は prompt や停止を妨げるので使わない。

制約: 同じ回に URL 通知も出すと、stdout の JSON が優先されて成功扱いになり、記録の失敗は表示されない。ダッシュボード稼働中の `SessionStart` は毎回これに当たる。失敗が続いていれば、次に記録だけを行うイベントで表示されるので許容する。

## 採らない案

- **全 13 イベントを dispatcher に向ける**: 6 イベントは得るものが無く、差分だけ増える。
- **`Stop` を並列に保つ (thread / `async: true`)**: 約 0.1 秒のために複雑になる。`async` は `-p` の終了時に打ち切られ、使用量を取りこぼす。
- **`PostToolUse` にも matcher を付ける**: `Read` や `Bash` の成功後にダッシュボードが復帰しなくなる。

## 手順

base は `v0.9.0`、branch は `feature/86-hook-consolidation`。PR #185 (#184) が CLAUDE.md と docs を変更しているので、merge 後に切る。各段階は Red → Green → commit。

### 1. payload を受け取る入口を作る (`refactor(hooks)`)

- Red: 7 script それぞれについて、`handle(data)` が stdin を読まずに処理することを確認する。`launch_dashboard` は 4 イベントの通知条件 (`_spawn_server` を差し替え、起動時の URL も確認) と debug log、`record_assistant_usage` は例外を外に出さないことも見る。
- Green: D2 の分割。既存テストは変更せずに通ること。

### 2. dispatcher を追加する (`feat(hooks)`)

`tests/test_run_event.py` を追加する。`run_event.py` を subprocess で起動し、保存先は環境変数で tmp に向ける。ダッシュボードは、`server.json` に生きた pid と test server の URL を書いて、起動させない。archive は、`ARCHIVE_STATE_FILE` の `last_archived_month` を当月にして起動させない (起動すると test の `usage.jsonl` を lock し、test の後まで残る)。

- **現行との一致**: 7 イベントの payload ごとに、個別 script を順に動かした結果と dispatcher の結果を比べる (`usage.jsonl` / `health_alerts.jsonl` / stdout。Hook の実行時刻は除く)。`PostToolUse` は `Skill` / `Task` / `Agent` / `Read`、失敗側は `Skill` / `Task` / `Agent`。空同士の一致で通らないよう、期待件数も確認する。
- **スラッシュコマンド**: submit と expansion を続けて送る。両方の順序で、個別 script と同じ記録になる。
- **復帰**: ダッシュボードが無い状態で `PostToolUse(Read)` を送ると、`server.json` が現れる (最大 30 秒待つ。既存の結合テストと同じく Windows では skip)。起動した server は test が止める。URL は 250ms 以内に起動しないと出ず不安定なので、ここでは見ない。
- **失敗の分離**: `usage.jsonl` を directory にして `SessionStart` を送ると、記録は失敗するが URL は出て、exit 1、stderr に原因が出る。`hooks/` と `analyzer/` を tmp に写して `record_skill.py` を構文エラーにし、`PostToolUse(Agent)` を送ると、subagent は記録される。
- **文字コード**: `PYTHONIOENCODING=ascii` で、日本語を含む UTF-8 の bytes (`ensure_ascii=False`) を送っても、正しく記録されて exit 0。
- **`PYTHONSAFEPATH=1`** (Python 3.11 以上) でも記録される。
- **不正な入力**: 不正な JSON / 配列 / 未知のイベントは exit 0 で出力なし。

### 3. `hooks.json` を切り替える (`feat(hooks)`)

- Red:
  - 13 イベントすべてで、コマンドがちょうど 1 つ。
  - 7 イベントは `run_event.py` を、残りは現行の script を指す。登録先の file が存在する。
  - `PostToolUse` に matcher が無い。
  - `PostToolUseFailure` の matcher が、`Skill` と `record_subagent._SUBAGENT_TOOL_NAMES` に一致する。
- script 名を `hooks.json` から探す既存の 9 ケース (`test_plugin_structure.py` 5、`test_launch_dashboard.py` 4) は、`run_event.STEPS` を見る形に直す。登録漏れを防ぐ意図は残す。`test_record_subagent_referenced` だけは `SubagentStart` / `SubagentStop` の登録で通り続けるが、`PostToolUse` を見なくなるので同じく直す。
- `test_hooks_python_resolution.py` の `_HOOK_SCRIPTS` に `run_event.py` を足す。
- Green: `hooks.json` の変更。

### 4. 文書を合わせる (`docs`)

- `CLAUDE.md` のデータの流れ
- `docs/spec/dashboard-runtime.md` / `docs/spec/archive-runtime.md` の起動経路
- `docs/reference/cross-platform.md` の launcher の件数 (`hooks.json` は 20 と書かれているが実際は 22。変更後の 13 にし、合計 2 か所と「28+ 箇所」も数え直す)
- `docs/walkthrough/data-flow.md` の file 一覧
- 他は `grep -rnE 'launch_(dashboard|archive)|record_(skill|subagent|session|assistant_usage)|verify_session' README.md AGENTS.md docs` で確認する。`docs/plans/` と `docs/spec/legacy/` は当時の記録なので変えない。

## 確認

1. `python3 -m pytest tests/` と ruff。CI の Ubuntu / Windows。
2. 実データのコピーで現行と比較する。`PostToolUse` は現行の中央値以下、`Stop` の増加は約 10MB の transcript で 150ms 以内、`SessionEnd` は最大値でも 1 秒未満。超えたら merge せずに報告する。計測 script は commit しない。
3. `try-plugin-branch` skill で実際の Claude Code に入れ、次を見る。
   - Skill の成功、Subagent の成功と失敗、スラッシュコマンド、`/clear` が、それぞれ 1 回だけ記録される。
   - ダッシュボードを止めて `Read` を実行すると復帰し、URL が出る。
   - Hook の error が出ない。
   - 記録だけを失敗させると、`PostToolUse` では error が表示される (D4 の前提)。

## リスク

| リスク | 対応 |
|---|---|
| 1 プロセスなので、強制終了や時間切れで残りの処理も止まる | 記録を先に置く。`SessionEnd` の実行時間を確認する |
| `SessionEnd` で時間切れになり、使用量を取りこぼす | 現行にもあるリスク。実測は約 0.3 秒で、制限の 1.5 秒に余裕がある |
| archive 中の lock 待ちで、ダッシュボードの起動が遅れる | 待つのは archive の実行中だけ。記録を失わないことを優先する |
| 新しい tool 名が matcher から漏れ、失敗が記録されない | matcher と handler の tool 名の一致をテストで固定する |

戻すときは手順 3 の commit を revert する。個別 script の `main()` は残るので、`hooks.json` だけで元に戻る。
