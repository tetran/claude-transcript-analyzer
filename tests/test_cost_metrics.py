"""tests/test_cost_metrics.py — cost_metrics.py の TDD テスト (Issue #99)

価格表は `cost_metrics.MODEL_PRICING` の docstring で pin した
公式値 (https://platform.claude.com/docs/en/about-claude/pricing) を信頼する。
ここでの数値 pin は **公式値の参照値** として固定し、価格改定が来たら
本テストも合わせて update する (= drift guard)。
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

# repo root を sys.path に追加 (他テストと同じ慣習)
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import analyzer.cost  # noqa: E402
from analyzer.cost import (  # noqa: E402
    DEFAULT_PRICING,
    FAST_MODE_PRICING,
    MODEL_PRICING,
    TOP_N_SESSIONS,
    ModelPricing,
    _get_pricing,
    aggregate_model_distribution,
    aggregate_session_breakdown,
    calculate_message_cost,
    calculate_session_cost,
)


class TestCalculateMessageCost(unittest.TestCase):
    """4 dimension × per-1M-token rate × 4 桁丸め の純関数テスト。"""

    def test_sonnet_46_input_only(self):
        # claude-sonnet-4-6: input $3 / MTok
        self.assertEqual(
            calculate_message_cost("claude-sonnet-4-6", 1_000_000, 0, 0, 0),
            3.0,
        )

    def test_sonnet_46_all_dimensions(self):
        # 1M each × {input 3, output 15, cache_read 0.30, cache_creation 3.75} = 22.05
        self.assertEqual(
            calculate_message_cost("claude-sonnet-4-6", 1_000_000, 1_000_000, 1_000_000, 1_000_000),
            22.05,
        )

    def test_opus_47_pricing(self):
        # claude-opus-4-7: input $5, output $25
        # 100k input + 100k output = $0.5 + $2.5 = $3.0
        self.assertEqual(
            calculate_message_cost("claude-opus-4-7", 100_000, 100_000, 0, 0),
            3.0,
        )

    def test_haiku_45_pricing(self):
        # claude-haiku-4-5: input $1 / MTok
        self.assertEqual(
            calculate_message_cost("claude-haiku-4-5", 1_000_000, 0, 0, 0),
            1.0,
        )

    def test_haiku_45_with_date_suffix_prefix_match(self):
        # 公式 model ID は `claude-haiku-4-5-20251001` のような date-suffix を
        # 持つ。prefix match で base price を当てる規律を pin。
        self.assertEqual(
            calculate_message_cost("claude-haiku-4-5-20251001", 1_000_000, 0, 0, 0),
            1.0,
        )

    def test_opus_4_legacy_pricing_distinct_from_4_5(self):
        # claude-opus-4 は $15 / MTok (deprecated 系)。
        # prefix collision で claude-opus-4-5 ($5) に誤マッチしないこと。
        self.assertEqual(
            calculate_message_cost("claude-opus-4", 1_000_000, 0, 0, 0),
            15.0,
        )
        self.assertEqual(
            calculate_message_cost("claude-opus-4-5", 1_000_000, 0, 0, 0),
            5.0,
        )

    # ───── Claude 3.x official IDs (codex Round 2 / P2 修正) ─────
    # 3.x naming は `claude-{version}-{model}-{date}` で 4.x と逆順。
    # date-suffix 付きで Anthropic API から実際に返ってくる ID を pin。

    def test_claude_3_5_haiku_official_id(self):
        # claude-3-5-haiku: input $0.80 / MTok
        self.assertEqual(
            calculate_message_cost("claude-3-5-haiku-20241022", 1_000_000, 0, 0, 0),
            0.80,
        )

    def test_claude_3_haiku_official_id(self):
        # claude-3-haiku: input $0.25 / MTok (deprecated)
        self.assertEqual(
            calculate_message_cost("claude-3-haiku-20240307", 1_000_000, 0, 0, 0),
            0.25,
        )

    def test_claude_3_5_sonnet_official_id(self):
        # claude-3-5-sonnet: input $3 / MTok (Sonnet 3.5 retired)
        self.assertEqual(
            calculate_message_cost("claude-3-5-sonnet-20241022", 1_000_000, 0, 0, 0),
            3.0,
        )

    def test_claude_3_7_sonnet_official_id(self):
        # claude-3-7-sonnet: input $3 / MTok (deprecated)
        self.assertEqual(
            calculate_message_cost("claude-3-7-sonnet-20250219", 1_000_000, 0, 0, 0),
            3.0,
        )

    def test_claude_3_opus_official_id(self):
        # claude-3-opus: input $15 / MTok (deprecated)
        self.assertEqual(
            calculate_message_cost("claude-3-opus-20240229", 1_000_000, 0, 0, 0),
            15.0,
        )

    def test_3x_haiku_does_not_fallback_to_sonnet(self):
        """codex Round 2 P2 regression guard: claude-3-5-haiku-* が
        Sonnet fallback ($3) ではなく Haiku rate ($0.80) で計算される。
        """
        haiku_cost = calculate_message_cost(
            "claude-3-5-haiku-20241022", 1_000_000, 0, 0, 0,
        )
        sonnet_fallback = calculate_message_cost(
            "claude-future-99-x", 1_000_000, 0, 0, 0,
        )
        self.assertEqual(haiku_cost, 0.80)
        self.assertEqual(sonnet_fallback, 3.0)
        self.assertNotEqual(haiku_cost, sonnet_fallback)

    def test_3x_5_haiku_distinct_from_3_haiku(self):
        # 3-5 vs 3 で取り違えないこと (longest-prefix collision 防御)
        self.assertEqual(
            calculate_message_cost("claude-3-5-haiku-20241022", 1_000_000, 0, 0, 0),
            0.80,
        )
        self.assertEqual(
            calculate_message_cost("claude-3-haiku-20240307", 1_000_000, 0, 0, 0),
            0.25,
        )

    def test_four_decimal_rounding(self):
        # 1 token × $3 / 1M = $0.000003 → 4 桁丸めで $0.0
        self.assertEqual(
            calculate_message_cost("claude-sonnet-4-6", 1, 0, 0, 0),
            0.0,
        )
        # 1000 token × $3 / 1M = $0.003 (= $0.0030 4 桁)
        self.assertEqual(
            calculate_message_cost("claude-sonnet-4-6", 1000, 0, 0, 0),
            0.003,
        )

    def test_returns_float(self):
        result = calculate_message_cost("claude-sonnet-4-6", 100, 0, 0, 0)
        self.assertIsInstance(result, float)


class TestFableAndContextWindowSuffix(unittest.TestCase):
    """Issue #128: Fable 5 / Opus 4.8 価格 + `[1m]` context-window suffix 正規化。

    `[1m]` は 1M context window 利用のマーカーであり別モデルではない。公式 pricing
    (2026-06-11 pin) で 1M context は標準料金のため、base model と同価格に解決する。
    `[1m]` 形は `-` boundary prefix match に乗らない (`"claude-fable-5[1m]"` は
    `"claude-fable-5-"` で始まらない) ため、`_get_pricing` の suffix 正規化が急所。
    """

    def test_fable_5_input_only(self):
        # claude-fable-5: input $10 / MTok
        self.assertEqual(
            calculate_message_cost("claude-fable-5", 1_000_000, 0, 0, 0),
            10.0,
        )

    def test_fable_5_all_dimensions(self):
        # 1M each × {input 10, output 50, cache_read 1, cache_creation 12.5} = 73.5
        self.assertEqual(
            calculate_message_cost("claude-fable-5", 1_000_000, 1_000_000, 1_000_000, 1_000_000),
            73.5,
        )

    def test_fable_5_1m_suffix_priced_as_fable(self):
        # base 登録だけでは sonnet fallback ($3) になる — suffix 正規化で $10 に解決
        self.assertEqual(
            calculate_message_cost("claude-fable-5[1m]", 1_000_000, 0, 0, 0),
            10.0,
        )

    def test_opus_4_8_priced_as_opus_4_8_not_opus_4(self):
        # 未登録だと `claude-opus-4` ($15) に prefix 誤マッチして 3 倍過大計上
        self.assertEqual(
            calculate_message_cost("claude-opus-4-8", 1_000_000, 0, 0, 0),
            5.0,
        )

    def test_opus_4_7_1m_suffix_priced_as_opus_4_7(self):
        self.assertEqual(
            calculate_message_cost("claude-opus-4-7[1m]", 1_000_000, 0, 0, 0),
            5.0,
        )

    def test_opus_4_8_1m_suffix_priced_as_opus_4_8(self):
        # suffix 正規化 → prefix collision 解決 (opus-4 vs opus-4-8) を両方通る
        # 唯一の合成パス。どちらかが壊れると 15.0 (誤マッチ) か 3.0 (fallback) になる
        self.assertEqual(
            calculate_message_cost("claude-opus-4-8[1m]", 1_000_000, 0, 0, 0),
            5.0,
        )

    def test_sonnet_4_6_1m_suffix_priced_as_sonnet_4_6(self):
        # fallback (DEFAULT_PRICING) とも prefix 誤マッチ先 (claude-sonnet-4) とも
        # 同額のため、cost 比較では解決経路を区別できない。DEFAULT_PRICING を
        # sentinel に差し替えた上で assertIs により「claude-sonnet-4-6 の entry
        # オブジェクトそのもの」へ解決されることを直接 assert する
        sentinel = ModelPricing(input=999.0, output=999.0, cache_read=999.0, cache_creation=999.0,
                                cache_creation_1h=999.0)
        with mock.patch.object(analyzer.cost, "DEFAULT_PRICING", sentinel):
            self.assertIs(
                _get_pricing("claude-sonnet-4-6[1m]"),
                MODEL_PRICING["claude-sonnet-4-6"],
            )

    def test_fable_5_does_not_fallback_to_sonnet(self):
        fable_cost = calculate_message_cost("claude-fable-5", 1_000_000, 0, 0, 0)
        sonnet_fallback = calculate_message_cost("claude-future-99-x", 1_000_000, 0, 0, 0)
        self.assertNotEqual(fable_cost, sonnet_fallback)


class TestOpus5AndSonnet5Pricing(unittest.TestCase):
    """Opus 5 / Sonnet 5 の価格 pin (2026-08-15 公式確認)。

    どちらも `claude-opus-4*` / `claude-sonnet-4*` の prefix には乗らないため、
    未登録の間は DEFAULT_PRICING (Sonnet 4.6) に落ちていた。Opus 5 は
    $5 vs $3 で **約 40% の過小計上**になるのが実害。

    Sonnet 5 は launch 時の導入価格 $2/$10 が 2026-08-10 に標準価格化され、
    予定されていた 9/1 の $3/$15 への値上げは撤回された。よって期間で
    切り替わらない単一レートとして pin する。
    """

    def test_opus_5_input_only(self):
        # claude-opus-5: input $5 / MTok (Opus 4.8 と同額)
        self.assertEqual(
            calculate_message_cost("claude-opus-5", 1_000_000, 0, 0, 0),
            5.0,
        )

    def test_opus_5_all_dimensions(self):
        # 1M each × {input 5, output 25, cache_read 0.50, cache_creation 6.25} = 36.75
        self.assertEqual(
            calculate_message_cost("claude-opus-5", 1_000_000, 1_000_000, 1_000_000, 1_000_000),
            36.75,
        )

    def test_opus_5_does_not_fallback_to_sonnet(self):
        """未登録時の実害 (Sonnet 4.6 rate での過小計上) が再発しないこと。"""
        opus5_cost = calculate_message_cost("claude-opus-5", 1_000_000, 0, 0, 0)
        sonnet_fallback = calculate_message_cost("claude-future-99-x", 1_000_000, 0, 0, 0)
        self.assertEqual(opus5_cost, 5.0)
        self.assertEqual(sonnet_fallback, 3.0)
        self.assertNotEqual(opus5_cost, sonnet_fallback)

    def test_opus_5_1m_suffix_priced_as_opus_5(self):
        self.assertEqual(
            calculate_message_cost("claude-opus-5[1m]", 1_000_000, 0, 0, 0),
            5.0,
        )

    def test_opus_5_with_date_suffix_prefix_match(self):
        # 将来 date-suffix 付き ID が返っても base price に解決すること
        self.assertEqual(
            calculate_message_cost("claude-opus-5-20260601", 1_000_000, 0, 0, 0),
            5.0,
        )

    def test_sonnet_5_input_only(self):
        # claude-sonnet-5: input $2 / MTok (導入価格が標準価格化された値)
        self.assertEqual(
            calculate_message_cost("claude-sonnet-5", 1_000_000, 0, 0, 0),
            2.0,
        )

    def test_sonnet_5_all_dimensions(self):
        # 1M each × {input 2, output 10, cache_read 0.20, cache_creation 2.50} = 14.70
        self.assertEqual(
            calculate_message_cost("claude-sonnet-5", 1_000_000, 1_000_000, 1_000_000, 1_000_000),
            14.70,
        )

    def test_sonnet_5_cheaper_than_sonnet_4_6_fallback(self):
        """Sonnet 5 は Sonnet 4.6 ($3) より安く、fallback と同一視されないこと。"""
        sonnet5_cost = calculate_message_cost("claude-sonnet-5", 1_000_000, 0, 0, 0)
        sonnet46_cost = calculate_message_cost("claude-sonnet-4-6", 1_000_000, 0, 0, 0)
        self.assertEqual(sonnet5_cost, 2.0)
        self.assertEqual(sonnet46_cost, 3.0)
        self.assertNotEqual(sonnet5_cost, sonnet46_cost)

    def test_sonnet_5_1m_suffix_priced_as_sonnet_5(self):
        self.assertEqual(
            calculate_message_cost("claude-sonnet-5[1m]", 1_000_000, 0, 0, 0),
            2.0,
        )


class TestCurrentModelPricing(unittest.TestCase):
    """Issue #139: 5.1 / 5.2 / 5.5 / 5.6 世代と Mythos の価格 pin (2026-12-24 公式確認)。"""

    # (input, output, cache_read, 5m cache write)
    EXPECTED = {
        "claude-fable-5-2":  (8.00,  40.00, 0.20, 10.00),
        "claude-mythos-5-2": (8.00,  40.00, 0.20, 10.00),
        "claude-fable-5-1":  (10.00, 50.00, 0.25, 12.50),
        "claude-mythos-5-1": (10.00, 50.00, 0.25, 12.50),
        "claude-mythos-5":   (10.00, 50.00, 1.00, 12.50),
        "claude-opus-5-6":   (4.00,  20.00, 0.20, 5.00),
        "claude-opus-5-5":   (4.00,  20.00, 0.20, 5.00),
        "claude-sonnet-5-6": (2.00,  10.00, 0.10, 2.50),
        "claude-sonnet-5-5": (2.00,  10.00, 0.10, 2.50),
        "claude-haiku-5-5":  (0.10,  0.50,  0.01, 0.125),
    }

    def test_each_dimension_priced_at_official_rate(self):
        # Haiku 5.5 は 100K 超で単価が変わるため、境界以下の 100K token で確かめる
        for model, rates in self.EXPECTED.items():
            for i, rate in enumerate(rates):
                tokens = [0, 0, 0, 0]
                tokens[i] = 100_000
                with self.subTest(model=model, dimension=i):
                    self.assertAlmostEqual(calculate_message_cost(model, *tokens), rate / 10)

    def test_suffixed_ids_resolve_to_same_pricing(self):
        # `claude-opus-5` 等の短い prefix に吸われず longest match が勝つこと
        for model in self.EXPECTED:
            for suffix in ("[1m]", "-20261201"):
                with self.subTest(model=model, suffix=suffix):
                    self.assertIs(_get_pricing(model + suffix), MODEL_PRICING[model])


class TestCacheCreation1hPricing(unittest.TestCase):
    """Issue #139: cache write の 1h 分は 1h 単価 (base input の 2x) で計算する。"""

    # 公式表の「1h cache writes」列 (2026-12-24 確認)
    EXPECTED_1H = {
        "claude-fable-5-2": 16.0, "claude-mythos-5-2": 16.0,
        "claude-fable-5-1": 20.0, "claude-mythos-5-1": 20.0,
        "claude-fable-5": 20.0, "claude-mythos-5": 20.0,
        "claude-opus-5-6": 8.0, "claude-opus-5-5": 8.0,
        "claude-opus-5": 10.0, "claude-opus-4-8": 10.0, "claude-opus-4-7": 10.0,
        "claude-opus-4-6": 10.0, "claude-opus-4-5": 10.0,
        "claude-opus-4-1": 30.0, "claude-opus-4": 30.0,
        "claude-sonnet-5-6": 4.0, "claude-sonnet-5-5": 4.0, "claude-sonnet-5": 4.0,
        "claude-sonnet-4-6": 6.0, "claude-sonnet-4-5": 6.0, "claude-sonnet-4": 6.0,
        "claude-haiku-5-5": 0.20, "claude-haiku-4-5": 2.0,
    }

    def test_1h_rate_matches_official_table(self):
        for model, rate in self.EXPECTED_1H.items():
            with self.subTest(model=model):
                self.assertAlmostEqual(
                    calculate_message_cost(model, 0, 0, 0, 100_000, 100_000), rate / 10)

    def test_every_registered_model_has_double_input_1h_rate(self):
        # 公式表から消えた 3.x も含め、転記ミスを倍率規則で検出する
        for model, pricing in MODEL_PRICING.items():
            with self.subTest(model=model):
                self.assertAlmostEqual(pricing.cache_creation_1h, pricing.input * 2)

    def test_mixed_ttl_splits_total(self):
        # opus-5-6: 5m 300k × $5 + 1h 700k × $8 = 1.5 + 5.6
        self.assertEqual(
            calculate_message_cost("claude-opus-5-6", 0, 0, 0, 1_000_000, 700_000), 7.1)

    def test_omitted_breakdown_priced_as_5m(self):
        self.assertEqual(
            calculate_message_cost("claude-opus-5-6", 0, 0, 0, 1_000_000), 5.0)


class TestCacheCreation1hAcrossAggregators(unittest.TestCase):
    """全ての cost 集計経路が 1h 内訳を反映し、互いに一致すること (Issue #139)。"""

    def _assert_all(self, usage_event, expected):
        for path, cost in _cost_by_aggregator(usage_event).items():
            with self.subTest(path=path):
                self.assertEqual(cost, expected)

    def _event(self, **extra):
        return _au("s1", "p", "2026-12-01T10:05:00+00:00", "claude-opus-5-6",
                   0, 0, cc=1_000_000) | extra

    def test_1h_breakdown_applied(self):
        self._assert_all(self._event(cache_creation_1h_tokens=700_000), 7.1)

    def test_legacy_event_without_key_priced_as_5m(self):
        self._assert_all(self._event(), 5.0)

    def test_null_breakdown_priced_as_5m(self):
        self._assert_all(self._event(cache_creation_1h_tokens=None), 5.0)


def _cost_by_aggregator(*usage_events):
    """同じ events を、cost を出す全ての集計経路に通した結果。"""
    events = [
        {"event_type": "session_start", "session_id": "s1", "project": "p",
         "timestamp": "2026-12-01T10:00:00+00:00"},
        *usage_events,
    ]
    return {
        "session_cost": calculate_session_cost(events),
        "session_breakdown": aggregate_session_breakdown(events)[0]["estimated_cost_usd"],
        "model_distribution": aggregate_model_distribution(events)["cost_total"],
    }


class TestHaiku55LongPromptPricing(unittest.TestCase):
    """Issue #151: Haiku 5.5 は prompt が 100,000 token を超えると全単価が変わる (2026-12-24 公式確認)。"""

    def test_exactly_threshold_uses_lower_rates(self):
        # input 100k × $0.10 + output 1M × $0.50
        self.assertEqual(
            calculate_message_cost("claude-haiku-5-5", 100_000, 1_000_000, 0, 0), 0.51)

    def test_over_threshold_uses_higher_rates_for_every_token_type(self):
        # (input, output, cache_read, cache_creation, うち 1h) → 公式表の「over 100,000 tokens」行
        cases = {
            "input": ((1_000_000, 0, 0, 0, 0), 0.50),
            "output": ((100_001, 1_000_000, 0, 0, 0), 2.55),  # input 分 $0.05 を含む
            "cache_read": ((0, 0, 1_000_000, 0, 0), 0.05),
            "cache_write_5m": ((0, 0, 0, 1_000_000, 0), 0.625),
            "cache_write_1h": ((0, 0, 0, 1_000_000, 1_000_000), 1.00),
        }
        for name, (tokens, expected) in cases.items():
            with self.subTest(token_type=name):
                self.assertEqual(calculate_message_cost("claude-haiku-5-5", *tokens), expected)

    def test_prompt_length_sums_input_and_cache_tokens(self):
        # 合計 100,000 は安い方: 0.004 + 0.0004 + 0.0025 (+ output 0.5)
        self.assertEqual(
            calculate_message_cost("claude-haiku-5-5", 40_000, 1_000_000, 40_000, 20_000), 0.5069)
        # どれか 1 token 増えて合計 100,001 になると高い方: 0.02 + 0.002 + 0.0125 (+ output 2.5)
        for tokens in ((40_001, 40_000, 20_000), (40_000, 40_001, 20_000), (40_000, 40_000, 20_001)):
            with self.subTest(tokens=tokens):
                in_t, cr_t, cc_t = tokens
                self.assertEqual(
                    calculate_message_cost("claude-haiku-5-5", in_t, 1_000_000, cr_t, cc_t), 2.5345)

    def test_1h_tokens_are_not_counted_twice_in_prompt_length(self):
        # cache write 60,000 は 1h 分を含む合計なので、prompt は 60,000
        self.assertEqual(
            calculate_message_cost("claude-haiku-5-5", 0, 0, 0, 60_000, 60_000), 0.012)

    def test_output_tokens_do_not_count_toward_prompt_length(self):
        self.assertEqual(calculate_message_cost("claude-haiku-5-5", 0, 1_000_000, 0, 0), 0.5)

    def test_suffixed_id_uses_higher_rates(self):
        for model in ("claude-haiku-5-5-20261201", "claude-haiku-5-5[1m]"):
            with self.subTest(model=model):
                self.assertEqual(calculate_message_cost(model, 1_000_000, 0, 0, 0), 0.5)

    def test_judged_per_message_not_per_session(self):
        # 60k × 2 件は合計では 100k を超えるが、どちらの message も超えていない
        events = [
            _au("s1", "p", "2026-12-01T10:05:00+00:00", "claude-haiku-5-5", 60_000, 0, msg_id=m)
            for m in ("m1", "m2")
        ]
        for path, cost in _cost_by_aggregator(*events).items():
            with self.subTest(path=path):
                self.assertEqual(cost, 0.012)

    def test_applied_in_every_aggregator(self):
        event = _au("s1", "p", "2026-12-01T10:05:00+00:00", "claude-haiku-5-5", 0, 0, cr=1_000_000)
        for path, cost in _cost_by_aggregator(event).items():
            with self.subTest(path=path):
                self.assertEqual(cost, 0.05)


class TestFastModePricing(unittest.TestCase):
    """Issue #151: speed=fast の単価 (2026-12-24 公式確認)。cache の倍率は fast の input 単価に掛かる。"""

    # (input, output, cache_read, 5m cache write, 1h cache write)
    EXPECTED = {
        "claude-fable-5-2":  (16.00, 80.00, 0.40, 20.00, 32.00),
        "claude-mythos-5-2": (16.00, 80.00, 0.40, 20.00, 32.00),
        "claude-opus-5-6":   (8.00,  40.00, 0.40, 10.00, 16.00),
        "claude-opus-5-5":   (8.00,  40.00, 0.40, 10.00, 16.00),
        "claude-opus-5":     (10.00, 50.00, 1.00, 12.50, 20.00),
    }

    ONE_MILLION_OF_EACH = (
        (1_000_000, 0, 0, 0, 0),
        (0, 1_000_000, 0, 0, 0),
        (0, 0, 1_000_000, 0, 0),
        (0, 0, 0, 1_000_000, 0),
        (0, 0, 0, 1_000_000, 1_000_000),
    )

    def test_each_token_type_priced_at_fast_rate(self):
        for model, rates in self.EXPECTED.items():
            for tokens, rate in zip(self.ONE_MILLION_OF_EACH, rates):
                with self.subTest(model=model, tokens=tokens):
                    self.assertEqual(calculate_message_cost(model, *tokens, speed="fast"), rate)

    def test_cache_multipliers_match_standard_rates(self):
        # 転記ミスを「cache の倍率は standard と同じ」という規則で検出する
        for model, fast in FAST_MODE_PRICING.items():
            standard = MODEL_PRICING[model]
            for field in ("cache_read", "cache_creation", "cache_creation_1h"):
                with self.subTest(model=model, field=field):
                    self.assertAlmostEqual(
                        getattr(fast, field) / fast.input, getattr(standard, field) / standard.input)

    def test_only_officially_listed_models_have_fast_rates(self):
        self.assertEqual(set(FAST_MODE_PRICING), set(self.EXPECTED))

    def test_suffixed_id_uses_fast_rates(self):
        for model in ("claude-opus-5-6[1m]", "claude-opus-5-6-20261201"):
            with self.subTest(model=model):
                self.assertEqual(calculate_message_cost(model, 1_000_000, 0, 0, 0, speed="fast"), 8.0)

    def test_unlisted_model_priced_as_standard(self):
        for model in ("claude-opus-4-8", "claude-fable-5-1", "claude-sonnet-5-6",
                      "claude-haiku-5-5", "claude-future-99-x"):
            with self.subTest(model=model):
                self.assertEqual(
                    calculate_message_cost(model, 1_000_000, 1_000_000, 0, 0, speed="fast"),
                    calculate_message_cost(model, 1_000_000, 1_000_000, 0, 0))

    def test_applied_in_every_aggregator(self):
        event = _au("s1", "p", "2026-12-01T10:05:00+00:00", "claude-opus-5-6",
                    0, 0, cc=1_000_000) | {"cache_creation_1h_tokens": 700_000, "speed": "fast"}
        # 5m 300k × $10 + 1h 700k × $16
        for path, cost in _cost_by_aggregator(event).items():
            with self.subTest(path=path):
                self.assertEqual(cost, 14.2)

    def test_other_speed_values_priced_as_standard(self):
        base = _au("s1", "p", "2026-12-01T10:05:00+00:00", "claude-opus-5-6", 1_000_000, 0)
        events = [base] + [
            base | {"speed": speed}
            for speed in ("standard", None, "", "turbo", "FAST", 1, ["fast"], {"mode": "fast"})
        ]
        for event in events:
            for path, cost in _cost_by_aggregator(event).items():
                with self.subTest(speed=event.get("speed", "<missing>"), path=path):
                    self.assertEqual(cost, 4.0)


class TestUnknownModelFallback(unittest.TestCase):
    """plan §1 / cost-calculation-design.md §2: 未知 model は Sonnet 4.6 にフォールバック。"""

    def test_unknown_uses_sonnet_46_rate(self):
        sonnet_cost = calculate_message_cost("claude-sonnet-4-6", 1_000_000, 0, 0, 0)
        unknown_cost = calculate_message_cost("claude-future-99-x", 1_000_000, 0, 0, 0)
        self.assertEqual(unknown_cost, sonnet_cost)

    def test_unknown_model_with_1m_suffix_still_falls_back(self):
        # `[1m]` 正規化が未知 model の fallback 方針を壊さないことを pin
        sonnet_cost = calculate_message_cost("claude-sonnet-4-6", 1_000_000, 0, 0, 0)
        self.assertEqual(
            calculate_message_cost("claude-unknown[1m]", 1_000_000, 0, 0, 0),
            sonnet_cost,
        )

    def test_empty_model_uses_sonnet_46_rate(self):
        sonnet_cost = calculate_message_cost("claude-sonnet-4-6", 1_000_000, 0, 0, 0)
        self.assertEqual(
            calculate_message_cost("", 1_000_000, 0, 0, 0),
            sonnet_cost,
        )

    def test_default_pricing_is_sonnet_46(self):
        # Sonnet 4.6 fallback の docstring が drift しないこと
        self.assertEqual(DEFAULT_PRICING, MODEL_PRICING["claude-sonnet-4-6"])


class TestEmptyTokensReturnsZero(unittest.TestCase):
    def test_all_zero_tokens(self):
        self.assertEqual(
            calculate_message_cost("claude-opus-4-7", 0, 0, 0, 0),
            0.0,
        )

    def test_zero_tokens_unknown_model(self):
        # fallback 経路でも error なく 0.0
        self.assertEqual(
            calculate_message_cost("foo-model", 0, 0, 0, 0),
            0.0,
        )


class TestCalculateSessionCost(unittest.TestCase):
    def test_single_assistant_usage_event(self):
        events = [{
            "event_type": "assistant_usage",
            "session_id": "s1",
            "model": "claude-sonnet-4-6",
            "input_tokens": 1_000_000,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
        }]
        self.assertEqual(calculate_session_cost(events), 3.0)

    def test_multiple_events_summed(self):
        events = [
            {"event_type": "assistant_usage", "session_id": "s1", "model": "claude-sonnet-4-6",
             "input_tokens": 1_000_000, "output_tokens": 0, "cache_read_tokens": 0, "cache_creation_tokens": 0},
            {"event_type": "assistant_usage", "session_id": "s1", "model": "claude-sonnet-4-6",
             "input_tokens": 0, "output_tokens": 1_000_000, "cache_read_tokens": 0, "cache_creation_tokens": 0},
        ]
        # input 3 + output 15 = 18
        self.assertEqual(calculate_session_cost(events), 18.0)

    def test_non_assistant_usage_events_ignored(self):
        events = [
            {"event_type": "skill_tool", "session_id": "s1"},
            {"event_type": "session_start", "session_id": "s1"},
            {"event_type": "assistant_usage", "session_id": "s1", "model": "claude-haiku-4-5",
             "input_tokens": 1_000_000, "output_tokens": 0, "cache_read_tokens": 0, "cache_creation_tokens": 0},
        ]
        self.assertEqual(calculate_session_cost(events), 1.0)

    def test_empty_events_returns_zero(self):
        self.assertEqual(calculate_session_cost([]), 0.0)

    def test_synthetic_message_not_summed(self):
        real = _au("s1", "p", "2026-05-01T10:00:00+00:00", "claude-sonnet-4-6", 1_000_000, 0)
        synthetic = _au("s1", "p", "2026-05-01T10:01:00+00:00", "<synthetic>", 1_000_000, 0)
        self.assertEqual(calculate_session_cost([real, synthetic]), 3.0)


class TestModelMixSessionCostInvariant(unittest.TestCase):
    """混在 sum の罠 (cost-calculation-design.md §5) を踏まないことの drift guard。"""

    def test_mixed_models_session_equals_per_model_sum(self):
        events = [
            {"event_type": "assistant_usage", "session_id": "s1", "model": "claude-opus-4-7",
             "input_tokens": 1_000_000, "output_tokens": 0, "cache_read_tokens": 0, "cache_creation_tokens": 0},
            {"event_type": "assistant_usage", "session_id": "s1", "model": "claude-haiku-4-5",
             "input_tokens": 1_000_000, "output_tokens": 0, "cache_read_tokens": 0, "cache_creation_tokens": 0},
        ]
        # opus 1M = $5; haiku 1M = $1; total = $6 (混在 sum で誤って haiku rate を opus 分にも適用すると壊れる)
        opus_cost = calculate_message_cost("claude-opus-4-7", 1_000_000, 0, 0, 0)
        haiku_cost = calculate_message_cost("claude-haiku-4-5", 1_000_000, 0, 0, 0)
        self.assertEqual(calculate_session_cost(events), 6.0)
        self.assertEqual(calculate_session_cost(events), opus_cost + haiku_cost)


def _au(session_id, project, ts, model, in_t, out_t, cr=0, cc=0,
        msg_id="m", tier=None, source="main"):
    """assistant_usage event factory (テスト fixture 短縮)。"""
    ev = {
        "event_type": "assistant_usage",
        "session_id": session_id,
        "project": project,
        "timestamp": ts,
        "model": model,
        "input_tokens": in_t,
        "output_tokens": out_t,
        "cache_read_tokens": cr,
        "cache_creation_tokens": cc,
        "message_id": msg_id,
        "source": source,
    }
    if tier is not None:
        ev["service_tier"] = tier
    return ev


class TestResumedSessionTimes(unittest.TestCase):
    """Issue #160: 終了後に resume した session の終了時刻と所要時間。"""

    def _row(self, *boundaries):
        """boundaries: ("start" | "end", timestamp) を記録順に並べたもの。"""
        events = [
            {"event_type": f"session_{kind}", "session_id": "s1", "project": "p", "timestamp": ts}
            for kind, ts in boundaries
        ]
        usage = _au("s1", "p", "2026-05-01T01:05:00+00:00", "claude-sonnet-4-6", 100, 50)
        rows = aggregate_session_breakdown(events + [usage])
        self.assertEqual(len(rows), 1)
        return rows[0]

    def _times(self, *boundaries):
        row = self._row(*((kind, f"2026-05-01T{hm}:00+00:00") for kind, hm in boundaries))
        return (
            row["started_at"][11:16],
            row["ended_at"] and row["ended_at"][11:16],
            row["duration_seconds"],
        )

    def test_time_between_end_and_resume_is_not_counted(self):
        self.assertEqual(
            self._times(("start", "01:00"), ("end", "01:10"), ("start", "05:00"), ("end", "05:30")),
            ("01:00", "05:30", 2400.0),
        )

    def test_resumed_and_not_ended_is_active(self):
        self.assertEqual(
            self._times(("start", "01:00"), ("end", "01:10"), ("start", "05:00")),
            ("01:00", None, None),
        )

    def test_repeated_start_belongs_to_the_open_interval(self):
        self.assertEqual(
            self._times(("start", "01:00"), ("start", "01:05"), ("end", "01:10"),
                        ("start", "05:00"), ("start", "05:20"), ("end", "05:30")),
            ("01:00", "05:30", 2400.0),
        )

    def test_order_is_decided_by_timestamp(self):
        self.assertEqual(
            self._times(("end", "05:30"), ("start", "05:00"), ("end", "01:10"), ("start", "01:00")),
            ("01:00", "05:30", 2400.0),
        )

    def test_end_at_the_same_time_as_start_comes_after_it(self):
        start, end = ("start", "01:10"), ("end", "01:10")
        for same_time in ([start, end], [end, start]):
            with self.subTest(same_time=same_time):
                self.assertEqual(self._times(*same_time), ("01:10", "01:10", 0.0))
                self.assertEqual(self._times(("start", "01:00"), *same_time), ("01:00", "01:10", 600.0))

    def test_order_is_decided_by_instant_not_by_text(self):
        row = self._row(("start", "2026-05-01T09:00:00+09:00"), ("end", "2026-05-01T01:00:00+00:00"))
        self.assertEqual(row["duration_seconds"], 3600.0)

    def test_invalid_timestamps_are_ignored(self):
        for invalid in ("broken", "", None, 123):
            with self.subTest(invalid=invalid):
                row = self._row(
                    ("start", invalid),
                    ("start", "2026-05-01T01:00:00+00:00"),
                    ("end", "2026-05-01T01:10:00+00:00"),
                    ("end", invalid),
                )
                self.assertEqual(row["started_at"], "2026-05-01T01:00:00+00:00")
                self.assertEqual(row["ended_at"], "2026-05-01T01:10:00+00:00")
                self.assertEqual(row["duration_seconds"], 600.0)

    def test_timestamp_without_timezone_is_utc(self):
        row = self._row(("start", "2026-05-01T01:00:00"), ("end", "2026-05-01T01:10:00+00:00"))
        self.assertEqual(row["duration_seconds"], 600.0)

    def test_no_valid_start_has_no_duration(self):
        row = self._row(("start", "broken"), ("end", "2026-05-01T01:10:00+00:00"))
        self.assertEqual(row["started_at"], "broken")
        self.assertEqual(row["ended_at"], "2026-05-01T01:10:00+00:00")
        self.assertIsNone(row["duration_seconds"])


class TestAggregateSessionBreakdown(unittest.TestCase):
    def test_per_session_shape(self):
        events = [
            {"event_type": "session_start", "session_id": "s1", "project": "proj-a",
             "timestamp": "2026-05-01T10:00:00+00:00"},
            {"event_type": "session_end", "session_id": "s1", "project": "proj-a",
             "timestamp": "2026-05-01T11:00:00+00:00", "reason": "logout"},
            _au("s1", "proj-a", "2026-05-01T10:05:00+00:00", "claude-sonnet-4-6",
                1000, 500, cr=200, cc=100, tier="standard"),
            {"event_type": "skill_tool", "session_id": "s1", "project": "proj-a",
             "timestamp": "2026-05-01T10:10:00+00:00", "skill": "x"},
        ]
        result = aggregate_session_breakdown(events)
        self.assertEqual(len(result), 1)
        row = result[0]
        self.assertEqual(row["session_id"], "s1")
        self.assertEqual(row["project"], "proj-a")
        self.assertEqual(row["started_at"], "2026-05-01T10:00:00+00:00")
        self.assertEqual(row["ended_at"], "2026-05-01T11:00:00+00:00")
        self.assertEqual(row["duration_seconds"], 3600.0)
        self.assertEqual(row["models"], {"claude-sonnet-4-6": 1})
        self.assertEqual(row["tokens"], {
            "input": 1000, "output": 500, "cache_read": 200, "cache_creation": 100,
        })
        self.assertEqual(row["service_tier_breakdown"], {"standard": 1})
        self.assertEqual(row["skill_count"], 1)
        self.assertEqual(row["subagent_count"], 0)
        self.assertIsInstance(row["estimated_cost_usd"], float)

    def test_active_session_has_null_end(self):
        events = [
            {"event_type": "session_start", "session_id": "s1", "project": "p",
             "timestamp": "2026-05-01T10:00:00+00:00"},
            _au("s1", "p", "2026-05-01T10:05:00+00:00", "claude-sonnet-4-6", 100, 50),
        ]
        result = aggregate_session_breakdown(events)
        self.assertEqual(len(result), 1)
        self.assertIsNone(result[0]["ended_at"])
        self.assertIsNone(result[0]["duration_seconds"])

    def test_sort_by_started_at_desc(self):
        # Issue #109: session_breakdown は assistant_usage 1 件以上を持つ session のみ
        events = [
            {"event_type": "session_start", "session_id": "s_old", "project": "p",
             "timestamp": "2026-05-01T10:00:00+00:00"},
            _au("s_old", "p", "2026-05-01T10:05:00+00:00", "claude-sonnet-4-6", 100, 50),
            {"event_type": "session_start", "session_id": "s_new", "project": "p",
             "timestamp": "2026-05-02T10:00:00+00:00"},
            _au("s_new", "p", "2026-05-02T10:05:00+00:00", "claude-sonnet-4-6", 100, 50),
            {"event_type": "session_start", "session_id": "s_mid", "project": "p",
             "timestamp": "2026-05-01T15:00:00+00:00"},
            _au("s_mid", "p", "2026-05-01T15:05:00+00:00", "claude-sonnet-4-6", 100, 50),
        ]
        result = aggregate_session_breakdown(events)
        self.assertEqual(
            [r["session_id"] for r in result],
            ["s_new", "s_mid", "s_old"],
        )

    def test_top_n_cap(self):
        # Issue #109: 各 session に assistant_usage を 1 件付けて render 対象にする
        events = []
        for i in range(25):
            events.append({
                "event_type": "session_start",
                "session_id": f"s{i:02d}",
                "project": "p",
                "timestamp": f"2026-05-{i+1:02d}T10:00:00+00:00",
            })
            events.append(_au(f"s{i:02d}", "p",
                              f"2026-05-{i+1:02d}T10:05:00+00:00",
                              "claude-sonnet-4-6", 100, 50))
        result = aggregate_session_breakdown(events, top_n=20)
        self.assertEqual(len(result), 20)

    def test_default_top_n_is_20(self):
        self.assertEqual(TOP_N_SESSIONS, 20)

    def test_empty_events_returns_empty_list(self):
        self.assertEqual(aggregate_session_breakdown([]), [])

    def test_unknown_model_attributed_to_sonnet_fallback(self):
        events = [
            {"event_type": "session_start", "session_id": "s1", "project": "p",
             "timestamp": "2026-05-01T10:00:00+00:00"},
            _au("s1", "p", "2026-05-01T10:05:00+00:00", "claude-future-99", 1_000_000, 0),
        ]
        result = aggregate_session_breakdown(events)
        self.assertEqual(len(result), 1)
        # Sonnet fallback → 1M input × $3 = $3.0
        self.assertEqual(result[0]["estimated_cost_usd"], 3.0)
        # models 集計には raw model 名を保持 (fallback の事実は cost にだけ反映、UI を毒さない)
        self.assertEqual(result[0]["models"], {"claude-future-99": 1})

    def test_session_subagent_count_matches_metrics(self):
        # subagent 1 件 (PostToolUse 単独 invocation) の session を集計し、
        # session_subagent_counts と aggregate_subagent_metrics の合計が一致する drift guard。
        # Issue #109: session_breakdown render 対象にするため assistant_usage を 1 件追加
        events = [
            {"event_type": "session_start", "session_id": "s1", "project": "p",
             "timestamp": "2026-05-01T10:00:00+00:00"},
            _au("s1", "p", "2026-05-01T10:04:00+00:00", "claude-sonnet-4-6", 100, 50),
            {"event_type": "subagent_start", "session_id": "s1", "subagent_type": "Explore",
             "timestamp": "2026-05-01T10:05:00+00:00", "tool_use_id": "toolu_1",
             "duration_ms": 1200, "permission_mode": "default"},
        ]
        result = aggregate_session_breakdown(events)
        self.assertEqual(result[0]["subagent_count"], 1)

    def test_models_chip_format_multi_model(self):
        # 1 session 内で model 切替がある場合、models dict が両方 count を持つ
        events = [
            {"event_type": "session_start", "session_id": "s1", "project": "p",
             "timestamp": "2026-05-01T10:00:00+00:00"},
            _au("s1", "p", "2026-05-01T10:05:00+00:00", "claude-opus-4-7", 1000, 500, msg_id="m1"),
            _au("s1", "p", "2026-05-01T10:10:00+00:00", "claude-haiku-4-5", 1000, 500, msg_id="m2"),
            _au("s1", "p", "2026-05-01T10:15:00+00:00", "claude-haiku-4-5", 1000, 500, msg_id="m3"),
        ]
        result = aggregate_session_breakdown(events)
        self.assertEqual(result[0]["models"], {
            "claude-opus-4-7": 1,
            "claude-haiku-4-5": 2,
        })

    def test_service_tier_breakdown(self):
        # priority / standard 混在 + 欠損ケース。欠損は breakdown に出さない
        events = [
            {"event_type": "session_start", "session_id": "s1", "project": "p",
             "timestamp": "2026-05-01T10:00:00+00:00"},
            _au("s1", "p", "2026-05-01T10:05:00+00:00", "claude-sonnet-4-6", 100, 0,
                tier="priority", msg_id="m1"),
            _au("s1", "p", "2026-05-01T10:06:00+00:00", "claude-sonnet-4-6", 100, 0,
                tier="standard", msg_id="m2"),
            _au("s1", "p", "2026-05-01T10:07:00+00:00", "claude-sonnet-4-6", 100, 0,
                tier="standard", msg_id="m3"),
            _au("s1", "p", "2026-05-01T10:08:00+00:00", "claude-sonnet-4-6", 100, 0,
                tier=None, msg_id="m4"),
        ]
        result = aggregate_session_breakdown(events)
        self.assertEqual(
            result[0]["service_tier_breakdown"],
            {"priority": 1, "standard": 2},  # null は記録しない
        )

    def test_session_without_session_start_dropped(self):
        # session_start を持たない session は orphan として breakdown に出さない
        events = [
            _au("s_orphan", "p", "2026-05-01T10:05:00+00:00", "claude-sonnet-4-6", 100, 0),
        ]
        self.assertEqual(aggregate_session_breakdown(events), [])


if __name__ == "__main__":
    unittest.main()
