"""scripts/rescan_transcripts.py — 過去トランスクリプト遡及スキャンの CLI 起動口。

~/.claude/projects/ 以下の過去のトランスクリプト（.jsonl）を遡って解析し、
まだ記録の無い分を usage.jsonl に追記する（--overwrite なら一から作り直す）スクリプト。

コアロジックは analyzer/rescan/transcripts.py に集約されており、この leaf は
argparse と main() だけを持つ薄い起動口。
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from analyzer.rescan.transcripts import (  # noqa: E402
    DATA_FILE,
    RescanAborted,
    UnreadableFiles,
    overwrite_events,
    scan_all,
    select_for_append,
    select_for_overwrite,
    write_events_with_dedup,
)


def main() -> None:
    default_transcripts_dir = Path.home() / ".claude" / "projects"

    parser = argparse.ArgumentParser(
        description="Rescan past Claude Code transcripts and rebuild usage.jsonl"
    )
    parser.add_argument(
        "--append",
        action="store_true",
        help="(deprecated since v0.8.0: now the default behavior)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help=(
            "Discard usage.jsonl and rebuild it from transcripts. Loses records that transcripts "
            "do not have, skills and subagents launched inside subagents, and records written "
            "while scanning; close Claude Code sessions first. Refuses to run if a transcript "
            "cannot be read or there is nothing to write"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show how many events would be written, without writing",
    )
    parser.add_argument(
        "--transcripts-dir",
        type=Path,
        default=default_transcripts_dir,
        help=(
            "Directory to scan for transcripts "
            "(default: ~/.claude/projects on POSIX, "
            "%%USERPROFILE%%\\.claude\\projects on Windows)"
        ),
    )
    args = parser.parse_args()

    unreadable = UnreadableFiles()
    events = scan_all(args.transcripts_dir, unreadable)

    try:
        if args.dry_run:
            selected = (
                select_for_overwrite(events, DATA_FILE, unreadable.paths) if args.overwrite
                else select_for_append(events, DATA_FILE)
            )
            print(f"Would write {len(selected)} of {len(events)} events (dry-run, not writing)")
            return
        written = (
            overwrite_events(events, DATA_FILE, unreadable.paths) if args.overwrite
            else write_events_with_dedup(events, DATA_FILE)
        )
    except RescanAborted as e:
        sys.exit(f"ERROR: {e}. Nothing was written to {DATA_FILE}")
    print(f"Wrote {written} of {len(events)} events to {DATA_FILE}")


if __name__ == "__main__":
    main()
