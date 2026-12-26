"""analyzer/cost.py — assistant_usage events から session 単位の cost を導出する純関数群。

Issue #99 / v0.8.0〜。`docs/reference/cost-calculation-design.md` §9-§10 で
採用した「per-message 集計 (raw token + model 永続化、表示時にオンデマンド計算)」
方針の実装。価格表は **DB / event log に保存しない**: 価格改定があれば
本 module の `MODEL_PRICING` を update するだけで全期間の cost が再計算される。

## 価格表の出典 (verbatim pin)

価格は 2026-05-06 に Anthropic 公式 docs から目視で pin した:
  https://platform.claude.com/docs/en/about-claude/pricing

「Model pricing」table の値を **per-1M-token USD** で転記。本表記は cost を
USD per 1M token で揃える AgenticSec / cost-calculation-design.md §2 の慣習に従う。
Fable 5 / Opus 4.8 の 2 行は 2026-06-11 に同 URL から追加 pin (Issue #128)。
Opus 5 / Sonnet 5 の 2 行は 2026-08-15 に同 URL から追加 pin。同日時点で
既存 15 行の単価に改定は無く、追加のみ。
Fable / Mythos 5.1・5.2、Mythos 5、Opus / Sonnet 5.5・5.6、Haiku 5.5 の 10 行は
2026-12-24 に同 URL から追加 pin (Issue #139)。cache_read の倍率は model により
0.1x / 0.05x / 0.025x と異なるため、input からの導出はせず単価を直接持つ。
1h cache_creation 列も同日に追加。公式表から消えた 3.x の行だけは、同ページの
倍率規則 (1h cache write = base input の 2x) から算出した値。
Haiku 5.5 の「prompt 100K 超」の行も 2026-12-24 に同 URL から pin (Issue #151)。

| Model              | 公式 model ID prefix     | input | output | cache_read | 5m cache_creation | 1h cache_creation |
|--------------------|--------------------------|-------|--------|------------|-------------------|-------------------|
| Claude Fable 5.2   | `claude-fable-5-2`       | $8    | $40    | $0.20      | $10               | $16               |
| Claude Mythos 5.2  | `claude-mythos-5-2`      | $8    | $40    | $0.20      | $10               | $16               |
| Claude Fable 5.1   | `claude-fable-5-1`       | $10   | $50    | $0.25      | $12.50            | $20               |
| Claude Mythos 5.1  | `claude-mythos-5-1`      | $10   | $50    | $0.25      | $12.50            | $20               |
| Claude Fable 5     | `claude-fable-5`         | $10   | $50    | $1         | $12.50            | $20               |
| Claude Mythos 5    | `claude-mythos-5`        | $10   | $50    | $1         | $12.50            | $20               |
| Claude Opus 5.6    | `claude-opus-5-6`        | $4    | $20    | $0.20      | $5                | $8                |
| Claude Opus 5.5    | `claude-opus-5-5`        | $4    | $20    | $0.20      | $5                | $8                |
| Claude Opus 5      | `claude-opus-5`          | $5    | $25    | $0.50      | $6.25             | $10               |
| Claude Opus 4.8    | `claude-opus-4-8`        | $5    | $25    | $0.50      | $6.25             | $10               |
| Claude Opus 4.7    | `claude-opus-4-7`        | $5    | $25    | $0.50      | $6.25             | $10               |
| Claude Opus 4.6    | `claude-opus-4-6`        | $5    | $25    | $0.50      | $6.25             | $10               |
| Claude Opus 4.5    | `claude-opus-4-5`        | $5    | $25    | $0.50      | $6.25             | $10               |
| Claude Opus 4.1    | `claude-opus-4-1`        | $15   | $75    | $1.50      | $18.75            | $30               |
| Claude Opus 4      | `claude-opus-4`          | $15   | $75    | $1.50      | $18.75            | $30               |
| Claude Sonnet 5.6  | `claude-sonnet-5-6`      | $2    | $10    | $0.10      | $2.50             | $4                |
| Claude Sonnet 5.5  | `claude-sonnet-5-5`      | $2    | $10    | $0.10      | $2.50             | $4                |
| Claude Sonnet 5    | `claude-sonnet-5`        | $2    | $10    | $0.20      | $2.50             | $4                |
| Claude Sonnet 4.6  | `claude-sonnet-4-6`      | $3    | $15    | $0.30      | $3.75             | $6                |
| Claude Sonnet 4.5  | `claude-sonnet-4-5`      | $3    | $15    | $0.30      | $3.75             | $6                |
| Claude Sonnet 4    | `claude-sonnet-4`        | $3    | $15    | $0.30      | $3.75             | $6                |
| Claude Haiku 5.5 (prompt 100K 以下) | `claude-haiku-5-5` | $0.10 | $0.50 | $0.01 | $0.125        | $0.20             |
| Claude Haiku 5.5 (prompt 100K 超)   | `claude-haiku-5-5` | $0.50 | $2.50 | $0.05 | $0.625        | $1                |
| Claude Haiku 4.5   | `claude-haiku-4-5`       | $1    | $5     | $0.10      | $1.25             | $2                |
| Claude Sonnet 3.7  | `claude-3-7-sonnet`      | $3    | $15    | $0.30      | $3.75             | $6                |
| Claude Sonnet 3.5  | `claude-3-5-sonnet`      | $3    | $15    | $0.30      | $3.75             | $6                |
| Claude Haiku 3.5   | `claude-3-5-haiku`       | $0.80 | $4     | $0.08      | $1                | $1.60             |
| Claude Haiku 3     | `claude-3-haiku`         | $0.25 | $1.25  | $0.03      | $0.30             | $0.50             |
| Claude Opus 3      | `claude-3-opus`          | $15   | $75    | $1.50      | $18.75            | $30               |

**Naming convention 注意**: Claude 4.x は `claude-{model}-{version}` (例:
`claude-haiku-4-5-20251001`)、Claude 3.x は `claude-{version}-{model}-{date}`
(例: `claude-3-5-haiku-20241022`) と order が逆。token-boundary prefix match は
両方の convention をそのまま受ける (`_get_pricing` の longest-prefix logic で
正しい model に hit する)。codex review Round 2 / P2 で指摘されたため pin。

## prompt の長さで変わる単価 (Issue #151)

Haiku 5.5 は prompt が 100,000 token を超える request で、output を含む全単価が変わる。
ちょうど 100,000 は安い方。prompt の長さは input + cache read + cache write の合計で、
request (= message) ごとに判定する。出典は上記 URL の「Long context pricing」(2026-12-24 確認)。

## fast mode の単価 (Issue #151)

`assistant_usage.speed` が `"fast"` の message に適用する。input / output は 2026-12-24 に次の 2 ページで確認した:
  https://platform.claude.com/docs/en/about-claude/pricing (Fast mode pricing)
  https://platform.claude.com/docs/en/build-with-claude/fast-mode (Pricing)
公式表に cache の列は無い。「Prompt caching multipliers apply on top of fast mode prices」に従い、
model ごとの cache 倍率を fast の input 単価に掛けた値を持つ。

| Model             | input | output | cache_read     | 5m cache_creation (1.25x) | 1h cache_creation (2x) |
|-------------------|-------|--------|----------------|---------------------------|------------------------|
| Claude Fable 5.2  | $16   | $80    | $0.40 (0.025x) | $20                       | $32                    |
| Claude Mythos 5.2 | $16   | $80    | $0.40 (0.025x) | $20                       | $32                    |
| Claude Opus 5.6   | $8    | $40    | $0.40 (0.05x)  | $10                       | $16                    |
| Claude Opus 5.5   | $8    | $40    | $0.40 (0.05x)  | $10                       | $16                    |
| Claude Opus 5     | $10   | $50    | $1 (0.1x)      | $12.50                    | $20                    |

表に無い model で `"fast"` が記録されていた場合は、割増額が分からないため standard の単価で計算する。

## 既知 limitation (cost-calculation-design.md §10 / 設計判断)

- **TTL 内訳の無い event は 5m 単価**: cache write は 5m (1.25x base) と 1h (2x base) で
  単価が異なる。`assistant_usage.cache_creation_1h_tokens` があれば 1h 分を 1h 単価で
  計算するが、記録前の既存 event (key 欠損) と内訳の無い transcript 由来の event (null) は
  TTL を判別できないため全量を 5m 単価とする。1h を使っていた期間は過小計上になる (Issue #139)。
- **`speed` の無い event は standard 単価**: 記録前の既存 event は fast mode だったかを
  判別できない。fast mode を使っていた期間は過小計上になる (Issue #151)。
- **Microsoft Foundry の fast mode は未対応**: `speed` ではなく `-fast` で終わる model ID
  (`claude-opus-5-5-fast` など) で指定する。`speed` に `"fast"` が記録されなければ、
  prefix match で元の model の standard 単価になる。
- **`inference_geo` の 1.1x multiplier 未適用**: data-residency 機能 (US-only routing)
  使用時 +10% だが、global routing が default のため大半は影響なし。本 module は
  applied として扱わない (= silent under-estimate になる data-residency ユーザーは
  少数前提)。`assistant_usage.inference_geo` には raw 値が記録される。
- **Sonnet 4.6 fallback**: 未知 model は Sonnet 4.6 rate で計算 (cost-calculation-design.md
  §2 の中央値プロキシ規律)。新 model 登場で UI が壊れない / panel が空にならない安全側設計。
- **値の "参考性"**: cost は実測 token × 価格表掛け算による参考値。価格改定で
  過去値も動く (DB に snapshot しない方針 / cost-calculation-design.md §4 trade-off)。
  監査用途は scope 外。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from analyzer.subagent import session_subagent_counts


TOP_N_SESSIONS = 20


class ModelPricing(NamedTuple):
    """per-1M-token USD rate. cache_creation は 5m TTL、cache_creation_1h は 1h TTL の単価。"""
    input: float
    output: float
    cache_read: float
    cache_creation: float
    cache_creation_1h: float


# 公式値 verbatim pin (2026-05-06、出典 module docstring)。
# key は **公式 model ID prefix** (date suffix なし)。`_get_pricing` の
# longest-prefix match が `claude-haiku-4-5-20251001` (4.x) も
# `claude-3-5-haiku-20241022` (3.x) も正しい model に解決する。
MODEL_PRICING: dict[str, ModelPricing] = {
    # Claude 5.x / 4.x: naming convention は `claude-{model}-{version}-{date?}`
    "claude-fable-5-2":  ModelPricing(input=8.00,  output=40.00, cache_read=0.20, cache_creation=10.00, cache_creation_1h=16.00),
    "claude-mythos-5-2": ModelPricing(input=8.00,  output=40.00, cache_read=0.20, cache_creation=10.00, cache_creation_1h=16.00),
    "claude-fable-5-1":  ModelPricing(input=10.00, output=50.00, cache_read=0.25, cache_creation=12.50, cache_creation_1h=20.00),
    "claude-mythos-5-1": ModelPricing(input=10.00, output=50.00, cache_read=0.25, cache_creation=12.50, cache_creation_1h=20.00),
    "claude-fable-5":    ModelPricing(input=10.00, output=50.00, cache_read=1.00, cache_creation=12.50, cache_creation_1h=20.00),
    "claude-mythos-5":   ModelPricing(input=10.00, output=50.00, cache_read=1.00, cache_creation=12.50, cache_creation_1h=20.00),
    "claude-opus-5-6":   ModelPricing(input=4.00,  output=20.00, cache_read=0.20, cache_creation=5.00, cache_creation_1h=8.00),
    "claude-opus-5-5":   ModelPricing(input=4.00,  output=20.00, cache_read=0.20, cache_creation=5.00, cache_creation_1h=8.00),
    "claude-opus-5":     ModelPricing(input=5.00,  output=25.00, cache_read=0.50, cache_creation=6.25, cache_creation_1h=10.00),
    "claude-opus-4-8":   ModelPricing(input=5.00,  output=25.00, cache_read=0.50, cache_creation=6.25, cache_creation_1h=10.00),
    "claude-opus-4-7":   ModelPricing(input=5.00,  output=25.00, cache_read=0.50, cache_creation=6.25, cache_creation_1h=10.00),
    "claude-opus-4-6":   ModelPricing(input=5.00,  output=25.00, cache_read=0.50, cache_creation=6.25, cache_creation_1h=10.00),
    "claude-opus-4-5":   ModelPricing(input=5.00,  output=25.00, cache_read=0.50, cache_creation=6.25, cache_creation_1h=10.00),
    "claude-opus-4-1":   ModelPricing(input=15.00, output=75.00, cache_read=1.50, cache_creation=18.75, cache_creation_1h=30.00),
    "claude-opus-4":     ModelPricing(input=15.00, output=75.00, cache_read=1.50, cache_creation=18.75, cache_creation_1h=30.00),
    "claude-sonnet-5-6": ModelPricing(input=2.00,  output=10.00, cache_read=0.10, cache_creation=2.50, cache_creation_1h=4.00),
    "claude-sonnet-5-5": ModelPricing(input=2.00,  output=10.00, cache_read=0.10, cache_creation=2.50, cache_creation_1h=4.00),
    # Sonnet 5 は launch 時 $2/$10 を「2026-08-31 までの導入価格」として告知していたが、
    # 2026-08-10 に標準価格化され 9/1 の $3/$15 への値上げは撤回された。よって
    # 期間で切り替わる rate table は持たない (単一 rate で足りる)。
    "claude-sonnet-5":   ModelPricing(input=2.00,  output=10.00, cache_read=0.20, cache_creation=2.50, cache_creation_1h=4.00),
    "claude-sonnet-4-6": ModelPricing(input=3.00,  output=15.00, cache_read=0.30, cache_creation=3.75, cache_creation_1h=6.00),
    "claude-sonnet-4-5": ModelPricing(input=3.00,  output=15.00, cache_read=0.30, cache_creation=3.75, cache_creation_1h=6.00),
    "claude-sonnet-4":   ModelPricing(input=3.00,  output=15.00, cache_read=0.30, cache_creation=3.75, cache_creation_1h=6.00),
    # prompt が 100K token 以下のときの単価。超えたときは LONG_PROMPT_PRICING
    "claude-haiku-5-5":  ModelPricing(input=0.10,  output=0.50,  cache_read=0.01, cache_creation=0.125, cache_creation_1h=0.20),
    "claude-haiku-4-5":  ModelPricing(input=1.00,  output=5.00,  cache_read=0.10, cache_creation=1.25, cache_creation_1h=2.00),
    # Claude 3.x: naming convention は `claude-{version}-{model}-{date}` で 4.x と逆順 (codex review Round 2 / P2)。
    # 古い transcript / archive backfill (Issue #104) で当たる可能性があるため明示 pin。
    "claude-3-7-sonnet": ModelPricing(input=3.00,  output=15.00, cache_read=0.30, cache_creation=3.75, cache_creation_1h=6.00),
    "claude-3-5-sonnet": ModelPricing(input=3.00,  output=15.00, cache_read=0.30, cache_creation=3.75, cache_creation_1h=6.00),
    "claude-3-5-haiku":  ModelPricing(input=0.80,  output=4.00,  cache_read=0.08, cache_creation=1.00, cache_creation_1h=1.60),
    "claude-3-haiku":    ModelPricing(input=0.25,  output=1.25,  cache_read=0.03, cache_creation=0.30, cache_creation_1h=0.50),
    "claude-3-opus":     ModelPricing(input=15.00, output=75.00, cache_read=1.50, cache_creation=18.75, cache_creation_1h=30.00),
}

DEFAULT_PRICING: ModelPricing = MODEL_PRICING["claude-sonnet-4-6"]

# prompt がこの token 数を「超えた」message に LONG_PROMPT_PRICING を適用する
LONG_PROMPT_THRESHOLD_TOKENS = 100_000

# 公式値 verbatim pin (2026-12-24)。key は MODEL_PRICING と同じ。載っていない model は長さで変わらない。
LONG_PROMPT_PRICING: dict[str, ModelPricing] = {
    "claude-haiku-5-5": ModelPricing(input=0.50, output=2.50, cache_read=0.05, cache_creation=0.625, cache_creation_1h=1.00),
}

# speed="fast" の単価。input / output は公式値、cache は model ごとの倍率から算出 (2026-12-24)。
# key は MODEL_PRICING と同じ。公式表に載っている model だけを持つ。
FAST_MODE_PRICING: dict[str, ModelPricing] = {
    "claude-fable-5-2":  ModelPricing(input=16.00, output=80.00, cache_read=0.40, cache_creation=20.00, cache_creation_1h=32.00),
    "claude-mythos-5-2": ModelPricing(input=16.00, output=80.00, cache_read=0.40, cache_creation=20.00, cache_creation_1h=32.00),
    "claude-opus-5-6":   ModelPricing(input=8.00,  output=40.00, cache_read=0.40, cache_creation=10.00, cache_creation_1h=16.00),
    "claude-opus-5-5":   ModelPricing(input=8.00,  output=40.00, cache_read=0.40, cache_creation=10.00, cache_creation_1h=16.00),
    "claude-opus-5":     ModelPricing(input=10.00, output=50.00, cache_read=1.00, cache_creation=12.50, cache_creation_1h=20.00),
}


def _resolve_pricing_key(model: str) -> str | None:
    """model ID → 価格表の key (suffix 正規化 + longest-prefix match)。未知 model は None。

    Anthropic は date-suffix 付き ID (`claude-haiku-4-5-20251001`) を返すことがあるため
    完全一致だけでなく **token-boundary prefix match** も許容する。

    Prefix collision の取り扱い: `claude-opus-4` と `claude-opus-4-5` のように
    片方が他方の prefix になる場合は **longest match wins** ($15 と $5 が
    別物なので取り違えると致命的)。

    `[1m]` 等の context-window suffix は `-` boundary prefix match に乗らない
    (`"claude-fable-5[1m]"` は `"claude-fable-5-"` で始まらない) ため、冒頭の
    正規化で吸収する (Issue #128)。
    """
    # `[` は context-window マーカー予約 (`[1m]` = 1M context 利用) であり別モデル
    # ではないため、base model と同価格に解決する。公式 pricing (2026-06-11 確認)
    # で 1M context は標準料金。`[...]` 変種が premium 価格を持つモデルが現れたら
    # 本正規化を再設計する (cost-calculation-design.md にも同不変条件を明記)。
    model = model.split("[", 1)[0]
    if model in MODEL_PRICING:
        return model
    # 末尾に "-" を付けて prefix match することで、`claude-opus-4` が
    # `claude-opus-4-5-20260101` の prefix として **同じ** に扱われない:
    # `claude-opus-4-` と `claude-opus-4-5-` の両方が startswith で hit するため
    # longest match を取れば 4-5 が勝つ。
    matches = [p for p in MODEL_PRICING if model.startswith(p + "-")]
    return max(matches, key=len) if matches else None


def _get_pricing(model: str, prompt_tokens: int = 0, speed: str | None = None) -> ModelPricing:
    """model・prompt の長さ・speed から単価を選ぶ。未知 model は Sonnet fallback。"""
    key = _resolve_pricing_key(model)
    if key is None:
        return DEFAULT_PRICING
    if speed == "fast" and key in FAST_MODE_PRICING:
        return FAST_MODE_PRICING[key]
    if prompt_tokens > LONG_PROMPT_THRESHOLD_TOKENS and key in LONG_PROMPT_PRICING:
        return LONG_PROMPT_PRICING[key]
    return MODEL_PRICING[key]


def calculate_message_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_creation_tokens: int,
    cache_creation_1h_tokens: int = 0,
    speed: str | None = None,
) -> float:
    """1 assistant message の cost (USD) を 4 桁精度で返す純関数。

    数式: `(tokens / 1_000_000) × per-1M-rate` を token 種別ごとに合算。
    `cache_creation_tokens` は 5m + 1h の合計、`cache_creation_1h_tokens` はその内数。
    内訳が不明なら 1h を 0 とし、全量を 5m 単価で計算する。
    prompt の長さは input + cache read + cache write で、cache write は 1h 分を含む合計を 1 度だけ足す。
    `speed` は `"fast"` のときだけ単価を変え、それ以外の値はすべて standard とする。
    丸め: USD 0.0001 = 1/100 セント精度 (cost-calculation-design.md §3 と同じ)。
    """
    p = _get_pricing(model, input_tokens + cache_read_tokens + cache_creation_tokens, speed)
    cost = (
        (input_tokens / 1_000_000) * p.input
        + (output_tokens / 1_000_000) * p.output
        + (cache_read_tokens / 1_000_000) * p.cache_read
        + ((cache_creation_tokens - cache_creation_1h_tokens) / 1_000_000) * p.cache_creation
        + (cache_creation_1h_tokens / 1_000_000) * p.cache_creation_1h
    )
    return round(cost, 4)


def calculate_event_cost(ev: dict) -> float:
    """`assistant_usage` event 1 件の cost (USD) を返す純関数。

    集計側は field を自分で取り出さず、必ずこれを使う。field の欠損 / null は 0 とする。
    """
    return calculate_message_cost(
        ev.get("model") or "",
        int(ev.get("input_tokens") or 0),
        int(ev.get("output_tokens") or 0),
        int(ev.get("cache_read_tokens") or 0),
        int(ev.get("cache_creation_tokens") or 0),
        int(ev.get("cache_creation_1h_tokens") or 0),
        speed=ev.get("speed"),
    )


_FAMILY_CANONICAL_ORDER = ("fable", "opus", "sonnet", "haiku")


# Claude Code が API を呼ばずに作る assistant message (API エラーの表示など) の model 名
_SYNTHETIC_MODEL = "<synthetic>"


def infer_model_family(model: str | None) -> str | None:
    """raw model ID → 'fable' / 'opus' / 'sonnet' / 'haiku' family 文字列.

    `<synthetic>` は実モデルではないので None を返す (Issue #149)。

    substring match (lowercase)。Mythos は 'fable' に含める (Issue #149)。
    未知 model や空文字 / None は 'sonnet' fallback
    (= `DEFAULT_PRICING` (sonnet-4-6) と意味論を一致させ、cost 推計と family
    rollup の double standard を作らない、cost-calculation-design.md §10 整合)。

    JS 側の `inferModelFamily` (45_renderers_sessions.js) と semantics を 1:1 に
    保つことを load-bearing 規約とする。priority 順は fable → opus → haiku →
    sonnet で、複数を含む model 名 (例: "fable-opus-mix") は先勝ちとする
    (= prefix match の `_get_pricing` とは別の抽象階層、Issue #106 plan R7 /
    Phase 1 `TestPricingHelperSemanticsContrast` で test レベルの drift guard 済)。
    """
    if model == _SYNTHETIC_MODEL:
        return None
    m = (model or "").lower()
    # Mythos は同世代の Fable と同じ単価で提供先も限られるため、独立した family にしない
    if "fable" in m or "mythos" in m:
        return "fable"
    if "opus" in m:
        return "opus"
    if "haiku" in m:
        return "haiku"
    if "sonnet" in m:
        return "sonnet"
    return "sonnet"


def is_model_usage(ev: dict) -> bool:
    """実モデルの応答を表す `assistant_usage` event か。

    message 数・token・cost・session の活動を数えるときは、event_type を直接比べず
    これを使う。`<synthetic>` は usage.jsonl と archive に記録されている。
    """
    return (
        ev.get("event_type") == "assistant_usage"
        and infer_model_family(ev.get("model")) is not None
    )


def aggregate_model_distribution(events: list[dict]) -> dict:
    """events から family rollup の messages / cost 分布を組み立てる純関数 (Issue #106).

    出力形:
        {
            "families": [
                {"family": "fable",  "messages": int, "messages_pct": float,
                 "cost_usd": float, "cost_pct": float},
                ... (opus, sonnet, haiku 同形)
            ],
            "messages_total": int,
            "cost_total": float,
        }

    contract 不変条件:
    - `families` は **常に 4 行** (fable → opus → sonnet → haiku, canonical 固定順)。
      family 数が 0〜3 でも未出現 family は messages=0 行で埋める
    - 空 events / `messages_total == 0` のとき `messages_pct = 0.0` (NaN guard)
    - `cost_total == 0` のとき `cost_pct = 0.0` (NaN guard)
    - 未知 model は `infer_model_family` の sonnet fallback で sonnet 行に集計、
      cost は `calculate_message_cost` の DEFAULT_PRICING (sonnet-4-6) で推計
    - `cost_usd` / `cost_total` は 4 桁丸め (cost-calculation-design.md §3 慣習)
    - `*_pct` は **server 側で丸めない**。AC 「合計 ±0.5%」を満たすため UI 側で丸める
    """
    messages: dict[str, int] = {f: 0 for f in _FAMILY_CANONICAL_ORDER}
    cost: dict[str, float] = {f: 0.0 for f in _FAMILY_CANONICAL_ORDER}

    for ev in events:
        if not is_model_usage(ev):
            continue
        model = ev.get("model", "") or ""
        fam = infer_model_family(model)
        messages[fam] += 1
        cost[fam] += calculate_event_cost(ev)

    messages_total = sum(messages.values())
    cost_total = round(sum(cost.values()), 4)

    families = []
    for fam in _FAMILY_CANONICAL_ORDER:
        m = messages[fam]
        c = round(cost[fam], 4)
        families.append({
            "family": fam,
            "messages": m,
            "messages_pct": (m / messages_total) if messages_total else 0.0,
            "cost_usd": c,
            "cost_pct": (c / cost_total) if cost_total else 0.0,
        })

    return {
        "families": families,
        "messages_total": messages_total,
        "cost_total": cost_total,
    }


def calculate_session_cost(events_for_session: list[dict]) -> float:
    """events list から実モデルの `assistant_usage` event のみを取り出し session cost を合算。

    cost-calculation-design.md §5 の「model 別集約 → reduce 合算」を踏襲: 各 event は
    既に model 単位の (token, rate) ペアを持つので、per-event cost を sum するだけで
    混在 sum の罠を踏まない (= `calculate_event_cost` 内で model 別 rate が当たる)。
    """
    total = 0.0
    for ev in events_for_session:
        if not is_model_usage(ev):
            continue
        total += calculate_event_cost(ev)
    return round(total, 4)


def _parse_iso(ts: object) -> datetime | None:
    """timezone の無い値は UTC とみなす。混ざっていても比較と引き算ができるようにするため。"""
    if not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _boundaries_in_time_order(events: list[dict]) -> list[tuple[datetime, dict]]:
    """`session_start` / `session_end` を時刻順に並べる。timestamp が不正なものは除く。

    同時刻なら開始を先にする。記録順に任せると、終了済みか進行中かが記録順で変わるため。
    """
    timed = [
        (at, ev)
        for ev in events
        if ev.get("event_type") in ("session_start", "session_end")
        and (at := _parse_iso(ev.get("timestamp"))) is not None
    ]
    return sorted(timed, key=lambda b: (b[0], b[1]["event_type"] == "session_end"))


def _end_and_duration(boundaries: list[tuple[datetime, dict]]) -> tuple[str | None, float | None]:
    """時刻順の boundaries から `(ended_at, duration_seconds)` を求める (Issue #160)。

    最後が `session_start` なら進行中とみなし、どちらも None。所要時間は session を開いていた
    区間の合計で、終了から再開までの時間を含まない。
    """
    if not boundaries or boundaries[-1][1]["event_type"] == "session_start":
        return None, None
    open_intervals: list[timedelta] = []
    opened_at: datetime | None = None
    for at, ev in boundaries:
        if ev["event_type"] == "session_start":
            # compact や、終了の記録が無いままの resume でも発火するので、区間の途中の分は無視する
            opened_at = opened_at or at
        elif opened_at is not None:
            open_intervals.append(at - opened_at)
            opened_at = None
    duration = sum(open_intervals, timedelta()).total_seconds() if open_intervals else None
    return boundaries[-1][1]["timestamp"], duration


def _build_session_row(
    session_id: str,
    boundary_evs: list[dict],
    content_evs: list[dict],
    subagent_count: int,
) -> dict | None:
    """1 session 分の events から row dict を組み立てる。

    boundary_evs (= unfiltered full events): `session_start` / `session_end` の lookup 専用。
    period 跨ぎ session で session_start が pre-cutoff にあっても、period content は
    in-period 限定で count しつつ session 自体は render するために boundary だけ
    全期間を見る (codex review Round 1 / period cross-cutoff regression 修正)。

    content_evs (= period-filtered subset): `assistant_usage` / `skill_tool` /
    `user_slash_command` の集計。tokens / cost / models / service_tier_breakdown /
    skill_count はすべて in-period のみで count される。

    boundary_evs に session_start を持たない session (orphan) は None を返して
    caller 側で drop する。
    """
    starts = [e for e in boundary_evs if e.get("event_type") == "session_start"]
    if not starts:
        return None
    usage_evs = [e for e in content_evs if is_model_usage(e)]
    skill_evs = [
        e for e in content_evs
        if e.get("event_type") in ("skill_tool", "user_slash_command")
    ]

    boundaries = _boundaries_in_time_order(boundary_evs)
    first_start = next(
        (ev for _, ev in boundaries if ev["event_type"] == "session_start"), starts[0]
    )
    # 並べ替えで比較するので、不正な値でも文字列にそろえる
    started_at = str(first_start.get("timestamp") or "")
    ended_at, duration_seconds = _end_and_duration(boundaries)

    project = first_start.get("project") or ""

    models: dict[str, int] = {}
    tokens = {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0}
    service_tier_breakdown: dict[str, int] = {}
    cost_total = 0.0
    for u in usage_evs:
        m = u.get("model", "") or ""
        models[m] = models.get(m, 0) + 1

        in_t = int(u.get("input_tokens") or 0)
        out_t = int(u.get("output_tokens") or 0)
        cr_t = int(u.get("cache_read_tokens") or 0)
        cc_t = int(u.get("cache_creation_tokens") or 0)
        tokens["input"] += in_t
        tokens["output"] += out_t
        tokens["cache_read"] += cr_t
        tokens["cache_creation"] += cc_t

        # service_tier は欠損 / null を breakdown に出さない (real value のみ集計)
        tier = u.get("service_tier")
        if tier:
            service_tier_breakdown[tier] = service_tier_breakdown.get(tier, 0) + 1

        cost_total += calculate_event_cost(u)

    return {
        "session_id": session_id,
        "project": project,
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_seconds": duration_seconds,
        "models": models,
        "tokens": tokens,
        "estimated_cost_usd": round(cost_total, 4),
        "service_tier_breakdown": service_tier_breakdown,
        "skill_count": len(skill_evs),
        "subagent_count": subagent_count,
    }


def aggregate_session_breakdown(
    events: list[dict],
    *,
    period_events: list[dict] | None = None,
    now: datetime | None = None,
    top_n: int = TOP_N_SESSIONS,
) -> list[dict]:
    """events から session 単位の summary list を組み立てて返す。

    出力: `[{session_id, project, started_at, ended_at|null,
            duration_seconds|null, models: {name: count},
            tokens: {input, output, cache_read, cache_creation},
            estimated_cost_usd, service_tier_breakdown: {tier: count},
            skill_count, subagent_count}, ...]`

    sort: `started_at` 降順 (最新 session が先頭)。
    cap: `top_n` (default `TOP_N_SESSIONS = 20`)。

    `now` は将来拡張用 (active session の age 表示等) の hook として受けるが、
    本実装では使わない (= active session は `ended_at = null` / `duration_seconds = null`)。

    引数の使い分け (codex review Round 1 / period cross-cutoff regression 対策):
    - `events`: **全期間 unfiltered events**。`session_start` / `session_end` /
      session pool の boundary 解決に使う。period 跨ぎで session_start が pre-cutoff
      に居る場合でも boundary を見失わないようにここで全期間を保持する
    - `period_events` (optional): **period-filtered subset**。`assistant_usage` /
      `skill_tool` / `user_slash_command` の token / cost / models / service_tier /
      skill_count を in-period 限定で count するための入力。`None` のときは
      `events` を流用 (= period 適用なしと同じ振る舞い、後方互換)
    - **session pool 定義**: `period_events` に **少なくとも 1 件** event があり、
      **かつ `assistant_usage` event が 1 件以上ある** session のみ render 対象
      (Issue #109)。session_start が pre-cutoff でも、in-period に
      assistant_usage event があれば cost/token は in-period 分だけ集計して
      render する (= period 跨ぎ visible)。assistant_usage を 1 件も持たない
      session (= 起動だけ / builtin command のみ / abort) は除外する。
      `<synthetic>` だけの session も、実モデルの応答が無いので同じ扱いにする (Issue #149)。
      `session_stats.total_sessions` (観測総数) は別経路
      (`analyzer.session.count_sessions`) なので本除外の影響を受けない。

    subagent_count は `period_events` 経由で計算 (= in-period invocation のみ count)。
    cost / token と semantics を揃えて in-period 限定とする。
    """
    del now  # 将来拡張用 hook、本実装では未使用

    if period_events is None:
        period_events = events

    # Group full events by session for boundary lookup
    full_by_session: dict[str, list[dict]] = {}
    for ev in events:
        sid = ev.get("session_id", "")
        if not sid:
            continue
        full_by_session.setdefault(sid, []).append(ev)

    # Group period events by session for content lookup
    # かつ session pool (= period 内に少なくとも 1 event ある session) を確定。
    # Issue #109: 同 pass で has_model_usage flag を構築し、empty session
    # (= 実モデルの assistant_usage event 0 件 / 起動だけ / builtin command のみ / abort) を
    # row pool 段階で除外する。`any(...)` 再走を避けて O(N_event) で完結。
    period_by_session: dict[str, list[dict]] = {}
    has_model_usage: dict[str, bool] = {}
    for ev in period_events:
        sid = ev.get("session_id", "")
        if not sid:
            continue
        period_by_session.setdefault(sid, []).append(ev)
        if is_model_usage(ev):
            has_model_usage[sid] = True

    # subagent_count は in-period 限定で計算 (cost/token と semantics を揃える)
    subagent_counts = session_subagent_counts(period_events)

    rows: list[dict] = []
    for sid in period_by_session:
        boundary_evs = full_by_session.get(sid, [])
        content_evs = period_by_session[sid]
        row = _build_session_row(
            sid, boundary_evs, content_evs, subagent_counts.get(sid, 0),
        )
        if row is not None and has_model_usage.get(sid, False):
            rows.append(row)

    rows.sort(key=lambda r: r["started_at"] or "", reverse=True)
    return rows[:top_n]
