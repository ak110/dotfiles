"""`再発防止:`の行の先頭に置く対策の種類の語。  pyfltr: allow-comment

語の定義元は`agent-basics:bugfix/references/prevention-and-ci.md`「`再発防止:`の行」である。
使い手は、原因分析の書き方の説明（`_plan/structure/constants.py`）である。
"""

ADOPTED_KINDS = ("原因の除去", "入力の制限", "判断の集約", "設計", "自動検出")

NOT_ADOPTED_KINDS = ("非欠陥", "被覆", "所有範囲外", "見送り")

UNRESOLVED_KIND = "引き継ぎ"

PREVENTION_KINDS = (*ADOPTED_KINDS, *NOT_ADOPTED_KINDS, UNRESOLVED_KIND)
