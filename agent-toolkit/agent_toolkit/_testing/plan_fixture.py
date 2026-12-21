# agent-doc-tone: test-data

from __future__ import annotations

import pathlib

from agent_toolkit._common.frontmatter import serialize_frontmatter
from agent_toolkit._common.quotation_heading import QUOTATION_HEADING
from agent_toolkit._plan import structure as _plan_format

BASE_COMMIT: str = "0123456789012345678901234567890123456789"
"""計画メタ情報のベースコミットへ書く参照値。"""

REPOSITORY: str = "/repo"
"""計画メタ情報の対象リポジトリにテストで使う初期値。実在するGitルートとの一致を確かめるテストでは実パスを渡す。"""

VERIFICATION_COMMAND: str = "`pytest`"

IMPLEMENTATION_H3: str = "変更説明"
"""`## 実装資料`直下へ置く自由H3の代表例。"""
IMPLEMENTATION_BODY: str = "対象の構造を更新する。"
COMPLETION_BODY: str = "基準値は診断2件、目標は1件とし、CLIを再実行して標準エラーの行数を測定する。"

BUG_FILLER: str = "発生条件と実際値を記載する。"
TABLE_FILLER: str = "検討結果を記載する。"


def _header_row(header: tuple[str, ...]) -> str:
    return f"| {' | '.join(header)} |\n| {' | '.join('---' for _column in header)} |"


def item_row(name: str, filler: str = TABLE_FILLER) -> str:
    return f"| {name} | {filler} |"


def rows_table(rows: tuple[str, ...], filler: str = TABLE_FILLER) -> str:
    return "\n".join([_header_row(("項目", "内容")), *(item_row(row, filler) for row in rows)])


def cause_record_line(label: str, text: str = BUG_FILLER) -> str:
    return f"- {label}: {'自動検出: ' if label == '再発防止' else ''}{text}"


def cause_record(text: str = BUG_FILLER) -> str:
    return "\n".join(cause_record_line(label, text) for label in _plan_format.CAUSE_RECORD_REQUIRED_LABELS)


LEGACY_CAUSE_TABLE_ROWS: tuple[str, ...] = ("作り込み要因", "見逃し要因")
LEGACY_INVESTIGATION_TABLE_ROWS: tuple[str, ...] = (
    "現象",
    "期待する契約",
    "害の型と反復",
    "対策",
    "回帰防止策",
    "類似見直し観点（作り込み）",
    "類似見直し観点（見逃し）",
    "類似見直しの採否",
    "類似見直し結果",
    "再発防止策（作り込み）",
    "再発防止策（見逃し）",
    "再発防止策の採否",
    "処置が生む問題の検討",
)


def legacy_cause_tables(filler: str = BUG_FILLER) -> str:
    header = ("要因系統", "L1 現象", "L2 判断", "L3 構造", "L4 システム")
    contents = " | ".join(filler for _column in header[1:])
    cause_table = "\n".join([_header_row(header), *(f"| {row} | {contents} |" for row in LEGACY_CAUSE_TABLE_ROWS)])
    return f"{cause_table}\n\n{rows_table(LEGACY_INVESTIGATION_TABLE_ROWS, filler)}"


PROGRESS_TABLE: str = f"{_header_row(('日時', '完了した工程', '結果・特記事項'))}\n"

CURRENT_VERIFICATION_TABLE: str = f"{_header_row(('区分', '検証コマンド'))}\n| 変更範囲の検証 | {VERIFICATION_COMMAND} |\n"

PERMANENCE_ROW: str = "| 更新経路を恒久化する | エージェント提案詳細 | 対象ファイル | 後続の更新でも参照するため。 |"
PERMANENCE_TABLE: str = f"{_header_row(('知見', '出所', '反映先', '根拠'))}\n{PERMANENCE_ROW}"
REFACTORING_ROW: str = "| 判定処理 | 契約が旧い。 | 更新する。 |"
REFACTORING_TABLE: str = f"{_header_row(('対象', '現状の問題', '対応'))}\n{REFACTORING_ROW}"
LEGACY_SIMILAR_REVIEW_SECTION: str = f"### 類似見直し\n\n{rows_table(('母集団', '点検観点', '該当箇所'))}\n\n"
"""廃止済みのH3を持つ既存計画を再現する節。読み取り互換のテストだけに使う。"""


def _permanence_sections() -> str:
    return (
        "## 恒久化・リファクタリング内容\n\n"
        f"### 恒久化\n\n{PERMANENCE_TABLE}\n\n"
        f"### リファクタリング\n\n{REFACTORING_TABLE}\n\n" + LEGACY_SIMILAR_REVIEW_SECTION
    )


WI_FILES: tuple[tuple[str, str], ...] = (
    ("20260817-223603-001.md", "入力の境界を追加確認する"),
    ("20260817-223603-002.md", "保留中の要求を確認する"),
)
"""`関連WI`へ記載するWIファイル名と1行要約。"""

USER_ACTION_SUBJECT: str = "公開契約に必要な変更を実装する"
USER_ACTION_REASON: str = "原文の要求単位は公開契約の修正1件であり、開放性を保ったまま実施範囲とする。"
USER_ACTION_ROW: str = f"| {USER_ACTION_SUBJECT} | ユーザー指示 | 採用 | {USER_ACTION_REASON} |"
PROPOSAL_ACTION_ROW: str = (
    "| 類似するが対象外の記述は変更しない | エージェント提案 | 対象外 | 当初目的と公開契約への影響が無いため。 |"
)
WI_ACTION_REASON: str = "対象外の入力経路は変更しない。要求範囲に含まれないため。"
WI_ACTION_ROW: str = f"| 入力の境界を追加確認する | 人間由来のWI ({WI_FILES[0][0]}) | 部分採用 | {WI_ACTION_REASON} |"

USER_EVENT_HEADING: str = "### ユーザー発言1"
USER_EVENT_TEXT: str = "公開契約に必要な変更だけを実施する。"


def human_action_table(*, wi: bool) -> str:
    rows = [USER_ACTION_ROW, PROPOSAL_ACTION_ROW]
    if wi:
        rows.append(WI_ACTION_ROW)
    return "\n".join([_header_row(("実施内容", "由来", "採否", "根拠")), *rows])


REQUEST_BODY: str = "公開契約の判定を更新し、対象の検査で結果を確認する。"
EVIDENCE_BODY: str = "既存の判定処理を読み、更新が必要な箇所を確かめた。"
QUOTATION_SECTION: str = f"```text\n{USER_EVENT_TEXT}\n```"


def request_plan(
    *,
    repo: str | pathlib.Path = REPOSITORY,
    work_type: str = "通常変更",
    related_wi: tuple[tuple[str, str], ...] = (),
    cause: bool = False,
) -> str:
    bodies = dict(
        zip(
            ("反映内容と反映先", _plan_format.REQUEST_H2_CAUSE, "調査結果と判断根拠", "完成条件", QUOTATION_HEADING),
            (REQUEST_BODY, cause_record(), EVIDENCE_BODY, COMPLETION_BODY, QUOTATION_SECTION),
            strict=True,
        )
    )
    if not cause:
        del bodies[_plan_format.REQUEST_H2_CAUSE]
    request_sections = "".join(f"## {name}\n\n{body}\n\n" for name, body in bodies.items())
    return f"""# 計画の主題

対象の公開契約を更新する。

### 計画メタ情報

- 起動経路: `agent-toolkit:write-plan`
- 対象リポジトリ: `{repo}`
{_related_wi_block(related_wi)}
- 作業種別: {work_type}

## 実施内容

{human_action_table(wi=bool(related_wi))}

{request_sections}## 検証

{CURRENT_VERIFICATION_TABLE}
## 進捗ログ

{PROGRESS_TABLE}"""


def awi_plan(
    *,
    repo: str | pathlib.Path = REPOSITORY,
    work_type: str = "通常変更",
    related_wi: tuple[tuple[str, str], ...] = (),
    cause: bool = False,
) -> str:
    legacy = request_plan(repo=repo, work_type=work_type, related_wi=related_wi, cause=cause)
    summary, rest = legacy.split("### 計画メタ情報", 1)
    body = rest[rest.index("## 反映内容と反映先") : rest.index("## 検証")]
    return serialize_frontmatter(
        {
            "launch_route": "write-plan",
            "target_repo": str(repo),
            "related_wis": [name for name, _summary in related_wi],
            "work_kind": work_type,
        },
        summary + body,
    )


def wi_list_plan(
    *,
    repo: str | pathlib.Path = REPOSITORY,
    related_wi: tuple[tuple[str, str], ...] = (),
    title: str = "計画の主題",
) -> str:
    return serialize_frontmatter(
        {
            "launch_route": "write-plan",
            "target_repo": str(repo),
            "related_wis": [name for name, _summary in related_wi],
        },
        f"# {title}\n",
    )


def eight_section_plan(
    *,
    repo: str | pathlib.Path = REPOSITORY,
    work_type: str = "通常変更",
    related_wi: tuple[tuple[str, str], ...] = (),
) -> str:
    """8節形式の1ファイル計画の正常系本文を返す。保存済みの計画の読み取り互換の試験に使う。"""
    return f"""# 計画の主題

## 概要

対象の公開契約を更新する。

### 計画メタ情報

- 起動経路: `agent-toolkit:write-plan`
- 対象リポジトリ: `{repo}`
{_related_wi_block(related_wi)}
- 作業種別: {work_type}

## 実施内容

{human_action_table(wi=bool(related_wi))}

## 要件・外部仕様

公開契約の判定を更新し、対象の検査で結果を確認する。

### 受入シナリオ

| シナリオ | 由来 | 消費主体と入口 | 利用目的と後続行動 | 操作 | 期待結果 | テスト |
| --- | --- | --- | --- | --- | --- | --- |
| 公開契約の判定 | ユーザー指示 | ユーザーと公開入口 | 判定から次へ進む | \
判定を実行する | 更新後の結果を得る | 公開入口のテスト |

## 恒久化・リファクタリング

### 恒久化

{PERMANENCE_TABLE}

### リファクタリング

{REFACTORING_TABLE}

## 変更履歴

{USER_EVENT_HEADING}

```text
{USER_EVENT_TEXT}
```

## 検証

{CURRENT_VERIFICATION_TABLE}
## 公開工程

なし

## 進捗ログ

{PROGRESS_TABLE}"""


def _related_wi_block(entries: tuple[tuple[str, str], ...]) -> str:
    field = "関連WI"
    if not entries:
        return f"- {field}: なし"
    children = "\n".join(f"  - {filename}: {summary}" for filename, summary in entries)
    return f"- {field}:\n{children}"


TWO_FILE_ACTION_ROW: str = "| 診断件数を2件から1件へ減らす | 採用 | 指示どおり | R-P-001-001 |"
TWO_FILE_ACTION_TABLE: str = "\n".join([_header_row(("実施内容", "採否", "ユーザー指示との関係", "根拠")), TWO_FILE_ACTION_ROW])
HISTORY_USER_ROW: str = "| H-001 | ユーザー発言 | P-001 | 採用した。 | `## 実施内容` |"
HISTORY_TABLE: str = "\n".join([_header_row(("ID", "起点", "指摘内容", "採否・現在の結論", "同期先")), HISTORY_USER_ROW])
MATERIAL_ROWS: tuple[str, ...] = (
    "| P-001 | フィードバック | 20260817-223603-001.md | 値なし | 本文全文 |",
    "| P-002 | 利用者合意 | 非該当 | 本セッション | 全文 |",
)
REQUIREMENT_ROWS: tuple[str, ...] = (
    "| R-P-001-001 | P-001, P-002 | 診断件数を2件から1件へ減らす。 | 採用 | 診断件数の更新 | 非該当 "
    "| 指示と合意を反映するため。 |",
    "| R-P-001-002 | P-001 | 対象外の検査を追加しない。 | 不採用 | 非該当 | 対象外の検査 | 実装上不要であるため。 |",
    "| R-P-002-001 | P-002 | 公開契約を維持する。 | 採用 | 公開APIの維持 | 非該当 | 利用者合意を反映するため。 |",
)


def _materials_section(*, requirements: tuple[str, ...], materials: tuple[str, ...]) -> str:
    material_table = "\n".join([_header_row(("素材ID", "種別", "キューID", "投入元", "引用範囲")), *materials])
    requirement_header = ("要求ID", "素材参照", "実装に必要な要件", "採否", "採用範囲", "除外範囲", "根拠")
    requirement_table = "\n".join([_header_row(requirement_header), *requirements])
    return f"## 提示素材\n\n{material_table}\n\n{requirement_table}\n\n"


EXCLUSION_ROWS: tuple[str, ...] = (
    "| 公開契約を維持する | 対象の公開API | P-002, R-P-002-001 | 差分を確認する |",
    "| 対象外の挙動を変更しない | 対象外の入力処理 | P-001, R-P-001-002 | 回帰テストを実行する |",
)
EXCLUSION_SECTION: str = (
    "\n### 合意済みの除外・保持\n\n"
    + "\n".join([_header_row(("合意内容", "対象と箇所", "素材・要求参照", "確認方法")), *EXCLUSION_ROWS])
    + "\n"
)


def single_file_plan(
    *,
    repo: str | pathlib.Path = REPOSITORY,
    base: str = BASE_COMMIT,
) -> str:
    """旧単一ファイル形式の計画本文を返す。読み取り互換のテストに使う。"""
    materials = _materials_section(materials=MATERIAL_ROWS, requirements=REQUIREMENT_ROWS)
    return f"""# 計画の主題

## 概要

成果を得る。

### 計画メタ情報

- 起動経路: `agent-toolkit:write-plan`
- 対象リポジトリ: `{repo}`
- 作業種別: 通常変更
- ベースコミット: `{base}`

## 実施内容

{TWO_FILE_ACTION_TABLE}
{EXCLUSION_SECTION}
{materials}## 変更履歴

{HISTORY_TABLE}

{_permanence_sections()}## 実装資料

### {IMPLEMENTATION_H3}

{IMPLEMENTATION_BODY}

## 完了条件

{COMPLETION_BODY}

## 進捗ログ

{PROGRESS_TABLE}"""
