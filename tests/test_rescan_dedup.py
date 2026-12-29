"""tests/test_rescan_dedup.py — rescan を繰り返しても、live hook と重なっても、件数が増えないことのテスト (Issue #150)"""
import gzip
import json
import os
import subprocess
import sys
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone
from itertools import count
from pathlib import Path

import pytest

from analyzer.platform import lock
from analyzer.rescan import transcripts
from analyzer.rescan.transcripts import scan_all, write_events_with_dedup
from hooks import record_skill, record_subagent

_CWD = "/p/proj"
_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "rescan_transcripts.py"


@pytest.fixture(autouse=True)
def usage_file(tmp_path, monkeypatch):
    path = tmp_path / "data" / "usage.jsonl"
    monkeypatch.setenv("USAGE_JSONL", str(path))
    monkeypatch.setenv("HEALTH_ALERTS_JSONL", str(tmp_path / "data" / "alerts.jsonl"))
    for name in ("USAGE_JSONL_LOCK", "ARCHIVE_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(record_skill, "DATA_FILE", path)
    monkeypatch.setattr(record_subagent, "DATA_FILE", path)
    return path


@pytest.fixture(autouse=True)
def advancing_clock(monkeypatch):
    """slash コマンドの記録時刻を、呼び出しごとに 1 ms 進める。

    実際の時計に任せないのは、Windows では粒度が粗く、続けて呼んだ 2 回の起動が同じ時刻になりうるため。
    対応付けは時刻で元の記録を指すので、同じ時刻の起動は区別できない。
    """
    start = datetime.now(timezone.utc)
    ticks = count()
    monkeypatch.setattr(
        record_skill, "_now_iso", lambda: (start + timedelta(milliseconds=next(ticks))).isoformat()
    )


@pytest.fixture
def projects(tmp_path):
    return tmp_path / "projects"


# ---- transcript の行 ----

def _row(row_type: str, uuid: str, second: int, session: str = "s1", **fields) -> dict:
    return {
        "type": row_type, "uuid": uuid, "sessionId": session, "cwd": _CWD,
        "timestamp": f"2026-12-01T10:00:{second:02d}.000Z", **fields,
    }


def _slash_row(command: str, prompt_id: str | None, uuid: str, second: int = 0, *,
               turn_prompt_id: str | None = None, session: str = "s1") -> dict:
    ids = {"promptId": prompt_id, "turnPromptId": turn_prompt_id or prompt_id} if prompt_id else {}
    content = f"<command-message>x</command-message>\n<command-name>{command}</command-name>"
    return _row("user", uuid, second, session, message={"role": "user", "content": content}, **ids)


def _tool_row(name: str, tool_input: dict, tool_use_id: str, uuid: str, second: int = 0, *,
              session: str = "s1") -> dict:
    block = {"type": "tool_use", "name": name, "id": tool_use_id, "input": tool_input}
    return _row("assistant", uuid, second, session, message={"role": "assistant", "content": [block]})


def _skill_row(skill: str, tool_use_id: str, uuid: str, second: int = 0, **kw) -> dict:
    return _tool_row("Skill", {"skill": skill}, tool_use_id, uuid, second, **kw)


def _agent_row(agent_type: str, tool_use_id: str, uuid: str, second: int = 0, **kw) -> dict:
    return _tool_row("Agent", {"subagent_type": agent_type}, tool_use_id, uuid, second, **kw)


def _result_row(tool_use_id: str, uuid: str, second: int = 0, *, session: str = "s1") -> dict:
    block = {"type": "tool_result", "tool_use_id": tool_use_id, "content": "ok"}
    return _row("user", uuid, second, session, message={"role": "user", "content": [block]})


def _message_row(message_id: str, uuid: str, second: int = 0, *, session: str = "s1") -> dict:
    return _row("assistant", uuid, second, session, message={
        "role": "assistant", "id": message_id, "model": "claude-sonnet-4-6",
        "usage": {"input_tokens": 1, "output_tokens": 1}, "content": [],
    })


def _fork_marker(parents: list[str]) -> dict:
    return {"type": "derived-from", "v": 1, "sessions": [{"id": p, "via": "fork"} for p in parents]}


# ---- live hook ----

def _live_submit(command: str, prompt_id: str | None = None, session: str = "s1") -> None:
    ids = {"prompt_id": prompt_id} if prompt_id else {}
    record_skill._handle_user_prompt_submit({"prompt": command, "session_id": session, "cwd": _CWD, **ids})


def _live_expansion(command: str, prompt_id: str | None = None, session: str = "s1") -> None:
    ids = {"prompt_id": prompt_id} if prompt_id else {}
    record_skill._handle_user_prompt_expansion({
        "expansion_type": "slash_command", "command_name": command.removeprefix("/"),
        "session_id": session, "cwd": _CWD, **ids,
    })


def _live_skill(skill: str, tool_use_id: str) -> None:
    record_skill._handle_post_tool_use({
        "tool_name": "Skill", "tool_input": {"skill": skill}, "session_id": "s1", "cwd": _CWD,
        "tool_use_id": tool_use_id,
    })


def _live_agent(agent_type: str, tool_use_id: str) -> None:
    record_subagent._handle_post_tool_use({
        "tool_name": "Agent", "tool_input": {"subagent_type": agent_type}, "session_id": "s1",
        "cwd": _CWD, "tool_use_id": tool_use_id,
    })


# ---- helper ----

def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _write_transcript(projects: Path, rows: list[dict], session: str = "s1") -> None:
    _write_jsonl(projects / "-p-proj" / f"{session}.jsonl", rows)


def _events(usage_file: Path) -> list[dict]:
    if not usage_file.exists():
        return []
    return [json.loads(line) for line in usage_file.read_text(encoding="utf-8").splitlines()]


def _counts(usage_file: Path) -> Counter:
    return Counter(ev["event_type"] for ev in _events(usage_file))


def _skills(usage_file: Path, event_type: str = "user_slash_command") -> list[str]:
    return [ev["skill"] for ev in _events(usage_file) if ev["event_type"] == event_type]


def _rescan(projects: Path, usage_file: Path) -> None:
    write_events_with_dedup(scan_all(projects), usage_file)


_SESSION = [
    _slash_row("/a", "p1", "u1", 1),
    _slash_row("/a", "p2", "u2", 2),
    _skill_row("k", "toolu_1", "u3", 3),
    _skill_row("k", "toolu_2", "u4", 4),
    _agent_row("Explore", "toolu_3", "u5", 5),
    _agent_row("Explore", "toolu_4", "u6", 6),
    _message_row("m1", "u7", 7),
    *(_result_row(f"toolu_{i}", f"u-result{i}", 8) for i in (1, 2, 3, 4)),
]
_SESSION_COUNTS = Counter(
    user_slash_command=2, skill_tool=2, subagent_start=2, assistant_usage=1, session_start=1,
)


class TestIdsFromTranscript:
    """live hook の記録と突き合わせる値を、transcript から取り出す"""

    def _event(self, row: dict) -> dict:
        (event,) = transcripts._extract_events_from_row(row)
        return event

    def test_skill_tool_has_tool_use_id(self):
        assert self._event(_skill_row("k", "toolu_1", "u1"))["tool_use_id"] == "toolu_1"

    def test_slash_command_has_prompt_id(self):
        assert self._event(_slash_row("/a", "p1", "u1"))["prompt_id"] == "p1"

    def test_copied_slash_command_keeps_the_original_prompt_id(self):
        """fork の写しは promptId だけが fork 先の値に変わり、turnPromptId は元の値のまま"""
        row = _slash_row("/a", "p-fork", "u1", turn_prompt_id="p1")
        assert self._event(row)["prompt_id"] == "p1"

    def test_prompt_id_without_turn_prompt_id(self):
        """`/a /b` の先頭の行や古い版の行には turnPromptId が無い"""
        row = _slash_row("/a", "p1", "u1")
        del row["turnPromptId"]
        assert self._event(row)["prompt_id"] == "p1"

    def test_prompt_id_key_is_omitted_when_absent(self):
        assert "prompt_id" not in self._event(_slash_row("/a", None, "u1"))


class TestRescanTwice:
    def test_separate_invocations_are_all_kept_and_do_not_increase(self, projects, usage_file):
        _write_transcript(projects, _SESSION)
        for _ in range(3):
            _rescan(projects, usage_file)
            assert _counts(usage_file) == _SESSION_COUNTS

    def test_repeated_command_in_one_prompt(self, projects, usage_file):
        """`/a /a` は 1 つの prompt_id で 2 回の起動"""
        _write_transcript(projects, [
            _slash_row("/a", "p1", "u1"), _slash_row("/a", "p1", "u2"),
        ])
        for _ in range(2):
            _rescan(projects, usage_file)
            assert _skills(usage_file) == ["/a", "/a"]

    def test_rows_added_after_the_first_rescan_are_recorded(self, projects, usage_file):
        _write_transcript(projects, _SESSION[:1])
        _rescan(projects, usage_file)
        _write_transcript(projects, _SESSION)
        _rescan(projects, usage_file)
        assert _counts(usage_file) == _SESSION_COUNTS


class TestRescanAfterLiveHook:
    def test_recorded_session_does_not_increase(self, projects, usage_file):
        _write_transcript(projects, _SESSION)
        for prompt_id in ("p1", "p2"):
            _live_submit("/a", prompt_id)
            _live_expansion("/a", prompt_id)
        for tool_use_id in ("toolu_1", "toolu_2"):
            _live_skill("k", tool_use_id)
        for tool_use_id in ("toolu_3", "toolu_4"):
            _live_agent("Explore", tool_use_id)
        _rescan(projects, usage_file)
        counts = _counts(usage_file)
        del counts["slash_command_pair"]
        assert counts == _SESSION_COUNTS

    def test_only_missing_invocation_is_added(self, projects, usage_file):
        _write_transcript(projects, _SESSION)
        _live_submit("/a", "p2")
        _live_skill("k", "toolu_2")
        _rescan(projects, usage_file)
        assert _counts(usage_file) == _SESSION_COUNTS

    def test_stacked_commands(self, projects, usage_file):
        _write_transcript(projects, [
            _slash_row("/a", "p1", "u1"), _slash_row("/b", "p1", "u2"),
        ])
        _live_submit("/a /b", "p1")
        _live_expansion("/a", "p1")
        _live_expansion("/b", "p1")
        _rescan(projects, usage_file)
        assert _skills(usage_file) == ["/a", "/b"]

    def test_missing_one_of_stacked_commands_is_added(self, projects, usage_file):
        _write_transcript(projects, [
            _slash_row("/a", "p1", "u1"), _slash_row("/b", "p1", "u2"),
        ])
        _live_expansion("/b", "p1")
        _rescan(projects, usage_file)
        assert sorted(_skills(usage_file)) == ["/a", "/b"]

    @pytest.mark.parametrize(("typed", "in_transcript"), [("/a", "/p:a"), ("/review", "/code-review")])
    def test_unresolved_name_recorded_only_by_submit(self, projects, usage_file, typed, in_transcript):
        _write_transcript(projects, [_slash_row(in_transcript, "p1", "u1")])
        _live_submit(typed, "p1")
        _rescan(projects, usage_file)
        assert len(_skills(usage_file)) == 1


class TestEventsWithoutId:
    """対応付ける値の無い旧 event は、session と名前で 1 件ずつ対応付ける (増やさない側)"""

    def test_slash_command_without_prompt_id(self, projects, usage_file):
        _write_transcript(projects, _SESSION[:2])
        for _ in range(2):
            _live_submit("/a")
            _live_expansion("/a")
        _rescan(projects, usage_file)
        assert _skills(usage_file) == ["/a", "/a"]

    def test_short_name_without_prompt_id(self, projects, usage_file):
        _write_transcript(projects, [_slash_row("/p:a", "p1", "u1")])
        _live_submit("/a")
        _rescan(projects, usage_file)
        assert _skills(usage_file) == ["/a"]

    def test_transcript_without_prompt_id(self, projects, usage_file):
        _write_transcript(projects, [_slash_row("/a", None, "u1")])
        _live_submit("/a", "p1")
        for _ in range(2):
            _rescan(projects, usage_file)
        assert _skills(usage_file) == ["/a"]

    def test_tools_recorded_by_an_older_rescan(self, projects, usage_file):
        _write_transcript(projects, _SESSION)
        old = [{k: v for k, v in ev.items() if k not in ("tool_use_id", "prompt_id")}
               for ev in scan_all(projects)]
        _write_jsonl(usage_file, old)
        _rescan(projects, usage_file)
        assert _counts(usage_file) == _SESSION_COUNTS

    def test_one_record_cancels_only_one_invocation(self, projects, usage_file):
        _write_transcript(projects, _SESSION)
        _write_jsonl(usage_file, [
            {"event_type": "skill_tool", "skill": "k", "session_id": "s1",
             "timestamp": "2026-12-01T10:00:03+00:00"},
        ])
        _rescan(projects, usage_file)
        assert _counts(usage_file)["skill_tool"] == 2

    @pytest.mark.parametrize("other", [{"session_id": "s2"}, {"skill": "other"}])
    def test_other_session_or_name_is_not_matched(self, projects, usage_file, other):
        _write_transcript(projects, [_skill_row("k", "toolu_1", "u1"), _result_row("toolu_1", "u2")])
        _write_jsonl(usage_file, [
            {"event_type": "skill_tool", "skill": "k", "session_id": "s1",
             "timestamp": "2026-12-01T10:00:03+00:00", **other},
        ])
        _rescan(projects, usage_file)
        assert _counts(usage_file)["skill_tool"] == 2


class TestForkedTranscript:
    """fork 先の transcript には、fork 元の行が同じ uuid で写されている"""

    def _copied(self, prompt_ids: bool = True) -> list[dict]:
        def copy(row: dict) -> dict:
            copied = {**row, "sessionId": "a-fork"}
            if "promptId" in row:
                copied["promptId"] = "p-fork"
                if not prompt_ids:
                    del copied["turnPromptId"]
            return copied
        return [copy(row) for row in _SESSION]

    def _write_fork(self, projects: Path, prompt_ids: bool = True) -> None:
        own = [
            _slash_row("/a", "p-fork", "u-own", 20, session="a-fork"),
            _message_row("m-own", "u-own2", 21, session="a-fork"),
        ]
        _write_transcript(
            projects, [_fork_marker(["s1"])] + self._copied(prompt_ids) + own, session="a-fork"
        )

    @pytest.mark.parametrize("prompt_ids", [True, False])
    def test_copied_history_is_recorded_once_for_the_original(self, projects, usage_file, prompt_ids):
        _write_transcript(projects, _SESSION)
        self._write_fork(projects, prompt_ids)
        for _ in range(2):
            _rescan(projects, usage_file)
            by_session = Counter((ev["session_id"], ev["event_type"]) for ev in _events(usage_file))
            assert by_session == {
                **{("s1", event_type): n for event_type, n in _SESSION_COUNTS.items()},
                ("a-fork", "session_start"): 1,
                ("a-fork", "user_slash_command"): 1,
                ("a-fork", "assistant_usage"): 1,
            }

    def test_original_transcript_is_gone(self, projects, usage_file):
        """fork 元の transcript が保持期間を過ぎて消えても、記録済みの分は増えない"""
        _write_transcript(projects, _SESSION)
        _rescan(projects, usage_file)
        (projects / "-p-proj" / "s1.jsonl").unlink()
        self._write_fork(projects)
        _rescan(projects, usage_file)
        assert _counts(usage_file) == _SESSION_COUNTS + Counter(
            session_start=1, user_slash_command=1, assistant_usage=1,
        )


class TestArchivedEvents:
    def _archive(self, usage_file: Path) -> None:
        archive = usage_file.parent / "archive" / "2026-12.jsonl.gz"
        archive.parent.mkdir(parents=True)
        with gzip.open(archive, "wt", encoding="utf-8") as f:
            f.write(usage_file.read_text(encoding="utf-8"))
        replacement = usage_file.with_suffix(".tmp")
        replacement.write_text("", encoding="utf-8")
        os.replace(replacement, usage_file)

    def test_archived_events_are_not_appended_again(self, projects, usage_file):
        _write_transcript(projects, _SESSION)
        _rescan(projects, usage_file)
        self._archive(usage_file)
        _rescan(projects, usage_file)
        assert _counts(usage_file) == Counter()

    def test_archived_between_read_and_append(self, projects, usage_file, monkeypatch):
        _write_transcript(projects, _SESSION)
        _write_jsonl(usage_file, [])
        events = scan_all(projects)
        _run_before_lock(monkeypatch, lambda: (_rescan(projects, usage_file), self._archive(usage_file)))
        write_events_with_dedup(events, usage_file)
        assert _counts(usage_file) == Counter()


def _run_before_lock(monkeypatch, action) -> None:
    """既存の記録を読んだ後、排他 lock を取る直前に action を 1 回だけ挟む。"""
    acquire = lock.acquire_exclusive
    pending = [action]

    def act_then_acquire(fd, **kwargs):
        if pending:
            pending.pop()()
        acquire(fd, **kwargs)

    monkeypatch.setattr(lock, "acquire_exclusive", act_then_acquire)


class TestRunningTool:
    """tool_use の行は実行中から transcript にあり、PostToolUse は完了後、tool_result の行より先に届く"""

    def test_running_tool_is_left_to_the_live_hook(self, projects, usage_file):
        rows = [_agent_row("Explore", "toolu_1", "u1"), _skill_row("k", "toolu_2", "u2")]
        _write_transcript(projects, rows)
        _rescan(projects, usage_file)
        _live_agent("Explore", "toolu_1")
        _live_skill("k", "toolu_2")
        _write_transcript(projects, rows + [_result_row("toolu_1", "u3"), _result_row("toolu_2", "u4")])
        _rescan(projects, usage_file)
        assert _counts(usage_file) == Counter(session_start=1, subagent_start=1, skill_tool=1)

    def test_finished_tool_missed_by_the_live_hook_is_recorded(self, projects, usage_file):
        _write_transcript(projects, [
            _agent_row("Explore", "toolu_1", "u1"), _result_row("toolu_1", "u2"),
        ])
        _rescan(projects, usage_file)
        assert _counts(usage_file)["subagent_start"] == 1


class TestOverlapWithLiveHook:
    def test_events_recorded_between_read_and_append(self, projects, usage_file, monkeypatch):
        _write_transcript(projects, _SESSION)
        events = scan_all(projects)
        _run_before_lock(monkeypatch, lambda: _write_jsonl(usage_file, events))
        write_events_with_dedup(events, usage_file)
        assert _counts(usage_file) == _SESSION_COUNTS

    def test_live_hook_is_locked_out_from_the_last_check_to_the_append(
        self, projects, usage_file, monkeypatch
    ):
        """最後の確認と追記の間に live hook が割り込めるなら、同じ起動が 2 件になる"""
        _write_transcript(projects, _SESSION[:1])
        live = threading.Thread(target=_live_submit, args=("/a", "p1"))
        read_later_lines = transcripts.read_later_lines

        def read_then_let_live_hook_try(*args):
            result = read_later_lines(*args)
            live.start()
            live.join(timeout=0.3)
            assert live.is_alive()
            return result

        monkeypatch.setattr(transcripts, "read_later_lines", read_then_let_live_hook_try)
        write_events_with_dedup(scan_all(projects), usage_file)
        live.join(timeout=30)
        assert not live.is_alive()


class TestOverwrite:
    def _overwrite(self, projects: Path) -> None:
        subprocess.run(
            [sys.executable, str(_SCRIPT), "--overwrite", "--transcripts-dir", str(projects)],
            check=True, capture_output=True, env=os.environ.copy(),
        )

    def test_waits_for_the_lock(self, projects, usage_file):
        _write_transcript(projects, _SESSION)
        _write_jsonl(usage_file, [{"event_type": "notification"}])
        with lock.exclusive_lock(Path(f"{usage_file}.lock")):
            overwrite = threading.Thread(target=self._overwrite, args=(projects,))
            overwrite.start()
            overwrite.join(timeout=2)
            assert overwrite.is_alive()
            assert _counts(usage_file) == Counter(notification=1)
        overwrite.join(timeout=30)
        assert _counts(usage_file) == _SESSION_COUNTS

    def test_streamed_message_is_written_once(self, projects, usage_file):
        """1 つの message は、content block ごとに複数の行に分かれる"""
        _write_transcript(projects, [_message_row("m1", "u1", 1), _message_row("m1", "u2", 1)])
        self._overwrite(projects)
        assert _counts(usage_file)["assistant_usage"] == 1

    def test_replaces_the_file(self, projects, usage_file):
        """live hook は inode の変化で差し替えに気づく。書き直しでは、読んだ位置より後だけを見て重複させる"""
        _write_transcript(projects, _SESSION)
        _write_jsonl(usage_file, [{"event_type": "notification"}])
        before = usage_file.stat().st_ino
        self._overwrite(projects)
        assert usage_file.stat().st_ino != before
        assert [p.name for p in usage_file.parent.glob("*.tmp")] == []


def _run_cli(projects: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(_SCRIPT), "--transcripts-dir", str(projects), *args],
        capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )


_EXISTING = b'{"event_type": "notification"}\n{"unfinished'


class TestOverwriteRefused:
    """元の記録を捨てる前提が崩れているときは、usage.jsonl を 1 byte も変えずに失敗する"""

    @pytest.fixture(autouse=True)
    def existing(self, usage_file):
        usage_file.parent.mkdir(parents=True)
        usage_file.write_bytes(_EXISTING)

    def _assert_refused(self, projects: Path, usage_file: Path, *named: Path) -> None:
        for args in (["--overwrite"], ["--overwrite", "--dry-run"]):
            result = _run_cli(projects, *args)
            assert result.returncode == 1
            assert "ERROR" in result.stderr
            assert "Traceback" not in result.stderr
            for path in named:
                assert str(path) in result.stderr
            assert usage_file.read_bytes() == _EXISTING
            assert list(usage_file.parent.glob("*.tmp")) == []

    def test_transcripts_dir_does_not_exist(self, projects, usage_file):
        self._assert_refused(projects, usage_file, projects)

    def test_no_event_in_transcripts(self, projects, usage_file):
        _write_transcript(projects, [])
        self._assert_refused(projects, usage_file)

    def test_every_event_is_already_archived(self, projects, usage_file):
        _write_transcript(projects, _SESSION)
        _write_archive(usage_file, scan_all(projects))
        self._assert_refused(projects, usage_file)

    def test_transcript_is_not_utf8(self, projects, usage_file):
        _write_transcript(projects, _SESSION)
        broken = projects / "-p-proj" / "broken.jsonl"
        broken.write_bytes(b"\xff\xfe\n")
        self._assert_refused(projects, usage_file, broken)

    @pytest.mark.skipif(
        os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        reason="requires file permissions",
    )
    @pytest.mark.parametrize("target", [
        "-p-other/s2.jsonl", "-p-other",
        "-p-proj/s1/subagents/agent-x.jsonl", "-p-proj/s1/subagents/agent-x.meta.json",
        "-p-proj/s1/subagents",
    ])
    def test_unreadable_file_or_directory(self, projects, usage_file, target):
        _write_transcript(projects, _SESSION)
        _write_jsonl(projects / "-p-other" / "s2.jsonl", [_message_row("m2", "v1", session="s2")])
        subagents = projects / "-p-proj" / "s1" / "subagents"
        _write_jsonl(subagents / "agent-x.jsonl", [_message_row("m3", "v2")])
        (subagents / "agent-x.meta.json").write_text('{"agentType": "Explore"}', encoding="utf-8")
        path = projects / target
        mode = path.stat().st_mode
        path.chmod(0)
        try:
            self._assert_refused(projects, usage_file, path)
        finally:
            path.chmod(mode)


def _write_archive(usage_file: Path, events: list[dict]) -> Path:
    path = usage_file.parent / "archive" / "2026-12.jsonl.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.writelines(json.dumps(ev) + "\n" for ev in events)
    return path


class TestUnreadableArchive:
    """archive 済みの分が分からないまま追記すると、その月が重複する"""

    @pytest.mark.parametrize("damage", [
        lambda content: b"broken" + content[6:],
        lambda content: content[:len(content) // 2],
        lambda content: content[:20] + bytes(20) + content[40:],
    ], ids=["header", "truncated", "body"])
    @pytest.mark.parametrize("args", [[], ["--overwrite"], ["--dry-run"]])
    def test_nothing_is_written(self, projects, usage_file, damage, args):
        _write_transcript(projects, _SESSION)
        archive = _write_archive(usage_file, scan_all(projects))
        archive.write_bytes(damage(archive.read_bytes()))
        usage_file.write_bytes(_EXISTING)
        result = _run_cli(projects, *args)
        assert result.returncode == 1
        assert str(archive) in result.stderr
        assert "Traceback" not in result.stderr
        assert usage_file.read_bytes() == _EXISTING


class TestDryRun:
    @pytest.mark.parametrize("args", [[], ["--overwrite"]])
    def test_shows_how_many_events_would_be_written(self, projects, usage_file, args):
        _write_transcript(projects, _SESSION)
        _live_submit("/a", "p1")
        before = usage_file.read_bytes()
        dry = _run_cli(projects, "--dry-run", *args)
        assert usage_file.read_bytes() == before
        written = _run_cli(projects, *args).stdout.split()[1]
        assert written == ("8" if args else "7")
        assert f"Would write {written} of" in dry.stdout


class TestSetAsideTranscript:
    """Claude Code が別名で残した以前の transcript (`<session>.orphaned-*.jsonl`) (Issue #191)"""

    _SET_ASIDE = "s1.orphaned-1767000000000-ab12"

    def test_is_counted_as_the_original_session(self, projects, usage_file):
        shared = _message_row("m-shared", "u1", 1)
        _write_transcript(projects, [shared, _message_row("m-old", "u2", 2)], self._SET_ASIDE)
        _write_transcript(projects, [shared, _message_row("m-new", "u3", 3)])
        for _ in range(2):
            _rescan(projects, usage_file)
            assert _counts(usage_file) == Counter(session_start=1, assistant_usage=3)
            assert {ev["session_id"] for ev in _events(usage_file)} == {"s1"}

    def test_without_the_current_transcript(self, projects, usage_file):
        _write_transcript(projects, [
            _agent_row("Explore", "toolu_1", "u1", 1),
            {**_result_row("toolu_1", "u2", 2), "toolUseResult": {"agentId": "a1"}},
        ], self._SET_ASIDE)
        _write_jsonl(
            projects / "-p-proj" / "s1" / "subagents" / "agent-a1.jsonl",
            [_message_row("m-agent", "u3", 3)],
        )
        _rescan(projects, usage_file)
        assert _counts(usage_file) == Counter(session_start=1, subagent_start=1, assistant_usage=1)
        assert {ev["session_id"] for ev in _events(usage_file)} == {"s1"}

    def test_tool_finished_only_in_the_current_transcript(self, projects, usage_file, monkeypatch):
        launch = _skill_row("k", "toolu_1", "u1", 1)
        _write_transcript(projects, [launch], self._SET_ASIDE)
        _write_transcript(projects, [launch, _result_row("toolu_1", "u2", 2)])
        directory = projects / "-p-proj"
        monkeypatch.setattr(
            transcripts, "_find_transcript_files",
            lambda *_: [directory / f"{self._SET_ASIDE}.jsonl", directory / "s1.jsonl"],
        )
        _rescan(projects, usage_file)
        assert _skills(usage_file, "skill_tool") == ["k"]
