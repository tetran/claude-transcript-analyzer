#!/usr/bin/env python3
"""hooks/run_event.py — 複数の処理を持つイベントを 1 プロセスで順に動かす (Issue #86)

Claude Code Hook として stdin から JSON を受け取り、イベントごとの処理を
`handle(data)` で呼ぶ。どの tool や prompt を対象にするかは、各 script が判断する。

終了コード:
- 0: 全処理が成功、または対象外の入力
- 1: 失敗した処理がある (残りの処理は実行済み)。Claude Code に hook の失敗として表示される
"""
import importlib
import json
import sys
import traceback
from pathlib import Path

# `from hooks import ...` にしない: hooks/ は __init__.py の無い namespace package なので、
# 利用者の環境に同名の package があるとそちらが優先される。
# Python が script の場所を自動で加えるのにも頼らない: PYTHONSAFEPATH があると加わらない。
sys.path.insert(0, str(Path(__file__).resolve().parent))

# 記録を先に置く: ダッシュボードの起動判定は最大約 700ms かかり、SessionEnd は制限時間が短い。
STEPS = {
    "PostToolUse": ("record_skill", "record_subagent", "launch_dashboard"),
    "PostToolUseFailure": ("record_skill", "record_subagent"),
    "UserPromptSubmit": ("record_skill", "launch_dashboard"),
    "UserPromptExpansion": ("record_skill", "launch_dashboard"),
    "SessionStart": ("record_session", "launch_dashboard", "launch_archive"),
    "SessionEnd": ("record_session", "record_assistant_usage"),
    "Stop": ("verify_session", "record_assistant_usage"),
}


def _parse_payload(raw: bytes) -> dict:
    """object でない JSON と、復号できない bytes を含む不正な JSON は空の payload とみなす。"""
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _steps_for(data: dict) -> tuple[str, ...]:
    event_name = data.get("hook_event_name")
    return STEPS.get(event_name, ()) if isinstance(event_name, str) else ()


def _run_step(name: str, data: dict) -> bool:
    try:
        # import も try の中で行う: 1 つの script が壊れていても、残りを動かすため
        importlib.import_module(name).handle(data)
        return True
    except Exception:  # pylint: disable=broad-except
        traceback.print_exc()
        return False


def main() -> int:
    # 文字列で読まない: Windows の既定の文字コードでは、日本語の payload を復号できないことがある
    data = _parse_payload(sys.stdin.buffer.read())
    succeeded = [_run_step(name, data) for name in _steps_for(data)]
    # 2 は使わない: prompt や停止を妨げる
    return 0 if all(succeeded) else 1


if __name__ == "__main__":
    sys.exit(main())
