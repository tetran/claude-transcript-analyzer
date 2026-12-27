"""tests/test_dashboard_router.py — Issue #57 マルチページ shell の構造テスト。

dashboard/template.html に以下が入ったかを文字列レベルで検証する:
- 4 タブ nav (Overview / Patterns / Surface / Sessions) + ハッシュ router
- Overview 専用 chrome (h1 + lede + 既存 KPI / 各 panel)
- 全ページ共通の app-footer (conn-status / lastRx)
- 後続 PR (#58〜#62) の placeholder section

hash から表示ページを選ぶ処理は Node で router を動かして検証する。それ以外の JS 実行を伴う動作
(キーボード遷移 / SSE refresh 整合 / ブラウザ戻る進む) は実機で担保する。
"""
# pylint: disable=line-too-long
import json
import os
import re
import shutil
import subprocess

import pytest

from _dashboard_template_loader import load_assembled_template


def _load_template() -> str:
    return load_assembled_template()


def _extract_section(template: str, page: str) -> str:
    """`<section data-page="<page>">` 〜 対応する `</section>` を返す。

    nested section が存在しない前提 (本 issue の構造設計上の不変条件)。
    `data-page="X"` は CSS の attribute selector にも現れるので、
    必ず `<section ...>` の開始タグから始まる本物の section だけを拾う。
    """
    match = re.search(rf'<section\b[^>]*data-page="{re.escape(page)}"[^>]*>', template)
    assert match is not None, f"<section data-page={page!r}> not found"
    section_open = match.start()
    end = template.index('</section>', match.end())
    return template[section_open:end + len('</section>')]


def _extract_footer(template: str) -> str:
    """`<footer class="app-footer">` 〜 `</footer>` を返す。"""
    start = template.index('class="app-footer"')
    footer_open = template.rfind('<footer', 0, start)
    assert footer_open != -1, "footer open tag not found"
    end = template.index('</footer>', start)
    return template[footer_open:end + len('</footer>')]


# ============================================================
#  TestRouterShellStructure (10 tests / proposal-1+4 反映)
# ============================================================
class TestRouterShellStructure:
    def test_template_has_exactly_four_page_nav_links(self):
        """nav は Overview / Patterns / Surface / Sessions の 4 タブだけ (Issue #184 で Quality を削除)"""
        links = re.findall(r'<a href="([^"]*)" data-page-link="([^"]*)"', _load_template())
        assert links == [('#/', 'overview'), ('#/patterns', 'patterns'),
                         ('#/surface', 'surface'), ('#/sessions', 'sessions')]

    def test_template_has_exactly_four_page_sections(self):
        """<section data-page="..."> も nav と同じ 4 ページだけ"""
        pages = re.findall(r'<section data-page="([^"]*)" class="page"', _load_template())
        assert pages == ['overview', 'patterns', 'surface', 'sessions']

    def test_overview_page_contains_existing_widgets(self):
        """Overview section 内に既存 widget の DOM ID が含まれる"""
        template = _load_template()
        overview = _extract_section(template, 'overview')
        for el_id in ['kpiRow', 'skillBody', 'subBody', 'spark', 'stack', 'stackLegend']:
            assert f'id="{el_id}"' in overview, f"id={el_id} missing from Overview section"

    def test_router_javascript_present(self):
        """router 中核 (hashchange listener / data-page-link / aria-current)"""
        template = _load_template()
        assert "addEventListener('hashchange'" in template, "hashchange listener missing"
        assert ("'#/patterns'" in template) or ('"#/patterns"' in template), "patterns route literal missing"
        assert 'data-page-link' in template, "data-page-link selector missing"
        assert 'aria-current' in template, "aria-current attribute missing"

    def test_router_initial_apply_route_call(self):
        """applyRoute(location.hash) は listener 内 + 初期呼び出しで 2 回以上現れる"""
        template = _load_template()
        assert template.count('applyRoute(location.hash)') >= 2, \
            f"applyRoute(location.hash) should appear ≥2 times, got {template.count('applyRoute(location.hash)')}"

    def test_router_hash_table_covers_empty_and_slash(self):
        """空 hash / '#' 単体 / '#/' の 3 経路すべてが overview に map される"""
        template = _load_template()
        assert "'': 'overview'" in template, "empty hash → overview mapping missing"
        assert "'#': 'overview'" in template, "'#' → overview mapping missing"
        assert "'#/': 'overview'" in template, "'#/' → overview mapping missing"

    def test_router_fallback_to_overview(self):
        """未知 hash は applyRoute 内で 'overview' に倒れる"""
        template = _load_template()
        assert "|| 'overview'" in template, "fallback `|| 'overview'` missing"

    def test_body_data_active_page_exposed_for_followups(self):
        """後続 PR (#58〜#62) が page-scoped early-out できる contract"""
        template = _load_template()
        assert 'document.body.dataset.activePage' in template, \
            "body.dataset.activePage assignment missing (后続 PR が触る contract)"

    def test_placeholder_pages_reference_followup_issues(self):
        """各 placeholder section に後続 issue 番号が書かれている (epic 追跡可能性)"""
        template = _load_template()
        for issue_num in ['#58', '#59', '#62']:
            assert issue_num in template, f"placeholder should reference {issue_num}"


_ROUTER_HARNESS = r"""
const pages = ["overview", "patterns", "surface", "sessions"];
const sections = pages.map((page) => ({ dataset: { page }, hidden: false }));
const links = pages.map((page) => ({
  dataset: { pageLink: page }, attrs: {},
  classList: { toggle() {} }, setAttribute(k, v) { this.attrs[k] = v; },
}));
globalThis.window = { addEventListener() {} };
globalThis.location = { hash: process.env.HASH };
globalThis.document = {
  body: { dataset: {} },
  querySelectorAll: (sel) => ({ ".page": sections, "[data-page-link]": links })[sel],
};
eval(process.env.ROUTER);
console.log(JSON.stringify({
  active: document.body.dataset.activePage,
  visible: sections.filter((s) => !s.hidden).map((s) => s.dataset.page),
  current: links.filter((a) => a.attrs["aria-current"] === "page").map((a) => a.dataset.pageLink),
}));
"""


class TestRouterBehavior:
    @pytest.mark.parametrize("hash_, page", [
        ("", "overview"),
        ("#/patterns", "patterns"),
        ("#/surface", "surface"),
        ("#/sessions", "sessions"),
        ("#/quality", "overview"),  # Issue #184 で消したページの古いブックマーク
        ("#/unknown", "overview"),
    ])
    def test_hash_selects_page(self, hash_, page):
        node = shutil.which("node")
        if node is None:
            pytest.skip("node not available")
        router = re.search(r"\(function\(\)\{\n  const HASH_TO_PAGE.*?\n\}\)\(\);", _load_template(), re.S).group(0)
        result = subprocess.run(
            [node, "-e", _ROUTER_HARNESS], env={**os.environ, "ROUTER": router, "HASH": hash_},
            capture_output=True, text=True, encoding="utf-8", timeout=10, check=False,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {"active": page, "visible": [page], "current": [page]}


# ============================================================
#  TestPagePanelSpacing — Issue #71: Overview 以外のページで panel 間マージンを
#  CSS で確保する (Overview は inline style + .two-up gap で既に間隔がある)。
# ============================================================
class TestPagePanelSpacing:
    def test_page_panel_adjacent_sibling_has_margin_top(self):
        """連続する .panel 要素の間にマージンを入れる CSS rule が存在する"""
        css = re.search(r"<style>(.*?)</style>", _load_template(), re.S).group(1)
        assert '.page > .panel + .panel' in css, "panel 間マージン CSS rule が未定義 (Issue #71)"


# ============================================================
#  TestCommonShell (4 tests)
# ============================================================
class TestCommonShell:
    def test_conn_status_in_app_footer(self):
        """接続バッジは全ページ共通の app-footer に含まれる"""
        template = _load_template()
        footer = _extract_footer(template)
        assert 'id="connStatus"' in footer, "conn-status should be in app-footer"

    def test_last_rx_in_app_footer(self):
        """最終更新タイムスタンプも app-footer"""
        template = _load_template()
        footer = _extract_footer(template)
        assert 'id="lastRx"' in footer, "lastRx should be in app-footer"

    def test_session_value_removed_from_app_footer(self):
        """Issue #114: footer の sessVal は削除 (kpi-sess が period 連動で唯一の session 数表示)."""
        template = _load_template()
        footer = _extract_footer(template)
        assert 'id="sessVal"' not in footer, "sessVal should be removed from app-footer (Issue #114)"

    def test_app_footer_meta_items_count_after_sessVal_removal(self):
        """Issue #114 drift guard: footer .meta 内の class="meta-item" は exactly 1 (lastRx のみ).
        conn-status は別 class なので除外。"""
        template = _load_template()
        footer = _extract_footer(template)
        count = footer.count('class="meta-item"')
        assert count == 1, \
            f"Footer should have 1 meta-item (lastRx only) post-#114; conn-status uses class=conn-status. Got {count}"

    def test_page_nav_outside_all_page_sections(self):
        """nav は <section data-page=...> の外 (= 全ページ共通の頂部)"""
        template = _load_template()
        nav_pos = template.index('class="page-nav"')
        first_section_pos = template.index('data-page="overview"')
        assert nav_pos < first_section_pos, "page-nav should appear before any data-page section"


# ============================================================
#  TestBackwardCompatibility (2 tests)
# ============================================================
class TestBackwardCompatibility:
    """Overview section が従来の DOM ID を保ち、loadAndRender / static export が壊れない"""

    def test_existing_widget_ids_preserved(self):
        """v0.6.2 までの ID 18 個は破壊せず維持"""
        template = _load_template()
        # 注意: ここは Overview section に閉じ込められた ID も含む。
        # template 全体に存在することだけ確認 (DOM 階層は別テスト)。
        for el_id in [
            'kpiRow', 'skillBody', 'subBody', 'spark', 'sparkStats',
            'stack', 'stackLegend', 'connStatus', 'lastRx',
            'ledeEvents', 'ledeDays', 'ledeProjects',
            'skillSub', 'subSub', 'dailySub', 'projSub',
            'dataTooltip',
        ]:
            assert f'id="{el_id}"' in template, f"existing widget id={el_id} missing (regression)"

    def test_window_data_fallback_still_works(self):
        """static export 経路: window.__DATA__ は fetch より先に参照される"""
        template = _load_template()
        window_data_pos = template.index('window.__DATA__')
        # Issue #85: fetch URL に period query が乗ったため substring を変更
        fetch_pos = template.index("fetch(__apiUrl")
        assert window_data_pos < fetch_pos, \
            "window.__DATA__ must be checked before fetch for static export compat"
