"""tests/test_dashboard_cooccurrence_toggle.py — Issue #98: Skill 同時利用マトリクスのトグル。

手動起動分を含む / 除くの切り替えを、main JS を Node + DOM stub で動かして検証する。
"""
# pylint: disable=line-too-long
import json
import os
import re
import shutil
import subprocess

import pytest

from _dashboard_template_loader import load_assembled_template

_INCLUDED = [{"pair": ["/x", "a"], "count": 5}, {"pair": ["a", "b"], "count": 2}]
_LLM_ONLY = [{"pair": ["a", "b"], "count": 2}]

# `steps` を順に実行し、その都度マトリクスの表示を記録する。
_HARNESS = r"""
process.on("unhandledRejection", (e) => { console.error(e); process.exit(1); });
const cfg = JSON.parse(process.env.CFG);
const store = {};
function makeEl(id) {
  if (!store[id]) {
    store[id] = {
      id, textContent: "", innerHTML: "", hidden: false, dataset: {}, style: {}, offsetWidth: 0, _attrs: {},
      classList: { add() {}, remove() {}, contains: () => false, toggle() {} },
      setAttribute(k, v) { this._attrs[k] = v; }, getAttribute(k) { return this._attrs[k] || null; }, removeAttribute() {},
      addEventListener(type, fn) { this["on" + type] = fn; }, removeEventListener() {},
      appendChild() {}, insertBefore() {}, remove() {},
      querySelectorAll: () => [], querySelector: () => null, contains: () => false, closest: () => null,
    };
  }
  return store[id];
}
const buttons = ["include", "exclude"].map((value) => {
  const btn = makeEl("btn-" + value);
  btn.dataset.coocManual = value;
  btn._attrs["aria-pressed"] = String(value === "include");
  return btn;
});
const periodButton = makeEl("btn-7d");
periodButton.dataset.period = "7d";
const hashListeners = [];
let served = cfg.data;
let fetchCount = 0;
let lastUrl = null;
globalThis.window = {
  addEventListener(type, fn) { if (type === "hashchange") hashListeners.push(fn); },
  location: { hash: "" },
};
if (cfg.isStatic) window.__DATA__ = cfg.data;
globalThis.document = {
  body: { dataset: { activePage: "patterns" }, classList: { add() {}, remove() {}, contains: () => false } },
  getElementById: makeEl,
  querySelectorAll: (sel) => {
    if (sel.includes("data-cooc-manual")) return buttons;
    return sel === "#periodToggle button[data-period]" ? [periodButton] : [];
  },
  querySelector: (sel) => sel === "#patterns-cooccurrence tbody" ? makeEl("cooc-tbody") : null,
  createElement: () => makeEl("__el_" + Math.random()),
  createElementNS: () => makeEl("__el_" + Math.random()),
  addEventListener() {},
};
globalThis.fetch = async (url) => { fetchCount += 1; lastUrl = url; return { ok: true, json: async () => served }; };
globalThis.EventSource = undefined;
const settle = () => new Promise((resolve) => setTimeout(resolve, 5));
const actions = {
  click: (value) => { const btn = makeEl("btn-" + value); btn.onclick({ currentTarget: btn }); },
  refresh: (data) => { served = data; return window.__liveDiff.scheduleLoadAndRender(); },
  selectPeriod: (data) => { served = data; periodButton.onclick({ currentTarget: periodButton }); },
  navigate: (page) => { document.body.dataset.activePage = page; hashListeners.forEach((fn) => fn()); },
};
const snapshot = () => ({
  rows: (makeEl("cooc-tbody").innerHTML.match(/aria-label="[^"]*"/g) || []).map((s) => s.slice(12, -1)),
  empty: makeEl("cooc-tbody").innerHTML.includes(">no data<"),
  sub: makeEl("patterns-cooccurrence-sub").textContent,
  pressed: buttons.filter((b) => b._attrs["aria-pressed"] === "true").map((b) => b.dataset.coocManual),
  fetchCount,
  lastUrl,
});
(async () => {
  eval("(async function(){" + process.env.BUNDLE + "})();");
  await settle();
  const out = [snapshot()];
  for (const [name, arg] of cfg.steps) {
    await actions[name](arg);
    await settle();
    out.push(snapshot());
  }
  console.log(JSON.stringify(out));
  process.exit(0);
})();
"""


def _data(included, llm_only, period="all"):
    return {
        "last_updated": "2026-05-01T00:00:00+00:00",
        "skill_cooccurrence": included,
        "skill_cooccurrence_llm_only": llm_only,
        "period_applied": period,
    }


def _run(steps, *, data=None, is_static=False):
    """初回描画後と各 step 後の表示を list で返す。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    template = load_assembled_template()
    bundle = re.search(r"<script>\n\(async function\(\)\{\n(.*)\}\)\(\);\n</script>", template, re.S).group(1)
    config = {"data": data or _data(_INCLUDED, _LLM_ONLY), "steps": steps, "isStatic": is_static}
    result = subprocess.run(
        [node, "-e", _HARNESS],
        env={**os.environ, "BUNDLE": bundle, "CFG": json.dumps(config)},
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


_INCLUDED_ROWS = ["/x ⨉ a: 5 sessions", "a ⨉ b: 2 sessions"]
_LLM_ONLY_ROWS = ["a ⨉ b: 2 sessions"]
_UPDATED_LLM_ONLY = [{"pair": ["a", "c"], "count": 1}]
_UPDATED_LLM_ONLY_ROWS = ["a ⨉ c: 1 sessions"]


class TestCooccurrenceToggleBehavior:
    def test_default_includes_manual_launches(self):
        [initial] = _run([])
        assert initial["rows"] == _INCLUDED_ROWS
        assert initial["sub"] == "2 pairs (top 100)"
        assert initial["pressed"] == ["include"]

    @pytest.mark.parametrize("is_static", [False, True])
    def test_switch_and_back_without_refetch(self, is_static):
        initial, excluded, restored = _run([["click", "exclude"], ["click", "include"]], is_static=is_static)
        assert excluded["rows"] == _LLM_ONLY_ROWS
        assert excluded["sub"] == "1 pairs (top 100)"
        assert excluded["pressed"] == ["exclude"]
        assert restored == initial
        assert initial["fetchCount"] == (0 if is_static else 1)

    def test_empty_state_follows_selection(self):
        initial, excluded = _run([["click", "exclude"]], data=_data(_INCLUDED, []))
        assert not initial["empty"]
        assert excluded["empty"]
        assert excluded["sub"] == "0 pairs (top 100)"

    def test_selection_survives_live_refresh(self):
        *_, after = _run([["click", "exclude"], ["refresh", _data(_INCLUDED, _UPDATED_LLM_ONLY)]])
        assert after["rows"] == _UPDATED_LLM_ONLY_ROWS
        assert after["pressed"] == ["exclude"]

    def test_selection_survives_period_button_click(self):
        *_, after = _run([["click", "exclude"], ["selectPeriod", _data(_INCLUDED, _UPDATED_LLM_ONLY, period="7d")]])
        assert after["lastUrl"] == "/api/data?period=7d"
        assert after["rows"] == _UPDATED_LLM_ONLY_ROWS
        assert after["sub"] == "7d 集計 · 1 pairs (top 100)"
        assert after["pressed"] == ["exclude"]

    def test_selection_survives_refresh_on_another_page(self):
        *_, on_quality, back = _run([
            ["click", "exclude"],
            ["navigate", "quality"],
            ["refresh", _data(_INCLUDED, _UPDATED_LLM_ONLY)],
            ["navigate", "patterns"],
        ])
        assert on_quality["rows"] == _LLM_ONLY_ROWS  # 別ページの表示中は描き直さない
        assert back["rows"] == _UPDATED_LLM_ONLY_ROWS
        assert back["pressed"] == ["exclude"]

    def test_switch_keeps_period_badge(self):
        _, excluded = _run([["click", "exclude"]], data=_data(_INCLUDED, _LLM_ONLY, period="30d"))
        assert excluded["sub"] == "30d 集計 · 1 pairs (top 100)"


class TestCooccurrenceToggleTemplate:
    def _panel(self):
        template = load_assembled_template()
        start = template.index('id="patterns-cooccurrence-panel"')
        return template[start:template.index('id="patterns-projskill-panel"')]

    def test_toggle_buttons_and_default_state(self):
        panel = self._panel()
        assert '<div class="cooc-toggle" id="coocToggle" role="group" aria-label="手動起動の集計">' in panel
        assert '<button type="button" data-cooc-manual="include" aria-pressed="true">手動起動を含む</button>' in panel
        assert '<button type="button" data-cooc-manual="exclude" aria-pressed="false">手動起動を除く</button>' in panel

    def test_toggle_shares_period_toggle_style(self):
        template = load_assembled_template()
        for suffix in ("", " button", " button:hover", ' button[aria-pressed="true"]', " button:focus-visible"):
            assert f".period-toggle{suffix},\n  .cooc-toggle{suffix} {{" in template, suffix
