"""tests/test_dashboard_help_popup.py — Issue #180: help popup を画面内に収める。

80_help_popup.js を Node + DOM stub で動かし、resize 後の popup の左右の位置を検証する。
あわせて、Subagent 起動失敗率の help の文言を検証する (Issue #132)。
"""
# pylint: disable=line-too-long
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from _dashboard_template_loader import load_assembled_template

_HELP_POPUP_JS = Path(__file__).parent.parent / "dashboard" / "template" / "scripts" / "80_help_popup.js"

# popup は button の左右 8px 外側に揃う (20_help_tooltip.css の data-place と同じ)。
_HARNESS = r"""
const cfg = JSON.parse(process.env.CFG);
const attrs = {};
const pop = {
  id: "hp", style: {},
  setAttribute(k, v) { attrs[k] = v; }, getAttribute: (k) => attrs[k] || null, removeAttribute(k) { delete attrs[k]; },
  getBoundingClientRect() {
    const width = Math.min(cfg.popWidth, parseFloat(this.style.maxWidth) || Infinity);
    const left = attrs["data-place"] === "right"
      ? cfg.buttonLeft - 8
      : cfg.buttonLeft + 16 + 8 - width - (parseFloat(this.style.marginRight) || 0);
    return { left, right: left + width, width };
  },
};
let onResize;
globalThis.window = { addEventListener(type, fn) { if (type === "resize") onResize = fn; } };
globalThis.document = {
  documentElement: {}, addEventListener() {},
  querySelectorAll: () => [pop], querySelector: () => ({}),
};
eval(process.env.SCRIPT);
const out = cfg.widths.map(([innerWidth, clientWidth]) => {
  window.innerWidth = innerWidth;
  document.documentElement.clientWidth = clientWidth;
  onResize();
  const { left, right } = pop.getBoundingClientRect();
  return { place: attrs["data-place"], left, right };
});
console.log(JSON.stringify(out));
"""


def _place(*, button_left, pop_width, widths):
    """画面幅を `widths` の順に変え、その都度の popup の位置を返す。

    innerWidth と clientWidth が異なる場合は、幅を (innerWidth, clientWidth) で渡す。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    config = {"buttonLeft": button_left, "popWidth": pop_width,
              "widths": [width if isinstance(width, tuple) else (width, width) for width in widths]}
    result = subprocess.run(
        [node, "-e", _HARNESS],
        env={**os.environ, "SCRIPT": _HELP_POPUP_JS.read_text(encoding="utf-8"), "CFG": json.dumps(config)},
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_popup_fitting_on_right_stays_on_right():
    assert _place(button_left=100, pop_width=280, widths=[1280]) == [{"place": "right", "left": 92, "right": 372}]


def test_popup_fitting_on_left_is_not_shifted():
    # 左端が画面内なら、余白が 8px 未満でも動かさない
    assert _place(button_left=260, pop_width=280, widths=[375]) == [{"place": "left", "left": 4, "right": 284}]


@pytest.mark.parametrize("pop_width, expected_right", [(280, 288), (380, 312)])
def test_popup_fitting_on_neither_side_is_moved_inside(pop_width, expected_right):
    # 380px は画面より広いので、左右 8px の余白を残した幅に縮める
    [placed] = _place(button_left=150, pop_width=pop_width, widths=[320])
    assert (placed["left"], placed["right"]) == (8, expected_right)


@pytest.mark.parametrize("width", [562, 563, 569])
def test_popup_with_narrow_right_margin_stays_on_right_when_left_overflows(width):
    # 左寄せでは左が切れる。右寄せなら余白が 8px 未満でも画面内なので、右寄せのままにする
    assert _place(button_left=190, pop_width=380, widths=[width]) == [{"place": "right", "left": 182, "right": 562}]


def test_popup_is_moved_inside_visible_width_when_inner_width_is_wider():
    # mobile では、はみ出した popup の分だけ innerWidth が clientWidth より広くなる
    [placed] = _place(button_left=96, pop_width=380, widths=[(468, 320)])
    assert (placed["left"], placed["right"]) == (8, 312)


def test_previous_shift_is_cleared_on_recalculation():
    fresh = _place(button_left=150, pop_width=380, widths=[400])
    assert _place(button_left=150, pop_width=380, widths=[320, 400]) == [{"place": "left", "left": 8, "right": 312}, *fresh]
    wide = _place(button_left=150, pop_width=380, widths=[320, 1280])[-1]
    assert wide == {"place": "right", "left": 142, "right": 522}


def test_launch_failure_help_states_what_is_counted():
    """起動失敗率を出す panel の help が、分子・分母・起動後の失敗の扱いを書いている (Issue #132)"""
    template = load_assembled_template()
    body = re.search(r'id="hp-rank-sub".*?<span class="pop-body">(.*?)</span>', template, re.S).group(1)
    assert "PostToolUseFailure(Task|Agent)" in body
    assert "失敗した分" in body and "全呼び出し" in body
    assert "再開" in body
    assert "起動後の失敗は含まない" not in body
    assert "同期実行で文章を出力する前に API エラーで終わったものを含み" in body
    assert "バックグラウンド実行の途中などの失敗は含まない" in body
