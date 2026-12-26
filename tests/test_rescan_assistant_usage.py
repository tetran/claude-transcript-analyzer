"""tests/test_rescan_assistant_usage.py — rescan の assistant_usage backfill 専用テスト (#104)。

カバー範囲:
- main transcript からの backfill (source="main")
- per-subagent transcript からの backfill (source="subagent")
- Issue #93 filter (subagent_type == "" skip)
- message_id first-wins dedup (idempotent)
- live hook ↔ rescan の二重観測 dedup
"""
import json
import os
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = _ROOT / "scripts"
_HOOKS_DIR = _ROOT / "hooks"
sys.path.insert(0, str(_SCRIPTS_DIR))
sys.path.insert(0, str(_HOOKS_DIR))

SCRIPT = _SCRIPTS_DIR / "rescan_transcripts.py"


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")


def _read_events(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _assistant_rec(msg_id: str, ts: str = "2026-05-01T10:00:00.000Z",
                   model: str = "claude-sonnet-4-6") -> dict:
    return {
        "timestamp": ts,
        "message": {
            "role": "assistant",
            "id": msg_id,
            "model": model,
            "usage": {"input_tokens": 100, "output_tokens": 50},
            "content": [],
        },
    }


AGENT_ID = "ad0bcda7e68431379"
TOOL_USE_ID = "toolu_01ABCDEFGHJKMNPQRSTVWXYZ"


def _agent_result_row(session_id: str, cwd: str, ts: str, tool_use_id: str, agent_id: str) -> dict:
    """Agent tool の結果行。tool_use_id と agentId を結ぶ唯一の行。"""
    return {
        "type": "user",
        "sessionId": session_id,
        "cwd": cwd,
        "timestamp": ts,
        "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tool_use_id, "content": "..."},
        ]},
        "toolUseResult": {"isAsync": True, "status": "async_launched", "agentId": agent_id},
    }


def _write_agent_meta(sa_file: Path, agent_type: str | None, spawn_depth: int = 1) -> None:
    meta = {"description": "...", "spawnDepth": spawn_depth, "toolUseId": TOOL_USE_ID}
    if agent_type is not None:
        meta["agentType"] = agent_type
    sa_file.with_suffix(".meta.json").write_text(json.dumps(meta), encoding="utf-8")


def _task_block(subagent_type: str, tool_use_id: str) -> dict:
    return {
        "type": "tool_use",
        "name": "Task",
        "id": tool_use_id,
        "input": {"subagent_type": subagent_type, "description": "..."},
    }


def _assistant_row_with_blocks(session_id: str, cwd: str, ts: str,
                                blocks: list[dict]) -> dict:
    return {
        "type": "assistant",
        "sessionId": session_id,
        "cwd": cwd,
        "timestamp": ts,
        "message": {"role": "assistant", "content": blocks},
    }


def _run_rescan(transcripts_dir: Path, usage_file: Path,
                extra_args: list[str] | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["USAGE_JSONL"] = str(usage_file)
    cmd = [sys.executable, str(SCRIPT),
           "--transcripts-dir", str(transcripts_dir)] + (extra_args or [])
    return subprocess.run(cmd, capture_output=True, text=True, env=env)


def _au_events(usage_file: Path) -> list[dict]:
    return [e for e in _read_events(usage_file)
            if e.get("event_type") == "assistant_usage"]


# ---------------------------------------------------------------------------
# TestRescanBackfill
# ---------------------------------------------------------------------------

class TestRescanBackfill:
    def test_cache_creation_1h_tokens_backfilled(self, tmp_path):
        # Issue #139: live hook と同じ schema で 1h 内訳が入ること
        rec = _assistant_rec("msg_1h")
        rec["message"]["usage"].update({
            "cache_creation_input_tokens": 1000,
            "cache_creation": {"ephemeral_5m_input_tokens": 300,
                               "ephemeral_1h_input_tokens": 700},
        })
        transcripts = tmp_path / "projects"
        _write_jsonl(transcripts / "-tmp-proj" / "s1.jsonl", [rec])
        usage = tmp_path / "usage.jsonl"
        _run_rescan(transcripts, usage)
        events = _au_events(usage)
        assert len(events) == 1
        assert events[0]["cache_creation_tokens"] == 1000
        assert events[0]["cache_creation_1h_tokens"] == 700

    def test_speed_backfilled(self, tmp_path):
        # Issue #151: live hook と同じ schema で speed が入ること
        rec = _assistant_rec("msg_fast")
        rec["message"]["usage"]["speed"] = "fast"
        transcripts = tmp_path / "projects"
        _write_jsonl(transcripts / "-tmp-proj" / "s1.jsonl", [rec])
        usage = tmp_path / "usage.jsonl"
        _run_rescan(transcripts, usage)
        assert [e["speed"] for e in _au_events(usage)] == ["fast"]

    def test_last_line_of_a_message_is_backfilled(self, tmp_path):
        # Issue #162: live hook と同じく、最初の行の時刻と最後の行の usage を使う
        partial = _assistant_rec("m1", "2026-05-01T10:00:00.000Z")
        partial["message"]["usage"]["output_tokens"] = 1
        final = _assistant_rec("m1", "2026-05-01T10:00:02.000Z")
        final["message"]["usage"].update({"output_tokens": 500, "speed": "standard"})
        transcripts = tmp_path / "projects"
        session = transcripts / "-tmp-proj" / "s1.jsonl"
        _write_jsonl(session, [partial, final])
        sa_file = session.with_suffix("") / "subagents" / f"agent-{AGENT_ID}.jsonl"
        _write_jsonl(sa_file, [
            {**row, "message": {**row["message"], "id": "m2"}} for row in (partial, final)])
        _write_agent_meta(sa_file, "Explore")
        usage = tmp_path / "usage.jsonl"
        _run_rescan(transcripts, usage)
        assert sorted(
            (e["message_id"], e["source"], e["timestamp"], e["output_tokens"], e["speed"])
            for e in _au_events(usage)
        ) == [
            ("m1", "main", "2026-05-01T10:00:00+00:00", 500, "standard"),
            ("m2", "subagent", "2026-05-01T10:00:00+00:00", 500, "standard"),
        ]

    def test_line_with_unreadable_tokens_does_not_stop_the_rescan(self, tmp_path):
        broken = _assistant_rec("m1", "2026-05-01T10:00:02.000Z")
        broken["message"]["usage"]["input_tokens"] = "broken"
        transcripts = tmp_path / "projects"
        _write_jsonl(transcripts / "-tmp-proj" / "s1.jsonl", [
            _assistant_rec("m1", "2026-05-01T10:00:00.000Z"),
            broken,
            _assistant_rec("m2", "2026-05-01T10:00:03.000Z"),
        ])
        usage = tmp_path / "usage.jsonl"
        assert _run_rescan(transcripts, usage).returncode == 0
        assert [(e["message_id"], e["input_tokens"]) for e in _au_events(usage)] == [
            ("m1", 100), ("m2", 100)]

    def test_main_transcript_assistant_usage_backfilled(self, tmp_path):
        transcripts_dir = tmp_path / "projects"
        proj_dir = transcripts_dir / "-Users-foo-myproj"
        session_file = proj_dir / "sess1.jsonl"
        _write_jsonl(session_file, [
            {"type": "user", "sessionId": "sess1", "cwd": "/Users/foo/myproj",
             "timestamp": "2026-05-01T09:59:00.000Z",
             "message": {"role": "user", "content": "hi"}},
            _assistant_rec("msg1", "2026-05-01T10:00:00.000Z"),
            _assistant_rec("msg2", "2026-05-01T10:01:00.000Z"),
        ])
        usage_file = tmp_path / "usage.jsonl"
        _run_rescan(transcripts_dir, usage_file)

        au = _au_events(usage_file)
        assert len(au) == 2
        assert all(e["source"] == "main" for e in au)
        assert {e["message_id"] for e in au} == {"msg1", "msg2"}

    def test_message_without_id_is_skipped(self, tmp_path):
        transcripts_dir = tmp_path / "projects"
        session_file = transcripts_dir / "-p-proj" / "sess1.jsonl"
        _write_jsonl(session_file, [
            {"timestamp": "2026-05-01T10:00:00.000Z",
             "message": {"role": "assistant", "model": "claude-sonnet-4-6",
                         "usage": {"input_tokens": 10, "output_tokens": 5},
                         "content": []}},  # no "id"
            _assistant_rec("msg_ok", "2026-05-01T10:00:01.000Z"),
        ])
        usage_file = tmp_path / "usage.jsonl"
        _run_rescan(transcripts_dir, usage_file)

        au = _au_events(usage_file)
        assert len(au) == 1
        assert au[0]["message_id"] == "msg_ok"

    def test_naive_timestamp_is_skipped(self, tmp_path):
        transcripts_dir = tmp_path / "projects"
        session_file = transcripts_dir / "-p-proj" / "sess1.jsonl"
        _write_jsonl(session_file, [
            {"timestamp": "2026-05-01T10:00:00",  # no tz = naive
             "message": {"role": "assistant", "id": "msg_naive",
                         "model": "claude-sonnet-4-6",
                         "usage": {"input_tokens": 1, "output_tokens": 1},
                         "content": []}},
            _assistant_rec("msg_ok", "2026-05-01T10:00:01.000Z"),
        ])
        usage_file = tmp_path / "usage.jsonl"
        _run_rescan(transcripts_dir, usage_file)

        au = _au_events(usage_file)
        assert len(au) == 1
        assert au[0]["message_id"] == "msg_ok"

    def _rescan_subagent(self, tmp_path, *, launch_type=None, meta=()):
        """subagent transcript を 1 件持つ session を rescan し、拾った message_id を返す。

        launch_type: main transcript の Agent 呼び出しの subagent_type。None なら呼び出し自体が無い。
        meta: `_write_agent_meta` に渡す引数。空なら meta.json が無い。
        """
        proj_dir = tmp_path / "projects" / "-projects-myproj"
        cwd = "/projects/myproj"
        rows = [{"type": "user", "sessionId": "sess1", "cwd": cwd,
                 "timestamp": "2026-05-01T09:59:00.000Z",
                 "message": {"role": "user", "content": "hi"}}]
        if launch_type is not None:
            rows += [
                _assistant_row_with_blocks("sess1", cwd, "2026-05-01T10:00:00.000Z",
                                           [_task_block(launch_type, TOOL_USE_ID)]),
                _agent_result_row("sess1", cwd, "2026-05-01T10:00:01.000Z", TOOL_USE_ID, AGENT_ID),
            ]
        _write_jsonl(proj_dir / "sess1.jsonl", rows)
        sa_file = proj_dir / "sess1" / "subagents" / f"agent-{AGENT_ID}.jsonl"
        _write_jsonl(sa_file, [_assistant_rec("sa_msg", "2026-05-01T10:01:00.000Z")])
        if meta:
            _write_agent_meta(sa_file, *meta)

        usage_file = tmp_path / "usage.jsonl"
        result = _run_rescan(tmp_path / "projects", usage_file)
        assert result.returncode == 0, result.stderr
        return [e["message_id"] for e in _au_events(usage_file) if e["source"] == "subagent"]

    def test_subagent_matched_by_tool_result_agent_id(self, tmp_path):
        assert self._rescan_subagent(tmp_path, launch_type="Explore") == ["sa_msg"]

    def test_subagent_matched_by_meta(self, tmp_path):
        assert self._rescan_subagent(tmp_path, meta=("web-fetch",)) == ["sa_msg"]

    def test_nested_subagent_absent_from_main_transcript(self, tmp_path):
        assert self._rescan_subagent(tmp_path, meta=("Explore", 2)) == ["sa_msg"]

    def test_type_omitted_at_launch_is_resolved_by_meta(self, tmp_path):
        assert self._rescan_subagent(
            tmp_path, launch_type="", meta=("general-purpose",)) == ["sa_msg"]

    def test_untyped_subagent_skipped(self, tmp_path):
        assert self._rescan_subagent(tmp_path, launch_type="") == []

    def test_untyped_meta_skipped(self, tmp_path):
        assert self._rescan_subagent(tmp_path, meta=("",)) == []

    def test_meta_without_type_skipped(self, tmp_path):
        assert self._rescan_subagent(tmp_path, meta=(None,)) == []

    def test_orphan_subagent_file_skipped(self, tmp_path):
        assert self._rescan_subagent(tmp_path) == []


# ---------------------------------------------------------------------------
# TestRescanIdempotent
# ---------------------------------------------------------------------------

class TestRescanIdempotent:
    def test_rescan_twice_does_not_increase_events(self, tmp_path):
        transcripts_dir = tmp_path / "projects"
        session_file = transcripts_dir / "-p-proj" / "sess1.jsonl"
        _write_jsonl(session_file, [_assistant_rec("m1", "2026-05-01T10:00:00.000Z")])
        usage_file = tmp_path / "usage.jsonl"

        _run_rescan(transcripts_dir, usage_file)
        count_after_first = len(_au_events(usage_file))
        _run_rescan(transcripts_dir, usage_file)
        count_after_second = len(_au_events(usage_file))

        assert count_after_first == 1
        assert count_after_second == count_after_first

    def test_rescan_then_live_then_rescan_idempotent(self, tmp_path):
        transcripts_dir = tmp_path / "projects"
        session_file = transcripts_dir / "-p-proj" / "sess1.jsonl"
        _write_jsonl(session_file, [_assistant_rec("m1", "2026-05-01T10:00:00.000Z")])
        usage_file = tmp_path / "usage.jsonl"

        _run_rescan(transcripts_dir, usage_file)

        # live hook 相当: 新規 message を 1 件追加
        live_event = {
            "event_type": "assistant_usage",
            "session_id": "sess1",
            "message_id": "m_live",
            "source": "main",
            "timestamp": "2026-05-01T10:02:00+00:00",
            "model": "claude-sonnet-4-6",
            "input_tokens": 50, "output_tokens": 20,
            "cache_read_tokens": 0, "cache_creation_tokens": 0,
            "project": "proj",
        }
        with usage_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(live_event) + "\n")

        count_before_second_rescan = len(_au_events(usage_file))
        _run_rescan(transcripts_dir, usage_file)
        count_after_second_rescan = len(_au_events(usage_file))

        assert count_after_second_rescan == count_before_second_rescan

    def test_rescan_twice_keeps_every_event_as_is(self, tmp_path):
        transcripts_dir = tmp_path / "projects"
        session_file = transcripts_dir / "-p-proj" / "sess1.jsonl"
        skill_row = {
            "type": "assistant",
            "sessionId": "sess1", "cwd": "/p/proj",
            "timestamp": "2026-05-01T10:00:00.000Z",
            "message": {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Skill",
                 "input": {"skill": "my-skill", "args": ""}},
            ]},
        }
        _write_jsonl(session_file, [
            {"type": "user", "sessionId": "sess1", "cwd": "/p/proj",
             "timestamp": "2026-05-01T09:59:00.000Z",
             "message": {"role": "user", "content": "hi"}},
            skill_row,
            _assistant_rec("m1", "2026-05-01T10:00:01.000Z"),
        ])
        usage_file = tmp_path / "usage.jsonl"

        _run_rescan(transcripts_dir, usage_file)
        after_first = _read_events(usage_file)
        assert {e["event_type"] for e in after_first} == {
            "session_start", "skill_tool", "assistant_usage",
        }
        _run_rescan(transcripts_dir, usage_file)
        assert _read_events(usage_file) == after_first


# ---------------------------------------------------------------------------
# TestLiveAndRescanNoDuplicate
# ---------------------------------------------------------------------------

class TestLiveAndRescanNoDuplicate:
    def test_live_recorded_event_not_duplicated_by_rescan(self, tmp_path):
        """既存 usage.jsonl に live hook 経由で書かれた event がある場合に重複しない。"""
        transcripts_dir = tmp_path / "projects"
        session_file = transcripts_dir / "-p-proj" / "sess1.jsonl"
        _write_jsonl(session_file, [_assistant_rec("m1", "2026-05-01T10:00:00.000Z")])

        # live hook 相当: 先に (sess1, m1) を書いておく
        usage_file = tmp_path / "usage.jsonl"
        live_event = {
            "event_type": "assistant_usage",
            "session_id": "sess1",
            "message_id": "m1",
            "source": "main",
            "timestamp": "2026-05-01T10:00:00+00:00",
            "model": "claude-sonnet-4-6",
            "input_tokens": 100, "output_tokens": 50,
            "cache_read_tokens": 0, "cache_creation_tokens": 0,
            "project": "proj",
        }
        _write_jsonl(usage_file, [live_event])

        _run_rescan(transcripts_dir, usage_file)

        au = _au_events(usage_file)
        m1_count = sum(1 for e in au if e["message_id"] == "m1")
        assert m1_count == 1
