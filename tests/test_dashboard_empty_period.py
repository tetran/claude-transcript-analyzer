"""tests/test_dashboard_empty_period.py — Issue #179: データの無い期間に切り替えたときの表示。

main JS を Node + DOM stub で動かし、期間トグルの効くページに前の期間の内容が残らないことを検証する。
"""
# pylint: disable=line-too-long
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone

import pytest

from _dashboard_template_loader import load_assembled_template
from dashboard.api import build_dashboard_data

_NOW = datetime(2026, 5, 1, tzinfo=timezone.utc)

# `RESPONSES` を順に描画し、最後に描画された全要素の内容を出力する。
_HARNESS = r"""
process.on("unhandledRejection", (e) => { console.error(e); process.exit(1); });
const store = {};
function makeEl(key, attrs = {}) {
  if (!store[key]) {
    store[key] = {
      innerHTML: "", textContent: "", hidden: false, dataset: {}, style: {}, offsetWidth: 0,
      classList: { add() {}, remove() {}, contains: () => false, toggle() {} },
      setAttribute() {}, getAttribute: (name) => attrs[name] || null, removeAttribute() {},
      addEventListener() {}, removeEventListener() {}, appendChild() {}, contains: () => false, closest: () => null,
      querySelector: (sel) => makeEl(key + " " + sel),
      querySelectorAll: (sel) => sel === "[data-axis]"
        ? ["messages", "cost"].map((axis) => makeEl(key + " " + axis, { "data-axis": axis })) : [],
    };
  }
  return store[key];
}
globalThis.window = { addEventListener() {}, location: { hash: "" } };
globalThis.document = {
  body: { dataset: { activePage: process.env.PAGE }, classList: { add() {}, remove() {}, contains: () => false } },
  getElementById: (id) => makeEl("#" + id),
  querySelector: (sel) => makeEl(sel),
  querySelectorAll: () => [],
  addEventListener() {},
};
globalThis.EventSource = undefined;
const responses = JSON.parse(process.env.RESPONSES);
let served = 0;
globalThis.fetch = async () => ({ json: async () => responses[served++] });
const settle = () => new Promise((resolve) => setTimeout(resolve, 5));
(async () => {
  eval("(async function(){" + process.env.BUNDLE + "})();");
  await settle();
  while (served < responses.length) {
    window.__liveDiff.scheduleLoadAndRender();
    await settle();
  }
  const shown = Object.entries(store).map(([key, el]) => [key, el.innerHTML + el.textContent]);
  console.log(JSON.stringify(Object.fromEntries(shown)));
  process.exit(0);
})();
"""


def _responses():
    common = {"session_id": "s1", "project": "p"}
    events = [
        {"event_type": "session_start", "timestamp": "2026-03-01T10:00:00+00:00", **common},
        {"event_type": "skill_tool", "skill": "a", "timestamp": "2026-03-01T10:01:00+00:00", **common},
        {"event_type": "skill_tool", "skill": "b", "timestamp": "2026-03-02T10:01:00+00:00", **common},
        {"event_type": "subagent_start", "subagent_type": "Explore", "timestamp": "2026-03-02T10:02:00+00:00", **common},
        {"event_type": "assistant_usage", "model": "claude-opus-4-7", "input_tokens": 10, "output_tokens": 5,
         "cache_read_tokens": 0, "cache_creation_tokens": 0, "message_id": "m1",
         "timestamp": "2026-03-02T10:03:00+00:00", **common},
    ]
    return [build_dashboard_data(events, period=period, now=_NOW) for period in ("all", "30d")]


def _render(responses, page):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    bundle = re.search(r"<script>\n\(async function\(\)\{\n(.*)\}\)\(\);\n</script>", load_assembled_template(), re.S).group(1)
    result = subprocess.run(
        [node, "-e", _HARNESS],
        env={**os.environ, "BUNDLE": bundle, "PAGE": page, "RESPONSES": json.dumps(responses)},
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("page, sample_key", [
    ("overview", "#spark"),
    ("patterns", "#patterns-cooccurrence tbody"),
    ("sessions", "#sessionsTable tbody"),
])
def test_empty_period_leaves_nothing_from_previous_period(page, sample_key):
    with_data, empty = _responses()
    shown_after_switch = _render([with_data, empty], page)
    shown_from_start = _render([empty], page)
    assert _render([with_data], page)[sample_key] != shown_from_start.get(sample_key)  # 比較対象が描画されている
    leftovers = {key: text for key, text in shown_after_switch.items() if text != shown_from_start.get(key, "")}
    assert not leftovers


def test_daily_trend_shows_empty_state():
    _, empty = _responses()
    shown = _render([empty], "overview")
    assert re.fullmatch(r"<text [^>]*>no data</text>", shown["#spark"])
    assert shown["#sparkStats"] == ""
    assert shown["#dailySub"] == "30d 集計 · 0 days · 0 active"
