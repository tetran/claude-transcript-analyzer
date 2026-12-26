"""tests/test_record_assistant_usage.py — Stop hook で transcript から
`assistant_usage` event を集める処理の TDD テスト (Issue #99 / v0.8.0)。

カバー範囲:
- main session transcript からの収集 (`source="main"`)
- per-subagent transcript からの収集 (`source="subagent"`)
- Issue #93 で確定した `subagent_type == ""` filter rule (orphan invocation 除外)
- 同じ message の行が複数あれば最後の行の usage
- 記録済みの event に対する `message_id` first-wins dedup (再発火 / 二重観測 / fork の写しでも 1 件)
- model 切替の per-message 記録
- service_tier / inference_geo / speed の passthrough
- naive timestamp / 欠損 message_id の silent skip
"""
import json
import subprocess
import sys
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
HOOKS_DIR = ROOT / "hooks"
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))


def _read_events(path: Path):
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _write_jsonl(path: Path, records: list[dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")


def _assistant_record(msg_id: str, ts: str, *,
                      model: str = "claude-sonnet-4-6",
                      input_tokens: int = 100, output_tokens: int = 50,
                      cache_read_input_tokens: int = 0,
                      cache_creation_input_tokens: int = 0,
                      cache_creation: dict | None = None,
                      service_tier: str | None = "<unset>",
                      inference_geo: str | None = "<unset>",
                      speed="<unset>"):
    """assistant role transcript record factory.

    `service_tier` / `inference_geo` / `speed` は `"<unset>"` で field 自体を省略する
    sentinel。`None` を渡すと `null` として実 transcript の null 値を表現できる。
    """
    usage: dict = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_input_tokens": cache_read_input_tokens,
        "cache_creation_input_tokens": cache_creation_input_tokens,
    }
    if cache_creation is not None:
        usage["cache_creation"] = cache_creation
    if service_tier != "<unset>":
        usage["service_tier"] = service_tier
    if inference_geo != "<unset>":
        usage["inference_geo"] = inference_geo
    if speed != "<unset>":
        usage["speed"] = speed
    return {
        "timestamp": ts,
        "message": {
            "role": "assistant",
            "id": msg_id,
            "model": model,
            "usage": usage,
            "content": [],
        },
    }


def _user_record(ts: str):
    return {"timestamp": ts, "message": {"role": "user", "content": "hi"}}


def _stop_event(*, session_id: str, agent_id: str, agent_type: str,
                ts: str = "2026-05-01T10:01:30+00:00"):
    return {
        "event_type": "subagent_stop",
        "session_id": session_id,
        "subagent_id": agent_id,
        "subagent_type": agent_type,
        "timestamp": ts,
    }


class _BaseFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)
        self.usage_file = self.tmpdir / "usage.jsonl"
        self.transcript = self.tmpdir / "transcript.jsonl"
        self.session_id = "s1"
        self.cwd = "/tmp/myproj"

    def tearDown(self):
        self._tmp.cleanup()

    def make_payload(self, **overrides):
        return {
            "hook_event_name": "Stop",
            "session_id": overrides.get("session_id", self.session_id),
            "cwd": overrides.get("cwd", self.cwd),
            "transcript_path": str(overrides.get("transcript_path", self.transcript)),
        }

    def run_hook(self, payload):
        from analyzer.rescan.assistant_usage import handle_stop
        handle_stop(payload, data_file=self.usage_file)

    def assistant_usage_events(self):
        return [e for e in _read_events(self.usage_file)
                if e.get("event_type") == "assistant_usage"]


class TestStopHookEmitsAssistantUsage(_BaseFixture):
    def test_main_transcript_assistant_message_recorded(self):
        _write_jsonl(self.transcript, [
            _user_record("2026-05-01T10:00:00.000Z"),
            _assistant_record("msg_1", "2026-05-01T10:00:01.000Z",
                              input_tokens=1234, output_tokens=567,
                              cache_read_input_tokens=89,
                              cache_creation_input_tokens=10),
        ])
        self.run_hook(self.make_payload())
        au = self.assistant_usage_events()
        self.assertEqual(len(au), 1)
        ev = au[0]
        self.assertEqual(ev["source"], "main")
        self.assertEqual(ev["session_id"], "s1")
        self.assertEqual(ev["project"], "myproj")
        self.assertEqual(ev["message_id"], "msg_1")
        self.assertEqual(ev["model"], "claude-sonnet-4-6")
        self.assertEqual(ev["input_tokens"], 1234)
        self.assertEqual(ev["output_tokens"], 567)
        self.assertEqual(ev["cache_read_tokens"], 89)
        self.assertEqual(ev["cache_creation_tokens"], 10)

    def test_synthetic_message_recorded_as_is(self):
        """`<synthetic>` は記録し、集計側で除く (Issue #149)"""
        _write_jsonl(self.transcript, [
            _assistant_record("syn_1", "2026-05-01T10:00:01.000Z", model="<synthetic>",
                              input_tokens=0, output_tokens=0),
        ])
        self.run_hook(self.make_payload())
        self.assertEqual([ev["model"] for ev in self.assistant_usage_events()], ["<synthetic>"])

    def test_user_records_ignored(self):
        _write_jsonl(self.transcript, [
            _user_record("2026-05-01T10:00:00.000Z"),
            _user_record("2026-05-01T10:00:01.000Z"),
        ])
        self.run_hook(self.make_payload())
        self.assertEqual(self.assistant_usage_events(), [])

    def test_assistant_without_usage_skipped(self):
        # message.usage 欠損の record (cancelled / streaming 不完全) は drop
        _write_jsonl(self.transcript, [
            _assistant_record("msg_ok", "2026-05-01T10:00:01.000Z"),
            {"timestamp": "2026-05-01T10:00:02.000Z",
             "message": {"role": "assistant", "id": "msg_no_usage",
                         "model": "claude-sonnet-4-6", "content": []}},
        ])
        self.run_hook(self.make_payload())
        au = self.assistant_usage_events()
        self.assertEqual(len(au), 1)
        self.assertEqual(au[0]["message_id"], "msg_ok")

    def test_missing_transcript_no_emit(self):
        # transcript_path が存在しない (Stop 時にまだ flush されてない / pristine session)
        # → silent skip、usage.jsonl を作らない / エラー出さない
        payload = self.make_payload(transcript_path=self.tmpdir / "does_not_exist.jsonl")
        self.run_hook(payload)
        self.assertEqual(self.assistant_usage_events(), [])


class TestSubagentTranscriptCollected(_BaseFixture):
    def test_per_subagent_transcript_picked_up(self):
        _write_jsonl(self.transcript, [_user_record("2026-05-01T10:00:00.000Z")])
        sa_dir = self.transcript.with_suffix("") / "subagents"
        sa_file = sa_dir / "agent-AGENT_1.jsonl"
        _write_jsonl(sa_file, [
            _assistant_record("msg_sa_1", "2026-05-01T10:01:00.000Z",
                              model="claude-haiku-4-5"),
        ])
        # 有効な subagent_stop (Issue #93 filter rule pass) を usage.jsonl に事前注入
        _write_jsonl(self.usage_file, [
            _stop_event(session_id="s1", agent_id="AGENT_1", agent_type="Explore"),
        ])
        self.run_hook(self.make_payload())
        au = self.assistant_usage_events()
        self.assertEqual(len(au), 1)
        self.assertEqual(au[0]["source"], "subagent")
        self.assertEqual(au[0]["message_id"], "msg_sa_1")
        self.assertEqual(au[0]["model"], "claude-haiku-4-5")

    def test_multiple_subagent_transcripts_processed(self):
        _write_jsonl(self.transcript, [_user_record("2026-05-01T10:00:00.000Z")])
        sa_dir = self.transcript.with_suffix("") / "subagents"
        _write_jsonl(sa_dir / "agent-A1.jsonl",
                     [_assistant_record("msg_a", "2026-05-01T10:01:00.000Z")])
        _write_jsonl(sa_dir / "agent-A2.jsonl",
                     [_assistant_record("msg_b", "2026-05-01T10:02:00.000Z")])
        _write_jsonl(self.usage_file, [
            _stop_event(session_id="s1", agent_id="A1", agent_type="Explore"),
            _stop_event(session_id="s1", agent_id="A2", agent_type="general-purpose"),
        ])
        self.run_hook(self.make_payload())
        au = self.assistant_usage_events()
        self.assertEqual(
            sorted(e["message_id"] for e in au),
            ["msg_a", "msg_b"],
        )


class TestSubagentTypeFilterRule(_BaseFixture):
    """Issue #93: subagent_type == "" は orphan / メインスレッド誤発火。除外する。"""

    def test_orphan_subagent_transcript_skipped(self):
        _write_jsonl(self.transcript, [_user_record("2026-05-01T10:00:00.000Z")])
        sa_dir = self.transcript.with_suffix("") / "subagents"
        _write_jsonl(sa_dir / "agent-ORPHAN.jsonl",
                     [_assistant_record("msg_orphan", "2026-05-01T10:01:00.000Z")])
        _write_jsonl(self.usage_file, [
            _stop_event(session_id="s1", agent_id="ORPHAN", agent_type=""),  # 空 type
        ])
        self.run_hook(self.make_payload())
        self.assertEqual(self.assistant_usage_events(), [])

    def test_no_subagent_stop_means_skip(self):
        # transcript file は存在するが subagent_stop 観測なし → 安全側で skip
        _write_jsonl(self.transcript, [_user_record("2026-05-01T10:00:00.000Z")])
        sa_dir = self.transcript.with_suffix("") / "subagents"
        _write_jsonl(sa_dir / "agent-UNKNOWN.jsonl",
                     [_assistant_record("msg_u", "2026-05-01T10:01:00.000Z")])
        # usage.jsonl 空
        self.run_hook(self.make_payload())
        self.assertEqual(self.assistant_usage_events(), [])


class TestAgentIdsKnownWithoutStop(_BaseFixture):
    """Issue #141: SubagentStop が届かない / まだ届いていない subagent の usage を取りこぼさない。"""

    AGENT = "ad0bcda7e68431379"

    def setUp(self):
        super().setUp()
        _write_jsonl(self.transcript, [_user_record("2026-05-01T10:00:00.000Z")])
        self.agent_transcript = (
            self.transcript.with_suffix("") / "subagents" / f"agent-{self.AGENT}.jsonl"
        )
        _write_jsonl(self.agent_transcript,
                     [_assistant_record("msg_1", "2026-05-01T10:01:00.000Z")])

    def _record_event(self, event_type, agent_type, session_id="s1"):
        _write_jsonl(self.usage_file, [{
            "event_type": event_type, "session_id": session_id, "subagent_id": self.AGENT,
            "subagent_type": agent_type, "timestamp": "2026-05-01T10:01:30+00:00",
        }])

    def _message_ids(self):
        return [e["message_id"] for e in self.assistant_usage_events()]

    def test_web_fetch_known_only_from_post_tool_use(self):
        self._record_event("subagent_start", "web-fetch")
        self.run_hook(self.make_payload())
        self.assertEqual(self._message_ids(), ["msg_1"])

    def test_running_subagent_known_only_from_subagent_start(self):
        self._record_event("subagent_lifecycle_start", "Explore")
        self.run_hook(self.make_payload())
        self.assertEqual(self._message_ids(), ["msg_1"])

    def test_untyped_agent_is_still_excluded(self):
        for event_type in ("subagent_start", "subagent_lifecycle_start", "subagent_stop"):
            with self.subTest(event_type=event_type):
                self._record_event(event_type, "")
                self.run_hook(self.make_payload())
                self.assertEqual(self._message_ids(), [])

    def test_agent_of_another_session_is_excluded(self):
        self._record_event("subagent_start", "Explore", session_id="other")
        self.run_hook(self.make_payload())
        self.assertEqual(self._message_ids(), [])

    def test_messages_written_after_stop_are_recorded_at_session_end(self):
        self._record_event("subagent_start", "Explore")
        self.run_hook(self.make_payload())
        with self.agent_transcript.open("a", encoding="utf-8") as f:
            f.write(json.dumps(_assistant_record("msg_2", "2026-05-01T10:05:00.000Z")) + "\n")
        self.run_hook({**self.make_payload(), "hook_event_name": "SessionEnd", "reason": "other"})
        self.assertEqual(self._message_ids(), ["msg_1", "msg_2"])


class TestTranscriptBeingWritten(_BaseFixture):
    """Issue #141: 末尾が書きかけでも、書き終わった message は記録し、残りは次回に拾う。"""

    def test_truncated_last_line(self):
        done = json.dumps(_assistant_record("m1", "2026-05-01T10:00:00.000Z")).encode()
        record = _assistant_record("m2", "2026-05-01T10:00:01.000Z")
        record["message"]["content"] = [{"type": "text", "text": "あ"}]
        last = json.dumps(record, ensure_ascii=False).encode()
        inside_character = last.index("あ".encode()) + 1
        for cut in (10, inside_character):
            with self.subTest(cut=cut):
                self.usage_file.unlink(missing_ok=True)
                self.transcript.write_bytes(done + b"\n" + last[:cut])
                self.run_hook(self.make_payload())
                self.assertEqual([e["message_id"] for e in self.assistant_usage_events()], ["m1"])
                self.transcript.write_bytes(done + b"\n" + last + b"\n")
                self.run_hook(self.make_payload())
                self.assertEqual(
                    [e["message_id"] for e in self.assistant_usage_events()], ["m1", "m2"])


class TestMessageWrittenOnSeveralLines(_BaseFixture):
    """Issue #162: 同じ message の行が複数あれば、最後の行の usage を 1 件だけ記録する。"""

    PARTIAL = _assistant_record("m1", "2026-05-01T10:00:00.000Z", output_tokens=1)
    FINAL = _assistant_record("m1", "2026-05-01T10:00:02.000Z", output_tokens=500,
                              cache_creation_input_tokens=10,
                              cache_creation={"ephemeral_1h_input_tokens": 7},
                              service_tier="standard", inference_geo="us", speed="standard")

    def _record(self, *records):
        _write_jsonl(self.transcript, list(records))
        self.run_hook(self.make_payload())
        return self.assistant_usage_events()

    def test_usage_of_the_last_line_is_recorded(self):
        [event] = self._record(self.PARTIAL, self.FINAL)
        self.assertEqual(
            {key: event[key] for key in ("output_tokens", "cache_creation_tokens",
                                         "cache_creation_1h_tokens", "service_tier",
                                         "inference_geo", "speed")},
            {"output_tokens": 500, "cache_creation_tokens": 10, "cache_creation_1h_tokens": 7,
             "service_tier": "standard", "inference_geo": "us", "speed": "standard"})

    def test_time_and_order_of_the_first_line_are_kept(self):
        other = _assistant_record("m2", "2026-05-01T10:00:01.000Z")
        self.assertEqual(
            [(e["message_id"], e["timestamp"], e["output_tokens"])
             for e in self._record(self.PARTIAL, other, self.FINAL)],
            [("m1", "2026-05-01T10:00:00+00:00", 500), ("m2", "2026-05-01T10:00:01+00:00", 50)])

    def test_later_line_without_valid_usage_does_not_replace(self):
        def with_usage(usage):
            return {**self.FINAL, "message": {**self.FINAL["message"], "usage": usage}}

        invalid_lines = {
            "usage なし": with_usage(None),
            "空の usage": with_usage({}),
            "output_tokens が null": with_usage({"input_tokens": 1, "output_tokens": None}),
            "output_tokens が文字列": with_usage({"input_tokens": 1, "output_tokens": "x"}),
            "timestamp が不正": {**self.PARTIAL, "timestamp": "broken"},
        }
        for label, line in invalid_lines.items():
            with self.subTest(label):
                self.usage_file.unlink(missing_ok=True)
                self.assertEqual(
                    [e["output_tokens"] for e in self._record(self.PARTIAL, self.FINAL, line)], [500])

    def test_line_with_unreadable_tokens_is_skipped(self):
        def with_token(record, key, value):
            message = record["message"]
            return {**record, "message": {**message, "usage": {**message["usage"], key: value}}}

        other = _assistant_record("m2", "2026-05-01T10:00:03.000Z")
        for key in ("input_tokens", "output_tokens",
                    "cache_read_input_tokens", "cache_creation_input_tokens"):
            for value in ("broken", {"n": 1}, "", [], {}, False, True, "0", "5", 0.0, 0.5, 5.0):
                broken = with_token(self.FINAL, key, value)
                for label, lines, expected in (
                    ("読めた行の後", [self.PARTIAL, broken, other], [("m1", 1), ("m2", 50)]),
                    ("読めた行の前", [broken, self.FINAL, other], [("m1", 500), ("m2", 50)]),
                    ("その行だけ", [broken, other], [("m2", 50)]),
                ):
                    with self.subTest(label, key=key, value=value):
                        self.usage_file.unlink(missing_ok=True)
                        self.assertEqual(
                            [(e["message_id"], e["output_tokens"]) for e in self._record(*lines)],
                            expected)

    def test_missing_null_and_zero_tokens_are_read_as_zero(self):
        for label, tokens in (("欠損", {}), ("null", {"input_tokens": None}), ("0", {"input_tokens": 0})):
            with self.subTest(label):
                self.usage_file.unlink(missing_ok=True)
                record = {**self.FINAL, "message": {
                    **self.FINAL["message"], "usage": {"output_tokens": 500, **tokens}}}
                [event] = self._record(self.PARTIAL, record)
                self.assertEqual((event["input_tokens"], event["output_tokens"]), (0, 500))

    def test_partial_line_alone_is_recorded_and_never_updated(self):
        self.assertEqual([e["output_tokens"] for e in self._record(self.PARTIAL)], [1])
        self.assertEqual([e["output_tokens"] for e in self._record(self.PARTIAL, self.FINAL)], [1])

    def test_subagent_transcript(self):
        _write_jsonl(self.usage_file, [
            _stop_event(session_id="s1", agent_id="X", agent_type="Explore")])
        _write_jsonl(self.transcript.with_suffix("") / "subagents" / "agent-X.jsonl",
                     [self.PARTIAL, self.FINAL])
        self.assertEqual(
            [(e["source"], e["output_tokens"]) for e in self._record()], [("subagent", 500)])


class TestConcurrentHooks(_BaseFixture):
    """Stop と SessionEnd が重なっても、同じ message は 1 件だけ記録する。"""

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"USAGE_JSONL_LOCK": str(self.tmpdir / "usage.lock")})
        env.start()
        self.addCleanup(env.stop)
        _write_jsonl(self.usage_file, [{"event_type": "session_start", "session_id": "s1"}])
        _write_jsonl(self.transcript, [
            _assistant_record(f"m{i}", f"2026-05-01T10:00:0{i}.000Z") for i in range(5)
        ])

    def _call_before_reading_transcript(self, action):
        """既存の記録を読み終えてから追記するまでの間に action を挟む。"""
        from analyzer.rescan import assistant_usage
        extract = assistant_usage._extract_assistant_usage

        def act_then_extract(*args, **kwargs):
            action()
            return extract(*args, **kwargs)

        return mock.patch.object(assistant_usage, "_extract_assistant_usage", act_then_extract)

    def _message_ids(self):
        return sorted(e["message_id"] for e in self.assistant_usage_events())

    def test_overlapping_hooks_record_each_message_once(self):
        # 両者が既存の記録を読み終えるまで、どちらも追記に進めない
        both_have_read = threading.Barrier(2, timeout=30)
        errors = []

        def run(event_name):
            try:
                self.run_hook({**self.make_payload(), "hook_event_name": event_name})
            except Exception as e:  # pylint: disable=broad-except
                errors.append(e)

        with self._call_before_reading_transcript(both_have_read.wait):
            hooks = [threading.Thread(target=run, args=(name,)) for name in ("Stop", "SessionEnd")]
            for hook in hooks:
                hook.start()
            for hook in hooks:
                hook.join(timeout=60)
        self.assertEqual(errors, [])
        self.assertEqual(self._message_ids(), ["m0", "m1", "m2", "m3", "m4"])

    def test_file_replaced_by_archive_before_append(self):
        # archive は os.replace で差し替えるので、読み終えた位置は新しい file では意味を持たない
        def record_then_archive():
            padding = {"event_type": "session_start", "session_id": "x" * 500}
            replacement = self.tmpdir / "usage.tmp"
            _write_jsonl(replacement, [
                {"event_type": "assistant_usage", "session_id": "s1", "message_id": "m0"},
                padding,
            ])
            os.replace(replacement, self.usage_file)

        with self._call_before_reading_transcript(record_then_archive):
            self.run_hook(self.make_payload())
        self.assertEqual(self._message_ids(), ["m0", "m1", "m2", "m3", "m4"])

    def test_line_completed_after_first_read(self):
        # 他の hook の追記を途中まで読んだ場合、その行は lock の中で読み直す
        line = json.dumps({"event_type": "assistant_usage", "session_id": "s1", "message_id": "m0"})
        with self.usage_file.open("a", encoding="utf-8") as f:
            f.write(line[:20])

        def finish_line():
            with self.usage_file.open("a", encoding="utf-8") as f:
                f.write(line[20:] + "\n")

        with self._call_before_reading_transcript(finish_line):
            self.run_hook(self.make_payload())
        self.assertEqual(self._message_ids(), ["m0", "m1", "m2", "m3", "m4"])

    def test_message_recorded_by_another_session_before_append(self):
        # fork 元と fork 先の Stop が重なり、fork 元が先に書いた場合 (Issue #158)
        def other_session_records():
            with self.usage_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "event_type": "assistant_usage", "session_id": "origin", "message_id": "m0",
                }) + "\n")

        with self._call_before_reading_transcript(other_session_records):
            self.run_hook(self.make_payload())
        self.assertEqual(self._message_ids(), ["m0", "m1", "m2", "m3", "m4"])


class TestUnreadableUsageLog(_BaseFixture):
    def test_nothing_is_recorded_and_the_stop_hook_stays_silent(self):
        # directory は、どの OS でも読み取りが OSError (FileNotFoundError 以外) になる
        self.usage_file.unlink(missing_ok=True)
        self.usage_file.mkdir()
        _write_jsonl(self.transcript, [_assistant_record("m1", "2026-05-01T10:00:00.000Z")])
        hook = Path(__file__).resolve().parents[1] / "hooks" / "record_assistant_usage.py"
        result = subprocess.run(
            [sys.executable, str(hook)], input=json.dumps(self.make_payload()),
            capture_output=True, text=True,
            env={**os.environ, "USAGE_JSONL": str(self.usage_file)},
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))


class TestDedupByMessageId(_BaseFixture):
    def test_double_invocation_no_duplicate(self):
        _write_jsonl(self.transcript, [
            _assistant_record("msg_x", "2026-05-01T10:00:01.000Z"),
        ])
        self.run_hook(self.make_payload())
        self.run_hook(self.make_payload())
        self.assertEqual(len(self.assistant_usage_events()), 1)

    def test_main_and_subagent_share_message_id_first_wins(self):
        _write_jsonl(self.transcript, [
            _assistant_record("msg_shared", "2026-05-01T10:00:00.000Z"),
        ])
        sa_dir = self.transcript.with_suffix("") / "subagents"
        _write_jsonl(sa_dir / "agent-X.jsonl",
                     [_assistant_record("msg_shared", "2026-05-01T10:00:00.000Z")])
        _write_jsonl(self.usage_file, [
            _stop_event(session_id="s1", agent_id="X", agent_type="Explore"),
        ])
        self.run_hook(self.make_payload())
        au = self.assistant_usage_events()
        self.assertEqual(len(au), 1)
        # main 経路を先に処理 → source="main" が first-wins
        self.assertEqual(au[0]["source"], "main")


class TestForkedSession(_BaseFixture):
    """Issue #158: fork 先の transcript に写された fork 元の message は、1 回だけ記録する。"""

    def setUp(self):
        super().setUp()
        history = [
            _assistant_record("m1", "2026-05-01T10:00:01.000Z"),
            _assistant_record("m2", "2026-05-01T10:00:02.000Z"),
        ]
        self.fork_transcript = self.tmpdir / "fork.jsonl"
        _write_jsonl(self.transcript, history)
        _write_jsonl(self.fork_transcript,
                     history + [_assistant_record("m3", "2026-05-01T10:00:03.000Z")])

    def _run_fork_hook(self):
        self.run_hook(self.make_payload(session_id="fork", transcript_path=self.fork_transcript))

    def _recorded(self):
        return [(e["session_id"], e["message_id"]) for e in self.assistant_usage_events()]

    def test_history_recorded_by_the_original_session_is_not_recorded_again(self):
        self.run_hook(self.make_payload())
        self._run_fork_hook()
        self.assertEqual(self._recorded(), [("s1", "m1"), ("s1", "m2"), ("fork", "m3")])

    def test_history_without_a_record_belongs_to_the_fork(self):
        self._run_fork_hook()
        self.assertEqual(self._recorded(), [("fork", "m1"), ("fork", "m2"), ("fork", "m3")])

    def test_original_session_does_not_record_what_the_fork_recorded(self):
        self._run_fork_hook()
        self.run_hook(self.make_payload())
        self.assertEqual(self._recorded(), [("fork", "m1"), ("fork", "m2"), ("fork", "m3")])


class TestModelSwitchInSession(_BaseFixture):
    def test_per_message_model_pinned(self):
        _write_jsonl(self.transcript, [
            _assistant_record("m1", "2026-05-01T10:00:00.000Z", model="claude-opus-4-7"),
            _assistant_record("m2", "2026-05-01T10:01:00.000Z", model="claude-haiku-4-5"),
            _assistant_record("m3", "2026-05-01T10:02:00.000Z", model="claude-haiku-4-5"),
        ])
        self.run_hook(self.make_payload())
        au = sorted(self.assistant_usage_events(), key=lambda e: e["message_id"])
        self.assertEqual(len(au), 3)
        self.assertEqual(
            [e["model"] for e in au],
            ["claude-opus-4-7", "claude-haiku-4-5", "claude-haiku-4-5"],
        )


class TestCacheCreation1hCaptured(_BaseFixture):
    """Issue #139: cache write の TTL 内訳 (1h 分) を記録する。"""

    def _record_one(self, **kwargs):
        _write_jsonl(self.transcript, [
            _assistant_record("m1", "2026-05-01T10:00:00.000Z",
                              cache_creation_input_tokens=1000, **kwargs),
        ])
        self.run_hook(self.make_payload())
        return self.assistant_usage_events()[0]

    def test_1h_tokens_recorded_as_subset_of_total(self):
        ev = self._record_one(cache_creation={
            "ephemeral_5m_input_tokens": 300, "ephemeral_1h_input_tokens": 700,
        })
        self.assertEqual(ev["cache_creation_tokens"], 1000)
        self.assertEqual(ev["cache_creation_1h_tokens"], 700)

    def test_observed_zero_is_distinct_from_missing_breakdown(self):
        ev = self._record_one(cache_creation={
            "ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 0,
        })
        self.assertEqual(ev["cache_creation_1h_tokens"], 0)

    def test_missing_breakdown_recorded_as_null(self):
        ev = self._record_one()
        self.assertEqual(ev["cache_creation_tokens"], 1000)
        self.assertIsNone(ev["cache_creation_1h_tokens"])

    def test_malformed_breakdown_recorded_as_null(self):
        ev = self._record_one(cache_creation="unexpected")
        self.assertIsNone(ev["cache_creation_1h_tokens"])

    def test_non_numeric_1h_tokens_do_not_stop_other_messages(self):
        for broken in ("abc", "700", [700], {"tokens": 700}, True, float("nan"), float("inf")):
            with self.subTest(broken=broken):
                self.usage_file.unlink(missing_ok=True)
                _write_jsonl(self.transcript, [
                    _assistant_record("m_broken", "2026-05-01T10:00:00.000Z",
                                      cache_creation={"ephemeral_1h_input_tokens": broken}),
                    _assistant_record("m_ok", "2026-05-01T10:00:01.000Z",
                                      cache_creation={"ephemeral_1h_input_tokens": 700}),
                ])
                self.run_hook(self.make_payload())
                self.assertEqual(
                    {e["message_id"]: e["cache_creation_1h_tokens"]
                     for e in self.assistant_usage_events()},
                    {"m_broken": None, "m_ok": 700},
                )


class TestSpeedCaptured(_BaseFixture):
    """Issue #151: fast mode の単価を選ぶため `usage.speed` を記録する。"""

    def _recorded_speeds(self, *speeds):
        self.usage_file.unlink(missing_ok=True)
        _write_jsonl(self.transcript, [
            _assistant_record(f"m{i}", f"2026-05-01T10:00:0{i}.000Z", speed=speed)
            for i, speed in enumerate(speeds)
        ])
        self.run_hook(self.make_payload())
        return [ev["speed"] for ev in self.assistant_usage_events()]

    def test_string_values_recorded_as_is(self):
        # 未知の値も、後から単価を割り当てられるようにそのまま残す
        self.assertEqual(
            self._recorded_speeds("standard", "fast", "turbo"), ["standard", "fast", "turbo"])

    def test_missing_or_null_recorded_as_null(self):
        self.assertEqual(self._recorded_speeds("<unset>", None), [None, None])

    def test_non_string_recorded_as_null_without_stopping_other_messages(self):
        for broken in (1, True, ["fast"], {"mode": "fast"}):
            with self.subTest(broken=broken):
                self.assertEqual(self._recorded_speeds(broken, "fast"), [None, "fast"])


class TestServiceTierCaptured(_BaseFixture):
    def test_service_tier_passthrough(self):
        _write_jsonl(self.transcript, [
            _assistant_record("m1", "2026-05-01T10:00:00.000Z", service_tier="priority"),
            _assistant_record("m2", "2026-05-01T10:01:00.000Z", service_tier="standard"),
            _assistant_record("m3", "2026-05-01T10:02:00.000Z"),  # 欠損
        ])
        self.run_hook(self.make_payload())
        au = sorted(self.assistant_usage_events(), key=lambda e: e["message_id"])
        self.assertEqual(au[0]["service_tier"], "priority")
        self.assertEqual(au[1]["service_tier"], "standard")
        self.assertIsNone(au[2]["service_tier"])

    def test_inference_geo_passthrough(self):
        _write_jsonl(self.transcript, [
            _assistant_record("m1", "2026-05-01T10:00:00.000Z", inference_geo="us-east"),
            _assistant_record("m2", "2026-05-01T10:00:01.000Z"),
        ])
        self.run_hook(self.make_payload())
        au = sorted(self.assistant_usage_events(), key=lambda e: e["message_id"])
        self.assertEqual(au[0]["inference_geo"], "us-east")
        self.assertIsNone(au[1]["inference_geo"])


class TestMissingMessageIdSkipped(_BaseFixture):
    def test_record_without_msg_id_dropped(self):
        _write_jsonl(self.transcript, [
            {"timestamp": "2026-05-01T10:00:00.000Z",
             "message": {"role": "assistant", "model": "claude-sonnet-4-6",
                         "usage": {"input_tokens": 100, "output_tokens": 50},
                         "content": []}},  # no "id"
            _assistant_record("m_ok", "2026-05-01T10:00:01.000Z"),
        ])
        self.run_hook(self.make_payload())
        au = self.assistant_usage_events()
        self.assertEqual(len(au), 1)
        self.assertEqual(au[0]["message_id"], "m_ok")


class TestNaiveTimestampHandled(_BaseFixture):
    def test_naive_timestamp_dropped(self):
        # spec §Step 1: naive timestamp は drop (silent)
        _write_jsonl(self.transcript, [
            {"timestamp": "2026-05-01T10:00:00",  # no Z, no offset
             "message": {"role": "assistant", "id": "m_naive",
                         "model": "claude-sonnet-4-6",
                         "usage": {"input_tokens": 1, "output_tokens": 1},
                         "content": []}},
            _assistant_record("m_ok", "2026-05-01T10:00:01.000Z"),
        ])
        self.run_hook(self.make_payload())
        au = self.assistant_usage_events()
        self.assertEqual(len(au), 1)
        self.assertEqual(au[0]["message_id"], "m_ok")

    def test_unparseable_timestamp_dropped(self):
        _write_jsonl(self.transcript, [
            {"timestamp": "not-a-date",
             "message": {"role": "assistant", "id": "m_bad_ts",
                         "model": "claude-sonnet-4-6",
                         "usage": {"input_tokens": 1, "output_tokens": 1},
                         "content": []}},
            _assistant_record("m_ok", "2026-05-01T10:00:00.000Z"),
        ])
        self.run_hook(self.make_payload())
        au = self.assistant_usage_events()
        self.assertEqual([e["message_id"] for e in au], ["m_ok"])


class TestModuleLevelExports(_BaseFixture):
    def test_extract_assistant_usage_is_module_public(self):
        from analyzer.rescan.assistant_usage import extract_assistant_usage
        self.assertTrue(callable(extract_assistant_usage))

    def test_agent_id_from_filename_is_module_public(self):
        from analyzer.rescan.assistant_usage import agent_id_from_filename
        self.assertEqual(agent_id_from_filename(Path("agent-foo123.jsonl")), "foo123")
        self.assertEqual(agent_id_from_filename(Path("other-foo.jsonl")), "")


class TestSnapshot(_BaseFixture):
    def test_snapshot_has_dedup_keys_and_valid_agent_ids(self):
        from analyzer.rescan.assistant_usage import _read_snapshot
        _write_jsonl(self.usage_file, [
            {"event_type": "assistant_usage", "session_id": "s1",
             "message_id": "m1", "timestamp": "2026-05-01T10:00:00+00:00"},
            {"event_type": "subagent_stop", "session_id": "s1",
             "subagent_id": "agent1", "subagent_type": "Explore",
             "timestamp": "2026-05-01T10:00:01+00:00"},
        ])
        snapshot = _read_snapshot(self.usage_file, "s1")
        self.assertEqual(snapshot.message_keys, {"m1"})
        self.assertEqual(snapshot.valid_agent_ids, {"agent1"})


if __name__ == "__main__":
    unittest.main()
