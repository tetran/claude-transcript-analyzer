"""tests/test_dashboard_cross_tabs_template.py — Issue #59 cross-tab widget 構造テスト。

dashboard/template.html の <section data-page="patterns"> に B1 (skill cooccurrence
table) と B2 (project × skill heatmap) の panel が並び、対応する renderer 関数 / CSS /
tooltip 分岐が入ったかを文字列レベルで検証。
"""
# pylint: disable=line-too-long
import re

from _dashboard_template_loader import load_assembled_template


def _load_template() -> str:
    return load_assembled_template()


def _extract_section(template: str, page: str) -> str:
    # `data-page="X"` は CSS の attribute selector にも現れるので、
    # 必ず `<section ...>` の開始タグから始まる本物の section だけを拾う。
    match = re.search(rf'<section\b[^>]*data-page="{re.escape(page)}"[^>]*>', template)
    assert match is not None, f"<section data-page={page!r}> not found"
    section_open = match.start()
    end = template.index('</section>', match.end())
    return template[section_open:end + len('</section>')]


# ============================================================
#  TestPatternsCrossTabsDOM
# ============================================================
class TestPatternsCrossTabsDOM:
    def test_patterns_section_has_cooccurrence_panel(self):
        template = _load_template()
        section = _extract_section(template, 'patterns')
        for el_id in [
            'patterns-cooccurrence-panel',
            'patterns-cooccurrence',
            'patterns-cooccurrence-sub',
        ]:
            assert f'id="{el_id}"' in section, f"id={el_id} missing from Patterns section"

    def test_patterns_section_has_projskill_panel(self):
        template = _load_template()
        section = _extract_section(template, 'patterns')
        for el_id in [
            'patterns-projskill-panel',
            'patterns-projskill',
            'patterns-projskill-legend',
            'patterns-projskill-sub',
        ]:
            assert f'id="{el_id}"' in section, f"id={el_id} missing from Patterns section"

    def test_patterns_section_no_longer_has_issue_59_placeholder(self):
        # #58 で残した <p class="placeholder-body">...今後追加予定...</p> が削除されている
        template = _load_template()
        section = _extract_section(template, 'patterns')
        assert '今後追加予定' not in section, (
            "Patterns section should no longer have the #59 placeholder text"
        )

    def test_template_has_cooccurrence_renderer_function(self):
        template = _load_template()
        assert 'function renderSkillCooccurrence' in template

    def test_template_has_projskill_renderer_function(self):
        template = _load_template()
        assert 'function renderProjectSkillMatrix' in template

    def test_template_has_cooc_data_tip_kind(self):
        template = _load_template()
        assert 'data-tip="cooc"' in template
        assert "kind === 'cooc'" in template

    def test_template_has_projskill_data_tip_kind(self):
        template = _load_template()
        assert 'data-tip="projskill"' in template
        assert "kind === 'projskill'" in template

    def test_loadAndRender_invokes_cross_tab_renderers(self):
        template = _load_template()
        # Issue #85: 第 2 引数で period badge を渡すようになった
        assert 'renderSkillCooccurrence(data.skill_cooccurrence' in template
        assert 'renderProjectSkillMatrix(data.project_skill_matrix' in template

    def test_cooccurrence_table_has_thead(self):
        # Proposal 1: count 単位は sessions
        template = _load_template()
        assert '<thead>' in template
        assert 'Skill A' in template
        assert 'Sessions' in template

    def test_cooccurrence_renderer_has_page_scoped_early_out(self):
        # Proposal 5 反映: 関数冒頭 400 chars 以内に early-out が入っている
        template = _load_template()
        idx = template.index('function renderSkillCooccurrence')
        body = template[idx:idx + 400]
        assert "document.body.dataset.activePage !== 'patterns'" in body

    def test_projskill_renderer_has_page_scoped_early_out(self):
        template = _load_template()
        idx = template.index('function renderProjectSkillMatrix')
        body = template[idx:idx + 400]
        assert "document.body.dataset.activePage !== 'patterns'" in body

    def test_cooccurrence_tooltip_uses_sessions_label(self):
        # Proposal 1: tooltip lbl が 'sessions' / 旧 'co-occurrences' は残らない
        template = _load_template()
        assert ">sessions<" in template or "'sessions'" in template
        assert 'co-occurrences' not in template

    def test_wide_content_scrolls_inside_panel(self):
        # Issue #180: 幅の狭い画面で、表とヒートマップがページごと横にはみ出さない
        template = _load_template()
        assert re.search(r'<div class="cooc-scroll">\s*<table class="cooc-table" id="patterns-cooccurrence">', template)
        assert re.search(r"\.cooc-scroll \{ overflow-x: auto; \}", template)
        assert self._narrow_rules(".heatmap") == "overflow-x: auto;"

    def _narrow_rules(self, selector):
        css = _load_template()
        match = re.search(rf"@media \(max-width: 720px\) \{{\s*{re.escape(selector)} \{{ ([^}}]*) \}}\s*\}}", css)
        return match and match.group(1)

    def test_heatmap_outline_is_drawn_inside_cell_on_narrow_screens(self):
        # スクロール領域の端に揃ったセルで outline が切れない。通常の指定より後に置いて上書きする
        selector = ".heatmap-cell:hover,\n    .heatmap-cell:focus-visible"
        assert self._narrow_rules(selector) == "outline-offset: -2px;"
        template = _load_template()
        assert template.index("outline-offset: 1px;") < template.index("outline-offset: -2px;")

    def test_closed_help_does_not_widen_narrow_page(self):
        # visibility: hidden だけでは、閉じた popup もページの scrollWidth に数えられる
        selector = 'section[data-page="patterns"] .help-host:not(:hover) > .help-pop:not([data-open="true"])'
        assert self._narrow_rules(selector) == "display: none;"

    def test_cooccurrence_help_states_both_scopes(self):
        # Issue #98: 既定は手動起動分も数え、トグルで Skill ツールの呼び出しだけに絞れる
        template = _load_template()
        body = re.search(r'id="hp-cooc".*?<span class="pop-body">(.*?)</span>', template, re.S).group(1)
        assert "一緒に使われた skill / slash command のペア" in body
        assert "「手動起動を除く」" in body
        assert "LLM が <code>Skill</code> ツールで呼び出した分だけ" in body
        assert "subagent は対象外" in body

    def test_projskill_sub_label_includes_covered_count(self):
        # Proposal 2 反映: sub label に covered/total のカバー率が組まれている
        template = _load_template()
        idx = template.index('function renderProjectSkillMatrix')
        # 2500 → 3000 chars: Issue #89 で empty state 文言が「データなし」(5 chars)
        # → 「no data」(7 chars) に変わった分だけ関数尾の covered_count / % covered が
        # 窓外に押し出されないよう余裕を持たせる。
        body = template[idx:idx + 3000]
        assert 'covered_count' in body or 'covered' in body
        assert 'total_count' in body or '% covered' in body

    def test_projskill_panel_uses_peach_color_after_cooccurrence(self):
        # 順序: hourly heatmap (#58) → cooccurrence (#59 B1) → projskill (#59 B2)
        template = _load_template()
        section = _extract_section(template, 'patterns')
        heatmap_idx = section.index('patterns-heatmap-panel')
        cooc_idx = section.index('patterns-cooccurrence-panel')
        proj_idx = section.index('patterns-projskill-panel')
        assert heatmap_idx < cooc_idx < proj_idx
