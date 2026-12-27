#!/usr/bin/env python3
"""hooks/record_assistant_usage.py — Stop / SessionEnd hook の薄い起動口。

token / model 観測のコアロジックは analyzer/rescan/assistant_usage.py に
集約されており、この leaf は stdin を読んで handle_stop に dispatch するだけ。

silent contract: hook をブロックしないため、parse error / IO error は
全て silent skip (= sys.exit(0))。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from analyzer.rescan.assistant_usage import handle_stop  # noqa: E402


def handle(payload: dict) -> None:
    try:
        handle_stop(payload)
    except Exception:
        # sys.exit(0) にしない: SystemExit は run_event.py の except Exception を抜け、
        # 同じプロセスで先に動いた処理の失敗まで exit 0 で消す
        return


def main() -> None:
    try:
        payload = json.loads(sys.stdin.read())
    except (json.JSONDecodeError, ValueError):
        sys.exit(0)
    handle(payload)


if __name__ == "__main__":
    main()
