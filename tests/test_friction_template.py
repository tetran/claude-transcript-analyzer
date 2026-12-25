"""tests/test_friction_template.py — Issue #61 friction signals (compact density) の
template 構造テスト。

`<section data-page="quality">` に compact density panel があり、対応する renderer 関数 /
CSS / tooltip 分岐が入ったかを文字列レベルで検証する (`tests/test_quality_template.py` と同型)。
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


def _extract_function_body(template: str, fn_name: str) -> str:
    """`function <fn_name>` から次の `function ` までの body を返す (簡易抽出)."""
    body_start = template.index(f'function {fn_name}')
    body_end = template.index('function ', body_start + len(f'function {fn_name}'))
    return template[body_start:body_end]


# ============================================================
#  TestQualityPageCompactPanel — DOM / renderer 構造
# ============================================================

class TestQualityPageCompactPanel:
    def test_quality_section_has_compact_panel(self):
        section = _extract_section(_load_template(), 'quality')
        for el_id in [
            'quality-compact-panel',
            'quality-compact-hist',
            'quality-compact-worst',
            'quality-compact-sub',
        ]:
            assert f'id="{el_id}"' in section, f"id={el_id} missing from Quality section"

    def test_compact_grid_has_hist_and_worst_table(self):
        section = _extract_section(_load_template(), 'quality')
        idx = section.index('id="quality-compact-panel"')
        # panel 内に compact-grid + hist + worst-table が並ぶ
        panel_chunk = section[idx:idx + 2000]
        assert 'compact-grid' in panel_chunk
        assert 'id="quality-compact-hist"' in panel_chunk
        assert 'id="quality-compact-worst"' in panel_chunk

    def test_template_has_compact_density_renderer(self):
        template = _load_template()
        assert 'function renderCompactDensity' in template, \
            "renderCompactDensity function missing"

    def test_loadAndRender_invokes_compact_density_renderer(self):
        template = _load_template()
        assert 'renderCompactDensity(data.compact_density)' in template, \
            "renderCompactDensity(data.compact_density) call missing"

    def test_compact_density_renderer_has_page_scoped_early_out(self):
        template = _load_template()
        body = _extract_function_body(template, 'renderCompactDensity')
        assert "activePage !== 'quality'" in body[:500], \
            "renderCompactDensity missing page-scoped early-out"

    def test_compact_panel_uses_peach(self):
        section = _extract_section(_load_template(), 'quality')
        idx = section.index('id="quality-compact-panel"')
        head_idx = section.index('panel-head', idx)
        head_chunk = section[head_idx:head_idx + 100]
        assert 'c-peach' in head_chunk, "compact panel uses c-peach missing"

    def test_compact_hist_uses_svg(self):
        template = _load_template()
        body = _extract_function_body(template, 'renderCompactDensity')
        for tag in ['<svg ', '<rect class="bar"']:
            assert tag in body, f"renderCompactDensity に {tag!r} がない"

    def test_dtipbuild_has_histogram_branch(self):
        template = _load_template()
        assert 'data-tip="histogram"' in template, "data-tip=\"histogram\" missing"
        assert "kind === 'histogram'" in template, "dtipBuild kind === 'histogram' branch missing"

    def test_dtipbuild_has_worst_session_branch(self):
        template = _load_template()
        assert 'data-tip="worst-session"' in template, "data-tip=\"worst-session\" missing"
        assert "kind === 'worst-session'" in template, "dtipBuild kind === 'worst-session' branch missing"

    def test_worst_session_unknown_project_shown_as_unknown_label(self):
        # P3 反映: project="" の worst_session を `(unknown)` literal で表示する分岐が
        # renderCompactDensity 内に存在することを pin。空セルだと「データ欠損」と
        # 「project が空文字」が見分けつかなくなる UX 問題を回避。
        template = _load_template()
        body = _extract_function_body(template, 'renderCompactDensity')
        assert '(unknown)' in body, \
            "renderCompactDensity 内に '(unknown)' literal が無い (空 project の判別不能を回避できていない)"
        assert "proj === ''" in body, \
            "renderCompactDensity 内に proj === '' 分岐が無い"
