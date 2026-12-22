from __future__ import annotations

import re

from agent_toolkit._common import prevention_kinds
from agent_toolkit._common.quotation_heading import QUOTATION_HEADING


def canonical_h2_name(text: str) -> str:
    return _PLAN_H2_CANONICAL_BY_ALIAS.get(text, text)


def h2_aliases(text: str) -> tuple[str, ...]:
    canonical = canonical_h2_name(text)
    return PLAN_H2_ALIASES.get(canonical, (canonical,))


PLAN_H2_OVERVIEW: str = "概要"
PLAN_H2_PROGRESS: str = "進捗ログ（実行時）"

REQUEST_H2_CAUSE: str = "原因分析"
REQUEST_H2_QUOTATION: str = QUOTATION_HEADING

PLAN_H2_LEGACY_PROGRESS: str = "進捗ログ"

PLAN_H2_ALIASES: dict[str, tuple[str, ...]] = {
    PLAN_H2_PROGRESS: (PLAN_H2_PROGRESS, PLAN_H2_LEGACY_PROGRESS),
}
"""新書式の固定H2と、読み取り互換で受理する旧見出しの対応。"""

_PLAN_H2_CANONICAL_BY_ALIAS: dict[str, str] = {
    alias: canonical for canonical, aliases in PLAN_H2_ALIASES.items() for alias in aliases
}

PLAN_METADATA_H3: str = "計画メタ情報"

PLAN_METADATA_DETAIL_FIELD: str = "計画ファイル（詳細）"
"""改訂前の二ファイル計画が持つ計画ファイル（詳細）の参照項目。読み取り互換専用。"""

PLAN_METADATA_RELATED_WI_FIELD: str = "関連WI"
"""新書式計画ファイル（メイン）が入力したWIファイル名と要約を持つ項目。"""

PLAN_METADATA_LEGACY_DETAIL_FIELD: str = "実装詳細"
"""読み取り互換で受理する旧形式の計画ファイル（詳細）参照項目。"""

PLAN_METADATA_LEGACY_RELATED_FEEDBACK_FIELD: str = "関連フィードバック"
"""読み取り互換で受理する改名前の`関連WI`項目。"""

PLAN_METADATA_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    PLAN_METADATA_DETAIL_FIELD: (PLAN_METADATA_DETAIL_FIELD, PLAN_METADATA_LEGACY_DETAIL_FIELD),
    PLAN_METADATA_RELATED_WI_FIELD: (PLAN_METADATA_RELATED_WI_FIELD, PLAN_METADATA_LEGACY_RELATED_FEEDBACK_FIELD),
}
"""計画メタ情報の項目名と、読み取り互換で受理する旧名称の対応。"""

_PLAN_METADATA_CANONICAL_BY_FIELD_ALIAS: dict[str, str] = {
    alias: canonical for canonical, aliases in PLAN_METADATA_FIELD_ALIASES.items() for alias in aliases
}

PLAN_METADATA_MAIN_FIELDS: tuple[str, ...] = (
    "起動経路",
    "対象リポジトリ",
    PLAN_METADATA_RELATED_WI_FIELD,
    "作業種別",
    "ベースコミット",
)
"""新書式計画ファイル（メイン）の計画メタ情報が持つ項目と順序。"""

PLAN_METADATA_CURRENT_FIELDS: tuple[str, ...] = (
    "起動経路",
    "対象リポジトリ",
    PLAN_METADATA_RELATED_WI_FIELD,
    "作業種別",
)
"""現行の計画ファイルと8節形式の計画が持つ計画メタ情報の固定4項目。"""

PLAN_METADATA_BUG_FIELD: str = "計画ファイル（バグ）"
"""8節形式のバグ対応計画だけが末尾に持つ計画メタ情報。読み取り互換専用。"""

PLAN_METADATA_FALLBACK_H2: tuple[str, ...] = ("目的", "実装契約", "背景")
"""正規配置を持たない既存計画で計画メタ情報を読み取る旧配置。読み取り専用の互換形式として使う。"""

PLAN_PROGRESS_TABLE_HEADER: tuple[str, ...] = ("日時", "完了した工程", "結果・特記事項")

PLAN_QUEUE_ID_PATTERN = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9]{3,}\.md$")

_PREVENTION_ADOPTED_WORDS = "・".join(f"`{kind}`" for kind in prevention_kinds.ADOPTED_KINDS)
_PREVENTION_NOT_ADOPTED_WORDS = "・".join(f"`{kind}`" for kind in prevention_kinds.NOT_ADOPTED_KINDS)

CAUSE_RECORD_REQUIRED_LABELS: dict[str, str] = {
    "期待": "起きるはずだったことと、その期待が正しく必要である根拠。見直した場合はその結果",
    "原因": "`<結果の語>・<原因の語>。`で始め、起こしたものと観測の所在を書く。推測は推測と書く",
    "構造": "今あるもののうち、なくせば起きなかったものと観測の所在、検出を遅らせた仕組み。それぞれなければないと判断した根拠",
    "対策": "なくす・単純にする・直す・足すのどれかとその結果。比較して採った理由。または行わない理由",
    "回帰防止": "用いた試験・検査と修正前後の結果。または行わない理由",
    "再発防止": (
        f"採る策は{_PREVENTION_ADOPTED_WORDS}のどれかの語で始め、採用する策と変える成果物、同じ害への既存の対策を探した検索の結果。"
        f"採らない場合は{_PREVENTION_NOT_ADOPTED_WORDS}のどれかの区分名で始めて理由、"
        "未解決で調査へ引き継ぐ場合は`引き継ぎ`と観測した事象・次に確かめる問い・引継先（書き方は`agent-basics:bugfix/references/prevention-and-ci.md`「再発防止の選び方」にある）"
    ),
    "確認": "直ったことを確かめた方法と結果",
}
"""原因分析の記録がバグ単位ごとに必ず持つ行の行頭語と、その行に書く内容。

定義元は`agent-basics:bugfix`の`SKILL.md`「記録」で、書く内容はその文言を写す。
"""

CAUSE_RECORD_OPTIONAL_LABELS: dict[str, str] = {
    "類似見直し": "探した範囲と、一緒に直した箇所",
    "再発": "防げなかった理由の区分の語で始め、前回の対策の所在と種類、今回の対策が原因にどう作用するか",
}
"""任意の行と、条件が成立した時だけ加える行の行頭語と、その行に書く内容。

書く内容の定義元は`agent-basics:bugfix/SKILL.md`「記録」と「再発していた時」である。  pyfltr: allow-comment
"""
