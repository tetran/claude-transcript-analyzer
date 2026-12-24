"""tests/test_verify_session.py — hooks/verify_session.py のテスト"""
import io
import json
import sys
from pathlib import Path

_HOOKS_DIR = Path(__file__).parent.parent / "hooks"
sys.path.insert(0, str(_HOOKS_DIR))

import verify_session as vs  # noqa: E402


# ---- helpers ----

def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def make_transcript_row(row_type: str, session_id: str, cwd: str, content) -> dict:
    return {
        "type": row_type,
        "sessionId": session_id,
        "cwd": cwd,
        "timestamp": "2026-03-01T10:00:00.000Z",
        "message": {"role": row_type, "content": content},
    }


def make_skill_block(skill: str, args: str = "") -> dict:
    return {"type": "tool_use", "name": "Skill", "input": {"skill": skill, "args": args}}


def make_task_block(subagent_type: str, tool_name: str = "Agent") -> dict:
    return {"type": "tool_use", "name": tool_name, "input": {"subagent_type": subagent_type}}


def make_usage_event(event_type: str, session_id: str, **kwargs) -> dict:
    ev = {
        "event_type": event_type,
        "session_id": session_id,
        "timestamp": "2026-03-01T10:05:00+00:00",  # hookの実行時刻（transcript とはズレる）
    }
    ev.update(kwargs)
    return ev


class TestHandleStop:
    def _run(
        self,
        tmp_path: Path,
        session_id: str,
        cwd: str,
        transcript_rows: list[dict],
        usage_events: list[dict],
        alerts_file: Path | None = None,
    ) -> list[dict]:
        transcript_path = tmp_path / f"{session_id}.jsonl"
        write_jsonl(transcript_path, transcript_rows)

        usage_file = tmp_path / "usage.jsonl"
        write_jsonl(usage_file, usage_events)

        if alerts_file is None:
            alerts_file = tmp_path / "health_alerts.jsonl"

        vs.handle_stop(
            session_id=session_id,
            cwd=cwd,
            transcript_path=transcript_path,
            usage_file=usage_file,
            alerts_file=alerts_file,
        )
        return read_jsonl(alerts_file)

    def test_no_alert_when_transcript_and_usage_match(self, tmp_path):
        """正常系: transcript と usage の件数が一致 → health_alerts が空のまま"""
        session_id = "sess-match"
        cwd = "/Users/foo/myapp"

        alerts = self._run(
            tmp_path, session_id, cwd,
            transcript_rows=[
                make_transcript_row("assistant", session_id, cwd, [make_task_block("Explore")]),
            ],
            usage_events=[
                make_usage_event("subagent_start", session_id, subagent_type="Explore"),
            ],
        )
        assert alerts == []

    def test_alert_when_subagent_missing_issue3_scenario(self, tmp_path):
        """Issue #3 再現: transcript に subagent_start 5件、usage に 0件 → アラート記録"""
        session_id = "sess-issue3"
        cwd = "/Users/foo/myapp"

        alerts = self._run(
            tmp_path, session_id, cwd,
            transcript_rows=[
                make_transcript_row("assistant", session_id, cwd,
                                    [make_task_block("Explore")] * 5),
            ],
            usage_events=[],
        )
        assert len(alerts) == 1
        assert alerts[0]["missing_count"] == 5
        assert "subagent_start" in alerts[0]["missing_types"]

    def test_alert_when_slash_command_missing_issue2_scenario(self, tmp_path):
        """Issue #2 再現: transcript に user_slash_command 2件、usage に 0件 → アラート記録"""
        session_id = "sess-issue2"
        cwd = "/Users/foo/myapp"
        cmd_content = "<command-name>/patch-release</command-name>"

        alerts = self._run(
            tmp_path, session_id, cwd,
            transcript_rows=[
                make_transcript_row("user", session_id, cwd, cmd_content),
                make_transcript_row("user", session_id, cwd, cmd_content),
            ],
            usage_events=[],
        )
        assert len(alerts) == 1
        assert alerts[0]["missing_count"] == 2
        assert "user_slash_command" in alerts[0]["missing_types"]

    def test_no_alert_when_transcript_not_found(self, tmp_path):
        """トランスクリプトが存在しない場合 → サイレント終了"""
        session_id = "sess-notfound"
        cwd = "/Users/foo/myapp"

        usage_file = tmp_path / "usage.jsonl"
        usage_file.write_text("", encoding="utf-8")
        alerts_file = tmp_path / "health_alerts.jsonl"

        transcript_path = tmp_path / f"{session_id}.jsonl"  # ファイルは作らない
        vs.handle_stop(
            session_id=session_id,
            cwd=cwd,
            transcript_path=transcript_path,
            usage_file=usage_file,
            alerts_file=alerts_file,
        )
        assert read_jsonl(alerts_file) == []

    def test_one_alert_per_session_even_when_count_grows(self, tmp_path):
        """設計仕様: missing_count が増えても同一セッション・同一タイプには2件目を出さない。

        1セッション1アラート設計を意図的に採用。
        ターンごとに件数が増えてもアラートは最初の1件のみ記録する。
        """
        session_id = "sess-grow"
        cwd = "/Users/foo/myapp"
        transcript_path = tmp_path / f"{session_id}.jsonl"
        usage_file = tmp_path / "usage.jsonl"
        usage_file.write_text("", encoding="utf-8")
        alerts_file = tmp_path / "health_alerts.jsonl"

        # 1回目: subagent_start が 1件不足
        write_jsonl(transcript_path, [
            make_transcript_row("assistant", session_id, cwd, [make_task_block("Explore")]),
        ])
        vs.handle_stop(session_id, cwd, transcript_path=transcript_path,
                       usage_file=usage_file, alerts_file=alerts_file)

        assert len(read_jsonl(alerts_file)) == 1
        assert read_jsonl(alerts_file)[0]["missing_count"] == 1

        # 2回目: 同セッションで追加の turn が来て missing_count が 3 に増えた
        write_jsonl(transcript_path, [
            make_transcript_row("assistant", session_id, cwd,
                                [make_task_block("Explore")] * 3),
        ])
        vs.handle_stop(session_id, cwd, transcript_path=transcript_path,
                       usage_file=usage_file, alerts_file=alerts_file)

        # 2件目は出ない（1セッション1アラート設計）
        alerts = read_jsonl(alerts_file)
        assert len(alerts) == 1

    def test_no_duplicate_alert_on_repeated_calls(self, tmp_path):
        """同セッションで2回呼ばれても重複アラートを出さない"""
        session_id = "sess-dup"
        cwd = "/Users/foo/myapp"
        transcript_path = tmp_path / f"{session_id}.jsonl"
        write_jsonl(transcript_path, [
            make_transcript_row("assistant", session_id, cwd, [make_task_block("Explore")]),
        ])

        usage_file = tmp_path / "usage.jsonl"
        usage_file.write_text("", encoding="utf-8")
        alerts_file = tmp_path / "health_alerts.jsonl"

        vs.handle_stop(session_id, cwd, transcript_path=transcript_path,
                       usage_file=usage_file, alerts_file=alerts_file)
        vs.handle_stop(session_id, cwd, transcript_path=transcript_path,
                       usage_file=usage_file, alerts_file=alerts_file)

        alerts = read_jsonl(alerts_file)
        assert len(alerts) == 1

    def test_alert_contains_required_fields(self, tmp_path):
        """アラートに timestamp, session_id, missing_count, missing_types が含まれる"""
        session_id = "sess-fields"
        cwd = "/Users/foo/myapp"

        alerts = self._run(
            tmp_path, session_id, cwd,
            transcript_rows=[
                make_transcript_row("assistant", session_id, cwd, [make_task_block("Plan")]),
            ],
            usage_events=[],
        )
        assert len(alerts) == 1
        alert = alerts[0]
        assert "timestamp" in alert
        assert alert["session_id"] == session_id
        assert "missing_count" in alert
        assert "missing_types" in alert
        assert isinstance(alert["missing_types"], list)

    # ---- Issue #51: actionable fields ----

    def test_alert_includes_kind_and_project_and_cwd(self, tmp_path):
        """Issue #51: kind / project / cwd が記録され「どこで起きたか」即座に分かる。"""
        session_id = "sess-issue51-kind"
        cwd = "/Users/foo/myapp"

        alerts = self._run(
            tmp_path, session_id, cwd,
            transcript_rows=[
                make_transcript_row("assistant", session_id, cwd, [make_task_block("Plan")]),
            ],
            usage_events=[],
        )
        assert len(alerts) == 1
        a = alerts[0]
        assert a["kind"] == "transcript_mismatch"
        assert a["project"] == "myapp"  # basename of cwd
        assert a["cwd"] == cwd

    def test_alert_includes_transcript_path(self, tmp_path):
        """Issue #51: 該当トランスクリプトのフルパスが記録される (= 直接開ける)。"""
        session_id = "sess-issue51-path"
        cwd = "/Users/foo/myapp"

        alerts = self._run(
            tmp_path, session_id, cwd,
            transcript_rows=[
                make_transcript_row("assistant", session_id, cwd, [make_task_block("Plan")]),
            ],
            usage_events=[],
        )
        assert len(alerts) == 1
        assert alerts[0]["transcript_path"] == str(tmp_path / f"{session_id}.jsonl")

    def test_alert_includes_missing_samples_per_type(self, tmp_path):
        """Issue #51: 欠損 type ごとに transcript_count / usage_count / delta が分かる。

        actionability: 「skill_tool が 1 件欠けた」だけでなく
        「transcript には 3 件あったが usage には 2 件しかない」と即座に分かる。
        """
        session_id = "sess-issue51-samples"
        cwd = "/Users/foo/myapp"

        alerts = self._run(
            tmp_path, session_id, cwd,
            transcript_rows=[
                # transcript: skill_tool 3 件 + subagent_start 2 件
                make_transcript_row("assistant", session_id, cwd,
                                    [make_skill_block("commit")] * 3),
                make_transcript_row("assistant", session_id, cwd,
                                    [make_task_block("Explore")] * 2),
            ],
            usage_events=[
                make_usage_event("session_start", session_id, timestamp="2026-03-01T09:59:00+00:00"),
                # usage: skill_tool 2 件 (1 件不足) + subagent_start 0 件 (2 件不足)
                make_usage_event("skill_tool", session_id, skill="commit", args=""),
                make_usage_event("skill_tool", session_id, skill="commit", args=""),
            ],
        )
        assert len(alerts) == 1
        samples = alerts[0]["missing_samples"]
        assert isinstance(samples, list)
        # samples は missing_types と同じ集合
        sample_types = {s["event_type"] for s in samples}
        assert sample_types == {"skill_tool", "subagent_start"}
        # 各 sample に delta が入る
        skill_sample = next(s for s in samples if s["event_type"] == "skill_tool")
        assert skill_sample["transcript_count"] == 3
        assert skill_sample["usage_count"] == 2
        assert skill_sample["delta"] == 1
        sub_sample = next(s for s in samples if s["event_type"] == "subagent_start")
        assert sub_sample["transcript_count"] == 2
        assert sub_sample["usage_count"] == 0
        assert sub_sample["delta"] == 2

    def test_project_falls_back_when_cwd_is_empty(self, tmp_path):
        """cwd が空のときも project は空文字 / kind は付く (堅牢性)。"""
        session_id = "sess-issue51-emptycwd"
        cwd = ""  # 空 cwd
        transcript_path = tmp_path / f"{session_id}.jsonl"
        write_jsonl(transcript_path, [
            make_transcript_row("assistant", session_id, cwd, [make_task_block("Plan")]),
        ])
        usage_file = tmp_path / "usage.jsonl"
        write_jsonl(usage_file, [])
        alerts_file = tmp_path / "health_alerts.jsonl"
        vs.handle_stop(
            session_id=session_id, cwd=cwd, transcript_path=transcript_path,
            usage_file=usage_file, alerts_file=alerts_file,
        )
        alerts = read_jsonl(alerts_file)
        assert len(alerts) == 1
        assert alerts[0]["kind"] == "transcript_mismatch"
        # project は空文字でも構わない (落ちないことが大事)
        assert alerts[0]["project"] == ""

    def test_timestamp_difference_does_not_cause_false_positive(self, tmp_path):
        """transcript と usage で timestamp が違っても件数が一致すればアラートなし"""
        session_id = "sess-ts"
        cwd = "/Users/foo/myapp"

        transcript_path = tmp_path / f"{session_id}.jsonl"
        # transcript の timestamp
        row = {
            "type": "assistant",
            "sessionId": session_id,
            "cwd": cwd,
            "timestamp": "2026-03-01T10:00:00.000Z",
            "message": {"content": [make_skill_block("commit")]},
        }
        write_jsonl(transcript_path, [row])

        usage_file = tmp_path / "usage.jsonl"
        # usage の timestamp は hook 実行時刻（ズレがある）
        write_jsonl(usage_file, [
            make_usage_event("skill_tool", session_id,
                             skill="commit", args="", project="myapp",
                             timestamp="2026-03-01T10:00:05+00:00"),
        ])

        alerts_file = tmp_path / "health_alerts.jsonl"
        vs.handle_stop(
            session_id=session_id,
            cwd=cwd,
            transcript_path=transcript_path,
            usage_file=usage_file,
            alerts_file=alerts_file,
        )
        assert read_jsonl(alerts_file) == []

    def test_only_current_session_events_are_compared(self, tmp_path):
        """他のセッションのイベントは照合に含まれない"""
        session_id = "sess-current"
        other_session = "sess-other"
        cwd = "/Users/foo/myapp"

        transcript_path = tmp_path / f"{session_id}.jsonl"
        write_jsonl(transcript_path, [
            make_transcript_row("assistant", session_id, cwd, [make_task_block("Explore")]),
        ])

        usage_file = tmp_path / "usage.jsonl"
        # 別セッションの subagent_start は current セッションの照合に使われない
        write_jsonl(usage_file, [
            make_usage_event("subagent_start", other_session, subagent_type="Explore"),
        ])

        alerts_file = tmp_path / "health_alerts.jsonl"
        vs.handle_stop(
            session_id=session_id,
            cwd=cwd,
            transcript_path=transcript_path,
            usage_file=usage_file,
            alerts_file=alerts_file,
        )
        alerts = read_jsonl(alerts_file)
        assert len(alerts) == 1  # current セッションで 1 件不足


class TestMain:
    def test_exits_cleanly_with_valid_input(self, tmp_path, monkeypatch):
        """有効な入力で正常終了"""
        payload = json.dumps({
            "hook_event_name": "Stop",
            "session_id": "sess-main",
            "cwd": "/Users/foo/myapp",
            "transcript_path": str(tmp_path / "none.jsonl"),
        })
        monkeypatch.setattr("sys.stdin", io.StringIO(payload))
        monkeypatch.setenv("USAGE_JSONL", str(tmp_path / "usage.jsonl"))
        monkeypatch.setenv("HEALTH_ALERTS_JSONL", str(tmp_path / "health_alerts.jsonl"))
        (tmp_path / "usage.jsonl").write_text("", encoding="utf-8")

        # main は例外を発生させない
        vs.main()

    def test_exits_cleanly_with_invalid_json(self, tmp_path, monkeypatch):
        """不正 JSON でも正常終了（クラッシュしない）"""
        monkeypatch.setattr("sys.stdin", io.StringIO("not valid json{{"))
        monkeypatch.setenv("USAGE_JSONL", str(tmp_path / "usage.jsonl"))
        monkeypatch.setenv("HEALTH_ALERTS_JSONL", str(tmp_path / "health_alerts.jsonl"))
        (tmp_path / "usage.jsonl").write_text("", encoding="utf-8")

        vs.main()  # no exception

    def test_exits_cleanly_when_session_id_missing(self, tmp_path, monkeypatch):
        """session_id がない場合でも正常終了"""
        payload = json.dumps({"hook_event_name": "Stop", "cwd": "/Users/foo/myapp"})
        monkeypatch.setattr("sys.stdin", io.StringIO(payload))
        monkeypatch.setenv("USAGE_JSONL", str(tmp_path / "usage.jsonl"))
        monkeypatch.setenv("HEALTH_ALERTS_JSONL", str(tmp_path / "health_alerts.jsonl"))
        (tmp_path / "usage.jsonl").write_text("", encoding="utf-8")

        vs.main()  # no exception


class TestTranscriptLocation:
    """Issue #142: transcript の場所は payload の transcript_path だけで決まる。"""

    def _run_main(self, tmp_path, monkeypatch, payload: dict) -> list[dict]:
        usage_file = tmp_path / "usage.jsonl"
        usage_file.write_text("", encoding="utf-8")
        alerts_file = tmp_path / "health_alerts.jsonl"
        monkeypatch.setattr(vs, "DATA_FILE", usage_file)
        monkeypatch.setattr(vs, "ALERTS_FILE", alerts_file)
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        vs.main()
        return read_jsonl(alerts_file)

    def _write_transcript(self, tmp_path: Path, project_dir: str, cwd: str) -> Path:
        path = tmp_path / "projects" / project_dir / "s1.jsonl"
        write_jsonl(path, [make_transcript_row("assistant", "s1", cwd, [make_task_block("Plan")])])
        return path

    def test_cwd_with_underscore_is_checked(self, tmp_path, monkeypatch):
        cwd = "/Users/foo/my_app"
        path = self._write_transcript(tmp_path, "-Users-foo-my-app", cwd)
        alerts = self._run_main(tmp_path, monkeypatch, {
            "session_id": "s1", "cwd": cwd, "transcript_path": str(path),
        })
        assert [a["transcript_path"] for a in alerts] == [str(path)]

    def test_session_that_changed_cwd_is_checked(self, tmp_path, monkeypatch):
        path = self._write_transcript(tmp_path, "-Users-foo-start", "/Users/foo/start")
        alerts = self._run_main(tmp_path, monkeypatch, {
            "session_id": "s1", "cwd": "/Users/foo/moved", "transcript_path": str(path),
        })
        assert [a["transcript_path"] for a in alerts] == [str(path)]

    def test_missing_transcript_path_warns_without_alert(self, tmp_path, monkeypatch, capsys):
        alerts = self._run_main(tmp_path, monkeypatch, {"session_id": "s1", "cwd": "/Users/foo/app"})
        assert alerts == []
        assert "transcript_path missing" in capsys.readouterr().err

    def test_nonexistent_transcript_warns_without_alert(self, tmp_path, monkeypatch, capsys):
        alerts = self._run_main(tmp_path, monkeypatch, {
            "session_id": "s1", "cwd": "/Users/foo/app",
            "transcript_path": str(tmp_path / "none.jsonl"),
        })
        assert alerts == []
        assert "cannot read transcript" in capsys.readouterr().err

    def test_unreadable_transcript_warns_without_alert(self, tmp_path, monkeypatch, capsys):
        alerts = self._run_main(tmp_path, monkeypatch, {
            "session_id": "s1", "cwd": "/Users/foo/app", "transcript_path": str(tmp_path),
        })
        assert alerts == []
        assert "cannot read transcript" in capsys.readouterr().err

    def test_tail_cut_inside_a_character_is_skipped(self, tmp_path, monkeypatch):
        """書き込み途中で UTF-8 の文字が切れていても、そこまでの行は照合する"""
        path = self._write_transcript(tmp_path, "-Users-foo-app", "/Users/foo/app")
        with path.open("ab") as f:
            f.write('{"type": "user", "message": {"content": "あ'.encode()[:-1])
        alerts = self._run_main(tmp_path, monkeypatch, {
            "session_id": "s1", "cwd": "/Users/foo/app", "transcript_path": str(path),
        })
        assert [a["missing_types"] for a in alerts] == [["subagent_start"]]


class TestEventsHooksCouldNotRecord:
    """Issue #142: hook が記録できたはずのない event を、記録漏れとみなさない。"""

    SESSION = "s1"
    CWD = "/Users/foo/myapp"

    def _alerts(self, tmp_path: Path, transcript_rows: list[dict], usage_events: list[dict]) -> list[dict]:
        transcript_path = tmp_path / "s1.jsonl"
        write_jsonl(transcript_path, transcript_rows)
        usage_file = tmp_path / "usage.jsonl"
        write_jsonl(usage_file, usage_events)
        alerts_file = tmp_path / "health_alerts.jsonl"
        vs.handle_stop(self.SESSION, self.CWD, transcript_path, usage_file, alerts_file)
        return read_jsonl(alerts_file)

    def _row(self, row_type: str, content, timestamp: str = "2026-03-01T10:00:00.000Z", **fields) -> dict:
        return {
            **make_transcript_row(row_type, self.SESSION, self.CWD, content),
            "timestamp": timestamp,
            **fields,
        }

    def _usage(self, event_type: str, timestamp: str = "2026-03-01T09:00:00+00:00", **fields) -> dict:
        return make_usage_event(event_type, self.SESSION, timestamp=timestamp, **fields)

    def test_history_before_the_first_record_is_ignored(self, tmp_path):
        """fork 元の履歴 / プラグイン導入前の履歴 / archive に移った分"""
        alerts = self._alerts(
            tmp_path,
            [self._row("assistant", [make_skill_block("old")], "2026-03-01T08:00:00.000Z")],
            [self._usage("session_start", source="fork")],
        )
        assert alerts == []

    def test_miss_after_the_first_record_is_reported(self, tmp_path):
        alerts = self._alerts(
            tmp_path,
            [
                self._row("assistant", [make_skill_block("old")], "2026-03-01T08:00:00.000Z"),
                self._row("assistant", [make_skill_block("new")], "2026-03-01T10:00:00.000Z"),
            ],
            [self._usage("session_start", source="fork")],
        )
        assert [a["missing_count"] for a in alerts] == [1]

    def test_assistant_usage_does_not_mark_the_start_of_recording(self, tmp_path):
        """assistant_usage の timestamp は hook の実行時刻でなく、transcript からの写し"""
        alerts = self._alerts(
            tmp_path,
            [self._row("assistant", [make_skill_block("old")], "2026-03-01T08:00:00.000Z")],
            [
                self._usage("assistant_usage", "2026-03-01T08:00:00+00:00"),
                self._usage("session_start", source="fork"),
            ],
        )
        assert alerts == []

    def test_synthetic_message_is_not_reported(self, tmp_path):
        """`<synthetic>` の行は、記録の有無にかかわらず記録漏れにならない (Issue #149)"""
        row = self._row("assistant", [{"type": "text", "text": "API Error"}])
        row["message"]["model"] = "<synthetic>"
        recorded = self._usage("assistant_usage", "2026-03-01T10:00:00+00:00", model="<synthetic>")
        for usage in ([], [recorded]):
            assert self._alerts(tmp_path, [row], [self._usage("session_start"), *usage]) == []

    def test_transcript_row_without_timestamp_is_still_checked(self, tmp_path):
        alerts = self._alerts(
            tmp_path,
            [self._row("assistant", [make_skill_block("x")], "")],
            [self._usage("session_start")],
        )
        assert [a["missing_count"] for a in alerts] == [1]

    def test_first_recorded_tool_does_not_hide_a_later_miss(self, tmp_path):
        """transcript は呼び出し時刻、usage は完了後の時刻なので、最初の記録自身が基準より前になる"""
        alerts = self._alerts(
            tmp_path,
            [
                self._row("assistant", [{**make_skill_block("a"), "id": "t1"}], "2026-03-01T10:00:00.000Z"),
                self._row("assistant", [{**make_skill_block("b"), "id": "t2"}], "2026-03-01T10:01:00.000Z"),
            ],
            [self._usage("skill_tool", "2026-03-01T10:00:02+00:00", tool_use_id="t1")],
        )
        assert [(a["missing_types"], a["missing_count"]) for a in alerts] == [(["skill_tool"], 1)]

    def test_agent_running_across_the_first_record_does_not_hide_a_later_miss(self, tmp_path):
        alerts = self._alerts(
            tmp_path,
            [
                self._row("assistant", [
                    {**make_task_block("Plan"), "id": "unrecorded-before-start"},
                    {**make_task_block("Plan"), "id": "running"},
                ], "2026-03-01T10:00:10.000Z"),
                self._row("assistant", [{**make_task_block("Plan"), "id": "lost"}], "2026-03-01T10:03:00.000Z"),
            ],
            [
                self._usage("session_start", "2026-03-01T10:01:00+00:00"),
                self._usage("subagent_start", "2026-03-01T10:02:10+00:00", tool_use_id="running"),
            ],
        )
        assert [(a["missing_types"], a["missing_count"]) for a in alerts] == [(["subagent_start"], 1)]

    def _tool_result(self, tool_use_id: str, content: str, is_error: bool) -> dict:
        return self._row("user", [{
            "type": "tool_result", "tool_use_id": tool_use_id,
            "content": content, "is_error": is_error,
        }])

    def test_tool_call_rejected_before_execution_is_ignored(self, tmp_path):
        """入力の検証エラー / 権限の拒否 / 中断では PostToolUse も PostToolUseFailure も発火しない"""
        alerts = self._alerts(
            tmp_path,
            [
                self._row("assistant", [{**make_skill_block("none"), "id": "t1"}]),
                self._tool_result("t1", "<tool_use_error>Unknown skill: none</tool_use_error>", True),
            ],
            [self._usage("session_start")],
        )
        assert alerts == []

    def test_recorded_failure_does_not_hide_a_miss(self, tmp_path):
        """PostToolUseFailure が記録した失敗は、件数の両側に残る"""
        alerts = self._alerts(
            tmp_path,
            [
                self._row("assistant", [{**make_task_block("no-such-type"), "id": "t1"}]),
                self._tool_result("t1", "Agent type 'no-such-type' not found", True),
                self._row("assistant", [{**make_task_block("Plan"), "id": "t2"}]),
                self._tool_result("t2", "done", False),
            ],
            [
                self._usage("session_start"),
                self._usage("subagent_start", tool_use_id="t1", success=False),
            ],
        )
        assert [(a["missing_types"], a["missing_count"]) for a in alerts] == [(["subagent_start"], 1)]

    def test_successful_call_without_record_is_reported(self, tmp_path):
        alerts = self._alerts(
            tmp_path,
            [
                self._row("assistant", [{**make_skill_block("commit"), "id": "t1"}]),
                self._tool_result("t1", "Launching skill: commit", False),
            ],
            [self._usage("session_start")],
        )
        assert [a["missing_types"] for a in alerts] == [["skill_tool"]]

    def test_local_command_is_ignored(self, tmp_path):
        """/login 等は prompt に展開されず、UserPromptSubmit も UserPromptExpansion も発火しない"""
        command = "<command-name>/login</command-name>\n<command-message>login</command-message>"
        output = "<local-command-stdout>Login successful</local-command-stdout>"
        alerts = self._alerts(
            tmp_path,
            [
                self._row("user", command, uuid="u1"),
                self._row("user", output, uuid="u2", parentUuid="u1"),
            ],
            [self._usage("session_start")],
        )
        assert alerts == []

    def test_command_expanded_into_a_prompt_is_reported(self, tmp_path):
        command = "<command-message>hi</command-message>\n<command-name>/hi</command-name>"
        alerts = self._alerts(
            tmp_path,
            [
                self._row("user", command, uuid="u1"),
                self._row("user", [{"type": "text", "text": "Say hi"}], uuid="u2", parentUuid="u1"),
            ],
            [self._usage("session_start")],
        )
        assert [a["missing_types"] for a in alerts] == [["user_slash_command"]]
