"""tests/_model_family_cases.py — model 名 → family の対応表。

Python (`analyzer.cost.infer_model_family`) と JS (`inferModelFamily`) は 1:1 の契約なので、
両方のテストがこの表を使う。
"""

MODEL_FAMILY_CASES = [
    ("claude-fable-5", "fable"),
    ("claude-fable-5-2", "fable"),
    ("claude-fable-5[1m]", "fable"),
    ("claude-mythos-5", "fable"),
    ("claude-mythos-5-2", "fable"),
    ("claude-mythos-5-1[1m]", "fable"),
    ("Claude-Mythos-5", "fable"),
    ("claude-opus-5-6", "opus"),
    ("claude-sonnet-5-6", "sonnet"),
    ("claude-haiku-5-5", "haiku"),
    ("claude-3-5-haiku-20241022", "haiku"),
    ("fable-opus-mix", "fable"),
    ("mythos-opus-mix", "fable"),
    ("opus-haiku-mix", "opus"),
    ("claude-future-99", "sonnet"),
    ("", "sonnet"),
    (None, "sonnet"),
    # 実モデルではないので、どの family にも入れない
    ("<synthetic>", None),
    # 除くのは完全一致のみ。似た名前の未知モデルは sonnet に寄せる
    ("claude-synthetic-1", "sonnet"),
]
