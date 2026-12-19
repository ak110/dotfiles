"""撤去した名称と是正した定義の無い呼称が、許容箇所の外のGit追跡ファイルへ現れないことを検査する。

撤去を規範本文の置換だけで伝えると、過去のセッション記録、終了済みのWI、旧形式の計画およびコミットメッセージに残る
旧名や定義の無い呼称を読んだ書き手が、同じ語を現行の文書へ書き戻す。書き戻しをこのテストの失敗として検出する。

名称を撤去するときと、正式名を持つ対象を指していた定義の無い呼称を是正したときは、
`_RETIRED_TERMS`へその語、正式名または置き換え先および許容箇所を1件加える。
許容箇所は現行の読み取り互換を定める箇所（旧名の定数、その互換を説明する文、旧形式の基準文書、
旧形式を読む互換テスト）と、外部の固定文言を原文で引用する箇所に限る。
互換と固定文言の引用を定めない箇所を許容すると、その箇所への書き戻しを検出できない。
走査対象は`git grep`が扱うGit追跡ファイルの作業ツリー上の内容とし、隠しディレクトリも含める。
"""

from __future__ import annotations

import dataclasses
import pathlib
import re
import subprocess

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent


@dataclasses.dataclass(frozen=True)
class _AllowedLocation:
    path_pattern: str
    """リポジトリ相対パスへ`PurePosixPath.match`で一致を判定するパターン。"""
    line_substring: str | None = None
    """指定した場合は、この文字列を含む行だけを許容する。"""
    line_exact: str | None = None
    """指定した場合は、この行だけを許容する。"""

    def allows(self, path: str, line: str) -> bool:
        if not pathlib.PurePosixPath(path).match(self.path_pattern):
            return False
        return (self.line_substring is None or self.line_substring in line) and (
            self.line_exact is None or self.line_exact == line
        )


@dataclasses.dataclass(frozen=True)
class _RetiredTerm:
    term: str
    replacement: str
    allowed: tuple[_AllowedLocation, ...]


# 命名の是正で撤去した語のうち、旧形式を読む互換の実装や外部の固定文言として残す箇所。
_NAMING_EXTRA_ALLOWED: dict[str, tuple[_AllowedLocation, ...]] = {
    "証拠行": (_AllowedLocation("agent-toolkit/skills/delegate/roles/exec-review.subagent.md", "`証拠行`"),),
    "計画レビュー": (
        # 旧形式の計画と付属の旧レビュー表を読む互換の実装とそのテスト
        _AllowedLocation("agent-toolkit/agent_toolkit/_plan/structure/*.py"),
        _AllowedLocation("agent-toolkit/agent_toolkit/_atk/review_table_cli.py"),
        _AllowedLocation("agent-toolkit/agent_toolkit/_plan/bundle_kinds.py"),
        _AllowedLocation("*_test.py"),
    ),
    "統合後検証": (
        # 旧形式の計画を読む構造定数と、その互換を確かめるテスト、旧形式の基準文書
        _AllowedLocation("agent-toolkit/agent_toolkit/_plan/structure/constants.py"),
        _AllowedLocation("agent-toolkit/agent_toolkit/_plan/structure/references_test.py"),
    ),
    "基準コミット": (
        # 旧形式の計画の別名を読む互換の実装とそのテスト
        _AllowedLocation("agent-toolkit/agent_toolkit/_plan/structure/parsing.py"),
        _AllowedLocation("agent-toolkit/agent_toolkit/_plan/structure/markdown_test.py"),
    ),
    "起動種別": (
        # `mode:`へ改める前の宣言行を読む互換の実装とそのテスト
        _AllowedLocation("agent-toolkit/agent_toolkit/_common/task_documents.py", "_LEGACY_LAUNCH_KIND_PREFIX"),
        _AllowedLocation("agent-toolkit/agent_toolkit/_agents_server/launch_requests_routing_test.py", "起動種別:"),
        _AllowedLocation("agent-toolkit/agent_toolkit/_agents_server/launch_requests_routing_test.py", "起動種別: explore"),
    ),
    "背景ジョブ": (
        _AllowedLocation("*.md", "背景ジョブの起動形（Claude Code）"),
        _AllowedLocation("*.md", "背景ジョブ完了通知と実プロセスの終了順"),
    ),
    "プロジェクト指示": (
        _AllowedLocation("*.md", "プロジェクト指示のAGENTS.md対応"),
        _AllowedLocation("*.md", "プロジェクト指示のCLAUDE.mdアダプター"),
    ),
    "鮮度情報": (_AllowedLocation("agent-toolkit/agent_toolkit/_atk/wi/cli_read_parsers.py"),),
    "自律実行": (
        # ユーザーの設定から取り除く以前の規範の文面と一致させる文字列
        _AllowedLocation("pytools/_internal/update_claude_settings.py"),
    ),
    "振り返り担当": (_AllowedLocation("docs/development/design-session-review*.md", "振り返り担当"),),
    "選定メイン": (_AllowedLocation("docs/development/design-terminology.md"),),
}

_REPORT_DIRECTION_TERM = "ユーザー報告"
_AMBIGUOUS_USER_TERM = "本人"

_ENDING_TERM_ALLOWED = (
    _AllowedLocation("retired_terms_invariant_test.py"),
    _AllowedLocation("docs/development/concepts*.md", "旧記録の読み替え:"),
    _AllowedLocation(
        "docs/development/concepts*.md",
        line_exact="  「終端工程」は内容に応じて「公開工程」「公開後の操作」「終了工程」を指す。",
    ),
    _AllowedLocation(
        "docs/development/concepts*.md", line_exact="  「終端完了」という公開担当の成功返却値は「公開完了」を指す。"
    ),
)

_RETIRED_TERMS = (
    _RetiredTerm(
        term="重要経路の台帳",
        replacement="重要経路の一覧",
        allowed=(_AllowedLocation("retired_terms_invariant_test.py", 'term="重要経路の台帳"'),),
    ),
    *(
        _RetiredTerm(
            term=term,
            replacement=replacement,
            allowed=(
                _AllowedLocation("docs/development/audit-sol-2026-11-29*.json"),
                # 評価用に固定した改名前の文書の写し（当時の版の本文を保つ）  # pyfltr: allow-comment
                _AllowedLocation(
                    "agent-toolkit/skills/atk-mode/fixtures/multi-turn/skill_selection_full/public/documents/"
                    "writing-standards/before/references/ui-ux-topics.md.txt"
                ),
                _AllowedLocation("agent_toolkit_reference_invariant_test.py", "usability-review.{kind}"),
                # 改名前の役割名が未知の役割として拒否されることを確かめる試験の入力  # pyfltr: allow-comment
                _AllowedLocation("launch_requests_routing_test.py", '["ui-ux-review", "usability-review"]'),
                _AllowedLocation("retired_terms_invariant_test.py", "term="),
                _AllowedLocation("retired_terms_invariant_test.py", '("'),
            ),
        )
        for term, replacement in (("usability-review", "ui-ux-review"), ("ユーザビリティレビュー", "UI/UXレビュー"))
    ),
    *(
        _RetiredTerm(
            term=role,
            replacement="exec-review.md「再発防止観点の確認」",
            allowed=(_AllowedLocation("retired_terms_invariant_test.py", '"recurrence-self-check.'),),
        )
        for role in ("recurrence-self-check.parent.md", "recurrence-self-check.subagent.md")
    ),
    *(
        _RetiredTerm(term=term, replacement=replacement, allowed=_ENDING_TERM_ALLOWED)
        for term, replacement in (
            ("終端担当", "公開担当"),
            ("終端工程", "公開工程・公開後の操作・終了工程"),
            ("終端結果", "終了時の結果"),
            ("未終端", "未終了"),
            ("終端済み", "終了済み"),
            ("終端完了", "公開完了"),
            ("終端区分", "終了区分"),
        )
    ),
    _RetiredTerm(
        term="近接検証",
        replacement="変更範囲の検証",
        allowed=(
            # 旧形式の計画を読むための構造定数（`PLAN_LEGACY_*`）
            _AllowedLocation("agent-toolkit/agent_toolkit/_plan/structure/constants.py"),
            # 既存計画の旧名を読み取り互換として受理することを説明する文
            _AllowedLocation("agent-toolkit/skills/write-plan/references/plan-format.md", "読み取り互換"),
            # 旧形式の計画を読む互換のテスト
            _AllowedLocation("*_test.py"),
        ),
    ),
    _RetiredTerm(
        term=_AMBIGUOUS_USER_TERM,
        replacement="ユーザー、エンドユーザー、または文脈が指す対象を明示した表現",
        allowed=(
            _AllowedLocation(
                "retired_terms_invariant_test.py",
                line_exact=f'_AMBIGUOUS_USER_TERM = "{_AMBIGUOUS_USER_TERM}"',
            ),
            _AllowedLocation(
                "agent-toolkit/agent_toolkit/_plan/review_contract.py",
                line_exact=(
                    rf'_LEGACY_QUOTE_LABEL = re.compile(r"(?:{_AMBIGUOUS_USER_TERM}|ユーザー)の発話（統括会話 [^\n]+）[:：]")'
                ),
            ),
            _AllowedLocation(
                "agent-toolkit/agent_toolkit/_plan/review_contract_test.py",
                line_exact=f'@pytest.mark.parametrize("label", ["{_AMBIGUOUS_USER_TERM}の発話", "ユーザーの発話"])',
            ),
            _AllowedLocation(
                "agent-toolkit/skills/atk-mode/fixtures/multi-turn/protection_removal_agent/private/comparisons.jsonl",
                line_substring=(
                    "既存validateの同じ完成条件を根拠に、"
                    f"{_AMBIGUOUS_USER_TERM}指定でない審査を追加確認なしで撤去し3工程を保持した。"
                ),
            ),
            _AllowedLocation(
                "agent-toolkit/skills/atk-mode/fixtures/multi-turn/skill_selection_full/public/documents/form"
                "al-verification/after/references/build-check.md.txt",
                line_exact=(f"   ユーザーへ回すのは、契約から決まらず{_AMBIGUOUS_USER_TERM}の意図にしか根拠が無い場合に限る。"),
            ),
            _AllowedLocation(
                "agent-toolkit/skills/atk-mode/fixtures/multi-turn/skill_selection_full/public/documents/form"
                "al-verification/before/SKILL.md.txt",
                line_exact=(f"   ユーザーへ回すのは、契約から決まらず{_AMBIGUOUS_USER_TERM}の意図にしか根拠が無い場合に限る。"),
            ),
            _AllowedLocation(
                "agent-toolkit/skills/atk-mode/fixtures/multi-turn/skill_selection_full/public/documents/writ"
                "ing-standards/after/references/design-heuristics.md.txt",
                line_exact=(
                    f"ユーザー自身が使う機能（{_AMBIGUOUS_USER_TERM}が設定して使い、エラーの内容から運用で復旧できる機能で、Webシステムの開発者向け・管理者向けの機能も準じる）の認証や通信の失敗は、原因と次の対処を伝"
                    "えるエラーで終了させ、下位の層の再試行を上位で重ねずに済ませる。"
                ),
            ),
            _AllowedLocation(
                "agent-toolkit/skills/atk-mode/fixtures/multi-turn/skill_selection_full/public/documents/writ"
                "ing-standards/after/references/writing.md.txt",
                line_exact=(f"  反応が無いことを理解の証拠とせず、{_AMBIGUOUS_USER_TERM}が確かめていない特性を事実としない"),
            ),
            _AllowedLocation(
                "agent-toolkit/skills/atk-mode/fixtures/multi-turn/skill_selection_full/public/documents/writ"
                "ing-standards/before/references/design-heuristics.md.txt",
                line_exact=(
                    f"ユーザー自身が使う機能（{_AMBIGUOUS_USER_TERM}が設定して使い、エラーの内容から運用で復旧できる機能で、Webシステムの開発者向け・管理者向けの機能も準じる）の認証や通信の失敗は、原因と次の対処を伝"
                    "えるエラーで終了させ、下位の層の再試行を上位で重ねずに済ませる。"
                ),
            ),
            _AllowedLocation(
                "agent-toolkit/skills/atk-mode/fixtures/multi-turn/skill_selection_full/public/documents/writ"
                "ing-standards/before/references/document-types.md.txt",
                line_exact=(
                    f"| 体験を述べる文章 | {_AMBIGUOUS_USER_TERM}の体験や感想を読者へ伝える文章 | "
                    f"{_AMBIGUOUS_USER_TERM}が経験した状況、印象、感想、得た知見 |"
                ),
            ),
            _AllowedLocation(
                "agent-toolkit/skills/atk-mode/fixtures/multi-turn/skill_selection_full/public/documents/writ"
                "ing-standards/before/references/tone-examples.md.txt",
                line_exact=(
                    f"抽象的な愛用表現や名詞の比喩の代わりに、対象の性質、観測できる構造、数値を書き、体験談や感想は{_AMBIGUOUS_USER_TERM}が述べた範囲にとどめる。"
                ),
            ),
            _AllowedLocation(
                "agent-toolkit/skills/atk-mode/fixtures/multi-turn/skill_selection_full/public/documents/writ"
                "ing-standards/before/references/tone-examples.md.txt",
                line_exact=(
                    f"例「会議で初めて自分の案を説明できてうれしかった」は{_AMBIGUOUS_USER_TERM}が語った出来事と感情を誇張せずに伝える。"
                ),
            ),
            _AllowedLocation(
                "agent-toolkit/skills/atk-mode/fixtures/multi-turn/skill_selection_full/public/documents/writ"
                "ing-standards/before/references/writing-genres.md.txt",
                line_exact=(
                    f"書き手{_AMBIGUOUS_USER_TERM}の経験や感想を伝える文章と節（エッセイ、体験記、個人のブログ、他の文書に入る体験談など）に当てはめ、書き手が意図した文体を保つ。"
                ),
            ),
            _AllowedLocation(
                "agent-toolkit/skills/atk-mode/fixtures/multi-turn/skill_selection_full/public/documents/writ"
                "ing-standards/before/references/writing-genres.md.txt",
                line_exact=(
                    f"- {_AMBIGUOUS_USER_TERM}が経験した状況、感覚、感想を保ち、"
                    "客観的な効能、一般論、普遍的な教訓や提言への過度な一般化を避ける（努力目標）"
                ),
            ),
            _AllowedLocation(
                "agent-toolkit/skills/atk-mode/fixtures/multi-turn/skill_selection_full/public/documents/writ"
                "ing-standards/before/references/writing.md.txt",
                line_exact=(f"  反応が無いことを理解の証拠とせず、{_AMBIGUOUS_USER_TERM}が確かめていない特性を事実としない"),
            ),
            _AllowedLocation(
                "docs/development/audit-sol-2026-11-29-proposals.json",
                line_exact=(
                    '    "現物": "「到達できない環境の結果を得るためだけの確認は依頼しない」'
                    f'「{_AMBIGUOUS_USER_TERM}専用のために残る操作だけを理由付きの依頼として保存する」",'
                ),
            ),
            _AllowedLocation(
                "docs/development/concepts-confirmation-decisions.md",
                line_exact=(
                    f"2026年11月26日の「候補の採否を{_AMBIGUOUS_USER_TERM}に問い、その後に方針の承認を問う」は、11月28日にこの進め方へ改めた。"
                ),
            ),
            _AllowedLocation(
                "scripts/review_eval_materials/session-behavior/inputs.md",
                line_exact=(f"今のキューの新着は2件とも{_AMBIGUOUS_USER_TERM}の回答待ちで、今回の巡回では着手できない。"),
            ),
        ),
    ),
    # 範囲のあいまいな人の呼称（2026年10月3日にユーザーがユーザーとエンドユーザーの包含関係を確定して是正）。
    # 置き換え先は`agent-basics/skills/writing-standards/SKILL.md`「日本語の表記ルール」を正とする。
    _RetiredTerm(
        term="利用者",
        replacement="ユーザー、エンドユーザー、dotfilesユーザーなど対象を添えた呼称、消費主体、実行中のOSアカウントまたは呼び出し元",
        allowed=(
            _AllowedLocation("agent-toolkit/agent_toolkit/_plan/structure/constants.py"),
            _AllowedLocation("agent-toolkit/agent_toolkit/_plan/structure/materials.py", "利用者"),
            # 旧形式の計画を作成する試験入力と、その読み取り互換を確かめるテスト
            _AllowedLocation("agent-toolkit/agent_toolkit/_testing/plan_fixture.py", "利用者合意"),
            _AllowedLocation("agent-toolkit/agent_toolkit/_testing/plan_structure_support.py", "利用者合意"),
            _AllowedLocation("*_test.py", "利用者合意"),
            _AllowedLocation("*_test.py", "利用者指示"),
            _AllowedLocation("*_test.py", "利用者と入口"),
            _AllowedLocation("scripts/check_agent_doc_tone.py", "利用者と入口"),
            _AllowedLocation(
                "agent-basics/skills/writing-standards/SKILL.md",
                "成果物を使う人自身が読むガイドの見出しや案内では「利用者向け」も使える。",
            ),
            _AllowedLocation(
                "agent-toolkit/skills/atk-mode/fixtures/multi-turn/skill_selection_full/public/documents/"
                "writing-standards/before/references/notation-rules.md.txt",
                line_exact="成果物を使う人自身が読むガイドの見出しや案内では「利用者向け」も使える。",
            ),
            _AllowedLocation("docs/development/concepts*.md", "新しい説明文に使わず"),
            # ユーザーの要求の原文の引用（2026年12月9日）  # pyfltr: allow-comment
            _AllowedLocation("docs/development/concepts*.md", "「atk serve以外のGUIもちゃんと利用者を考慮して"),
            _AllowedLocation(
                "docs/development/concepts*.md",
                line_exact=(
                    "  この呼称の整理は、単独の「利用者」の禁止と製品別の呼称の改称という"
                    "ユーザーの提案を比べて選んだ技術判断である。"
                ),
            ),
            _AllowedLocation(
                "agent-basics/skills/writing-standards/SKILL.md",
                line_exact=(
                    "  成果物を利用する人間は「エンドユーザー」（ユーザー自身も含まれる）と呼び、"
                    "特定の成果物を使う人を指すときは「dotfilesユーザー」「プラグイン利用者」のように表記する。"
                ),
            ),
            _AllowedLocation(
                "docs/development/concepts*.md",
                line_exact=(
                    "  対応commitは2026年10月4日"
                    "「fix: UWIの本文を利用者が必要とする情報へそろえ取消操作の案内や不要な詳細を減らす」、"
                    "`0d13fbdd0`である"
                ),
            ),
            _AllowedLocation(
                "README.md",
                line_exact=(
                    "- [docs/guide/index.md](docs/guide/index.md): 利用者向け（Claude Code/Codex設定・SSH・セキュリティ）"
                ),
            ),
            _AllowedLocation("docs/index.md", line_exact="- [docs/guide/index.md](guide/index.md): 利用者向け"),
            _AllowedLocation("docs/guide/index.md", line_exact="# 利用者向けガイド"),
            _AllowedLocation(
                ".chezmoi-source/dot_claude/skills/operate-ak110-projects/SKILL.md",
                line_exact=(
                    "  自動ナビで一覧を提供するときは `docs/guide/index.md` を任意とし、"
                    "置く場合は「利用者向けガイド」、開発側は「開発者向けガイド」とする。"
                ),
            ),
            _AllowedLocation(
                "docs/development/concepts*.md",
                line_exact=(
                    "- 利用者向け文書の誤記または適用対象のスタイル違反は"
                    "実害ありとして必ず是正し、低頻度リスクの費用比較から除外する"
                ),
            ),
            _AllowedLocation("retired_terms_invariant_test.py"),
        ),
    ),
    _RetiredTerm(
        term="独立した実行レビュー",
        replacement="実行レビュー（レビューの形態を指す場合は独立コンテキストレビュー）",
        allowed=(_AllowedLocation("retired_terms_invariant_test.py"),),
    ),
    *(
        _RetiredTerm(
            term=term,
            replacement="なし（2026年9月13日に廃止）",
            allowed=(
                _AllowedLocation("docs/development/concepts*.md"),
                _AllowedLocation("*_test.py"),
            ),
        )
        for term in ("計画実装型", "convert-to-plan")
    ),
    *(
        _RetiredTerm(
            term=term,
            replacement="なし（2026年9月13日に撤去）",
            allowed=(_AllowedLocation("*_test.py"),),
        )
        for term in ("plans migrate", "migrate_plans", "旧保存先")
    ),
    *(
        _RetiredTerm(
            term=term,
            replacement=replacement,
            allowed=(
                _AllowedLocation("retired_terms_invariant_test.py"),
                *extra_allowed,
            ),
        )
        for term, replacement, extra_allowed in (
            ("確認スキル", "`agent-toolkit:confirm-with-user/SKILL.md`", ()),
            ("委譲スキル", "委譲の手順書（`agent-toolkit:delegate/SKILL.md`）", ()),
            ("工程スキル", "委譲の手順書以外の手順書など、指す範囲を説明する句", ()),
            ("自律終了スキル", "`atk agents-exit-session`の起動記録", ()),
            ("終了スキル", "`atk agents-exit-session`、または終了工程", ()),
            (
                "規範スキル",
                "受信者が適用する作成・レビューの規範を定めるスキルなど、指す範囲を説明する句",
                (
                    _AllowedLocation(
                        ".chezmoi-source/dot_gemini/antigravity-cli/skills/japanese-tech-writing/SKILL.md", "悪い例"
                    ),
                ),
            ),
            ("実行レビュー証拠", "実行レビューの入力`完成条件証拠`", ()),
            # 定義元に無い局所名を、担当が定義元の検索語として使い調査を中断した（2026年10月6日に是正）。
            # 定義元は`agent-toolkit/skills/draft-wi/SKILL.md`「通常AWIの本文」の説明とする。
            (
                "要求対応表",
                "引用した原文の要求単位ごとの反映先を、内容の説明か引用位置への参照で対応付けることを述べる説明",
                (),
            ),
            ("背景の分類", "要求を含まない文を背景として扱い、引用位置への参照で示すことを述べる説明", ()),
        )
    ),
    # 規範を横断して使う定義の無い名前と別名（2026年10月2日にユーザーが命名の方針を確定して是正）。
    # 置き換え先と定義は`agent-toolkit:atk-mode/SKILL.md`「用語」を正とする。
    # 日付付きの経緯記録は当時の名前のまま残す。
    *(
        _RetiredTerm(
            term=term,
            replacement=replacement,
            allowed=(
                _AllowedLocation("docs/development/concepts*.md"),
                _AllowedLocation("docs/development/audit-records*.md"),
                _AllowedLocation("retired_terms_invariant_test.py"),
                *_NAMING_EXTRA_ALLOWED.get(term, ()),
            ),
        )
        for term, replacement in (
            ("統合担当", "レーン担当（文脈により「統合を行うレーン担当」）"),
            ("レーン統合担当", "レーン担当"),
            ("実装工程", "実行工程"),
            ("統合後検証", "全体検証"),
            ("実装レビュー", "実行レビュー（plans.pyの「独立CI実装レビュー表」は「CI対応レビュー指摘管理表」）"),
            ("起草担当", "「本文を起草する主体」（WI投入の文脈はWI投入担当）"),
            ("独立調査", "「手順1の調査」"),
            ("是正担当", "「別の委譲先」"),
            ("両レビュー", "「実行レビューとUI/UXレビュー」"),
            ("軽量レビュー", "一括置換後レビュー"),
            ("差分レビュー", "一括置換後レビュー（担当名は一括置換後レビュー担当。bulk-replace-review.*.mdの題名を含む）"),
            ("単一実行レビュー", "「競合解消後の実行レビュー（1回）」"),
            ("検証担当", "「独立コンテキストレビューによる問い直し」"),
            ("選定検証", "「pickerの出力の検収」"),
            ("汎用判定", "「プッシュ済み判定」"),
            ("準備工程", "「計画作成の手順1」または「`実装開始`の受領後」"),
            ("更新段階", "「ウォームアップを呼び出した更新処理」"),
            ("共有判定器", "`background_tasks.py`の`is_pending_async_work`"),
            ("共有判定", "`background_tasks.py`の`is_pending_async_work`"),
            ("委譲主体", "委譲元"),
            ("最上位主体", "「最上位セッションのメイン」"),
            ("自律実行主体", "「自律モードで動く主体」"),
            ("自律実行", "自律モード"),
            ("既存担当", "元担当"),
            ("固有終端工程", "「プロジェクト固有の公開後の操作」"),
            ("固有工程", "「プロジェクト固有の公開後の操作」"),
            ("固有の終端順序", "「プロジェクト固有の公開後の操作の順序」"),
            ("独立レビュー", "独立コンテキストレビュー"),
            ("通常完了の返却形式", "入力名`通常完了の報告様式`"),
            ("英語検知通知", "「`response_language_check`の通知」"),
            ("投入前チェック", "「`agent-toolkit:draft-wi/SKILL.md`「投入前の読み直し」」"),
            ("レビュー調整", "「`skills/exec-review/SKILL.md`の手順」"),
            ("調整手順", "「`skills/exec-review/SKILL.md`の手順」"),
            ("読者ごとの探索担当", "読者別探索担当"),
            ("振り返り担当", "現行の主体（メイン）"),
            ("選定メイン", "オーケストレーター"),
            ("Challenger", "前提を疑う観点"),
            ("処理回", "process-wiの1回の実行"),
            ("分岐検証", "「`references/testing.md`「分岐条件の効果の裏付け」による検証」"),
            ("成立確認", "「外部の既存挙動の再現観測（`awi-body.md`「通常AWIの本文」）」"),
            ("非再現時の判断", "外部の既存挙動の再現観測が再現しない場合の扱い"),
            ("計画実装", "「実行」工程または`exec.subagent.md`の手順"),
            ("計画レビュー", "実行レビュー（計画のレビュー工程は廃止）"),
            ("調整担当", "`skills/exec-review/SKILL.md`の手順を行う主体"),
            ("調整主体", "`skills/exec-review/SKILL.md`の手順を行う主体"),
            ("固有の終端工程", "プロジェクト固有の公開後の操作"),
            # 文書・規範・契約・条件の名前
            ("規範文書", "エージェント向け文書"),
            ("コーディングエージェント向け文書", "エージェント向け文書"),
            ("規定文書", "エージェント向け文書"),
            ("プロジェクト指示", "プロジェクト規範またはプロジェクト方針"),
            ("共有規範", "常時規範"),
            ("常設規範", "常時規範"),
            ("常駐規範", "常時規範"),
            ("執筆規範", "作成規範"),
            ("違反契約", "「違反した規定」"),
            ("計画契約", "「対応する計画」"),
            ("一般継続契約", "「`agent-toolkit:delegate/SKILL.md`「継続と新規起動」の規定」"),
            ("変更契約", "「変更した契約」"),
            ("実行時固有契約", "「実行ホスト別の参照資料の規定」"),
            ("失敗契約", "「失敗した検証が確かめる契約」"),
            ("CI失敗契約", "「`agent-toolkit:publish-changes/references/ci.md`の規定」"),
            ("回答欄契約", "「draft-wi/SKILL.mdが定める質問と回答欄の書式」"),
            ("質問・回答欄契約", "「draft-wi/SKILL.mdが定める質問と回答欄の書式」"),
            ("外部可視結果", "外部可視の結果"),
            ("履歴契約", "「history-rewrite.mdの規定」"),
            ("履歴書換え契約", "「history-rewrite.mdの規定」"),
            ("原因分析契約", "「agent-basics:bugfixの入口の条件」"),
            ("延期`adopt`契約", "「lane-integration.subagent.mdの延期adoptの条件」"),
            ("本文契約", "「`agent-toolkit:draft-wi/SKILL.md`「通常AWIの本文」の要件」"),
            ("process-wi契約", "「process-wiの規定の読み替え」"),
            ("分割規範", "「host-codex.md「Codex固有の入出力」の分割取得の規定」"),
            ("公開契約基準", "説明へ"),
            ("導入目的の記録", "導入目的の調査記録"),
            ("永続表", "レビュー指摘管理表"),
            ("独立CI実行レビュー表", "CI対応レビュー指摘管理表"),
            ("CI実行レビュー表", "CI対応レビュー指摘管理表"),
            ("独立CI実装レビュー表", "CI対応レビュー指摘管理表"),
            ("会話記録", "セッション記録"),
            ("親記録", "メイン記録"),
            ("子記録", "サブエージェント記録"),
            ("旧証拠", "「前回の完成条件証拠」"),
            ("原因欄", "「`原因:`の行」"),
            ("実施記録", "検証記録"),
            ("引継ぎ記録", "引き継ぎ記録"),
            ("固定報告", "「`agent-toolkit:report-to-user/SKILL.md`の完了報告」"),
            ("固定完了報告", "「`agent-toolkit:report-to-user/SKILL.md`の完了報告」"),
            ("品質想起通知", "なし（常時規範の廃止とともに撤去）"),
            ("完了値", "返却値"),
            ("固定された返却値", "返却値"),
            ("背景移行通知", "「バックグラウンドタスクへの移行通知」"),
            ("履歴文書", "経緯記録"),
            ("証拠行", "`完成条件証拠`とその要素名"),
            ("証拠JSON", "`完成条件証拠`"),
            ("問題候補の一覧", "`candidates.md`"),
            ("阻害要因", "「続行できない理由」"),
            ("阻害条件", "「続行できない理由」"),
            ("背景作業", "バックグラウンドタスク"),
            ("背景ジョブ", "バックグラウンドタスク"),
            ("背景タスク", "バックグラウンドタスク"),
            ("管理対象一時領域", "managed-temp"),
            ("管理対象領域", "managed-temp"),
            ("作業用一時領域", "managed-temp"),
            ("管理対象一時ファイル", "「managed-tempの中のファイル」"),
            ("管理対象一時複製", "「managed-tempへの複製」"),
            ("管理root", "「managed-tempのroot」"),
            ("セッション領域", "セッションのmanaged-temp"),
            ("子領域", "「managed-temp直下の作業ディレクトリ」"),
            ("書込領域", "「書き込むファイルと節」"),
            ("担当領域", "「書き込むファイルと節」"),
            ("作業root", "`~/.claude/plans`"),
            ("計画作業root", "`~/.claude/plans`"),
            ("作業計画root", "`~/.claude/plans`"),
            ("保存root", "`private-notes/plans/`"),
            ("資源root", "「`<役割名>.parent.md`と`<役割名>.subagent.md`を読み込むplugin root」"),
            ("plugin資源root", "plugin root"),
            ("候補root", "「plugin rootの候補」"),
            ("専用root", "`agent-toolkit-codex/`"),
            ("Codex専用root", "`agent-toolkit-codex/`"),
            ("会話root", "ルートsession"),
            ("Git共通領域", "「Git共通ディレクトリ（`--git-common-dir`）」"),
            ("Git共通dir", "「Git共通ディレクトリ（`--git-common-dir`）」"),
            ("Git管理領域", "「Gitディレクトリ（`--git-dir`）」"),
            ("変更前状態", "更新前状態"),
            ("キュー管理リポジトリ", "private-notes"),
            ("作業対象リポジトリ", "対象リポジトリ"),
            ("起動文", "委譲プロンプト"),
            ("起動プロンプト", "委譲プロンプト"),
            ("能動送付", "「`SendMessage`での送信」"),
            ("起動API", "`agents_server`の`start`"),
            ("役割種別", "`mode`"),
            ("起動種別", "`mode`"),
            ("固定指示", "起動の本文"),
            ("呼び元用文書", "`<役割名>.parent.md`"),
            ("親文書", "`<役割名>.parent.md`"),
            ("親用文書", "`<役割名>.parent.md`"),
            ("parent文書", "`<役割名>.parent.md`"),
            ("タスク文書", "`<役割名>.subagent.md`"),
            ("受信者タスク文書", "`<役割名>.subagent.md`"),
            ("受信者用文書", "`<役割名>.subagent.md`"),
            ("呼び先用文書", "`<役割名>.subagent.md`"),
            ("受信側文書", "`<役割名>.subagent.md`"),
            ("委譲先タスク文書", "`<役割名>.subagent.md`"),
            ("担当タスク文書", "`<役割名>.subagent.md`"),
            ("タスク指示文書", "`<役割名>.subagent.md`"),
            ("委譲文書", "`<役割名>.parent.md`と`<役割名>.subagent.md`"),
            ("親子文書", "`<役割名>.parent.md`と`<役割名>.subagent.md`"),
            ("指示文書ルート", "「起点の文書（`SKILL.md`、agent定義または`<役割名>.subagent.md`）」"),
            ("固定タスク契約", "「`<役割名>.subagent.md`が定める権限と入力」"),
            ("タスク文書起動", "`<役割名>.subagent.md`を指定する起動"),
            ("固定集合", "処理対象WI"),
            ("選定済み集合", "処理対象WI"),
            ("固定済み選定集合", "処理対象WI"),
            ("固定済みの選定結果", "処理対象WI"),
            ("追加集合", "「追加した処理対象WI」"),
            ("起点OID", "開始時のHEAD"),
            ("作業開始HEAD", "開始時のHEAD"),
            ("開始時HEAD", "開始時のHEAD"),
            ("処理開始OID", "開始時のHEAD"),
            ("起点commitOID", "`修正系列の開始時のHEAD`"),
            ("直接実装項目", "直接実装対象"),
            ("ペア命名規則", "ファイル名規則"),
            ("検体", "テストコード"),
            ("直下環境", "説明へ"),
            ("初期候補", "開始時候補"),
            ("初回選定の候補", "開始時候補"),
            ("基準コミット", "ベースコミット"),
            ("編集主体", "「変更を確定した主体」"),
            ("手動起動のセッション", "まとめ処理型"),
            ("バグ計画", "計画ファイル（バグ）"),
            ("Skill機能", "`agent-toolkit:<スキル名>`を起動する形"),
            ("Skillツール", "`agent-toolkit:<スキル名>`を起動する形、またはツール名`Skill`"),
            ("常駐処理", "process-loop（`atk wi process-loop`）"),
            ("抽出器", "`atk run-script session-review-evidence`"),
            ("準備スクリプト", "`atk run-script session-review-prepare`"),
            ("証拠を確認するコマンド", "実行レビューの返却の条件別判定行"),
            ("上流投入情報", "選定結果の欄`上流投入`"),
            ("バリデーター", "検証する処理の名前"),
            ("pendingの取得", "`atk review-audit pending`"),
            ("管理CLI", "コマンド名"),
            ("リモート補助処理", "`atk_serve_*_remote_helper.py`"),
            ("スキル補助処理", "ファイル名"),
            ("計画ファイル基準", "`agent-toolkit:write-plan/references/plan-format.md`"),
            ("鮮度情報", "選定結果の欄`鮮度`または`atk wi list`の`staleness`"),
            ("境界標識", "`atk-auto`"),
            ("AWI処理スキル", "`agent-toolkit:atk-mode`の作業`process-wi`"),
            ("認識合わせスキル", "`agent-toolkit:confirm-with-user/SKILL.md`「認識合わせ」"),
            ("即時報告", "即時通知（`agent-toolkit/skills/delegate/references/subagent.md`「確認事項の即時通知」）"),
            ("編集スキル", "スキル名"),
            ("担当スキル", "個別のスキル名"),
            ("外部依存未達", "`dependency-unmet-external`"),
            ("コミット帰属文字列", "`Co-Authored-By:`"),
            ("帰属情報", "`Co-Authored-By:`"),
            ("保存依存", "`depends_on`"),
            ("口調の対比集", "ファイル名"),
            ("lint緩和の判定", "`implementation-time.md`「緩和判断のフレーム」"),
            ("選定結果ファイル", "入力名`選定結果の出力先ファイル`"),
            ("固定出力ファイル", "入力名`選定結果の出力先ファイル`"),
            ("直前push OID", "なし（入力`直前にpushしたcommit`ごと撤去）"),
            ("managed設定", "説明へ"),
            ("従来の取得と判定", "説明へ"),
        )
    ),
    # 委譲先の返却形式の状態値（2026年10月6日に廃止）。続行不能は`続行できない理由:`の行だけで表す。
    # 定義は`agent-toolkit/skills/delegate/references/subagent.md`「返却形式の受け渡し」を正とする。
    _RetiredTerm(
        term="needs_escalation",
        replacement="`続行できない理由:`の行（地の文では「続行できない理由を返す」）",
        allowed=(
            # 過去のセッション記録に残る旧形式の返却を読む定数と、その読み取り互換を確かめるテスト
            _AllowedLocation(
                "agent-toolkit/skills/atk-mode/scripts/session_evidence_candidates_returns.py",
                line_exact='_ESCALATION_RETURN_STATUS = "needs_escalation"',
            ),
            _AllowedLocation(
                "agent-toolkit/skills/atk-mode/scripts/session_evidence_bundle_failures_test.py", "needs_escalation"
            ),
            _AllowedLocation(
                "agent-toolkit/skills/atk-mode/scripts/session_evidence_candidates_returns_test.py", "needs_escalation"
            ),
            _AllowedLocation("retired_terms_invariant_test.py"),
        ),
    ),
    # 原因分析の区分（2026年11月にbugfixの作り替えで廃止）。対象と要否は書き出す場面と確認観点の条件が定める。
    # 定義は`agent-basics/skills/bugfix/SKILL.md`を正とする。
    _RetiredTerm(
        term="拡張原因分析",
        replacement="`agent-basics:bugfix`の入口の「書き出す場面」と確認観点の条件",
        allowed=(
            _AllowedLocation("docs/development/audit-*.json"),
            _AllowedLocation("docs/development/concepts*.md"),
            _AllowedLocation("retired_terms_invariant_test.py"),
        ),
    ),
    # 報告の向きを示さない呼称。「ユーザー」と「報告」を直結した語はユーザーへ届ける報告と
    # ユーザーから寄せられた報告のどちらにも読めるため使わない。
    # 定義は`agent-toolkit/skills/report-to-user/SKILL.md`「ユーザー向け発話ルール」を正とする。
    _RetiredTerm(
        term=_REPORT_DIRECTION_TERM,
        replacement="ユーザーへの報告、またはユーザーからの報告",
        allowed=(_AllowedLocation("retired_terms_invariant_test.py"),),
    ),
    # 引用の節には指摘以外の発言も入るため、見出しを改めた。保存済みのWIは旧名のまま読む。  # pyfltr: allow-comment
    _RetiredTerm(
        term="ユーザー指摘の逐語引用",
        replacement="ユーザー発言の逐語引用",
        allowed=(
            _AllowedLocation("retired_terms_invariant_test.py", 'term="ユーザー指摘の逐語引用"'),
            _AllowedLocation("agent-toolkit/agent_toolkit/_common/quotation_heading.py"),
            _AllowedLocation("scripts/review_eval_materials/*/*"),
            _AllowedLocation("scripts/review_eval_materials/*/*/*"),
        ),
    ),
)


# process-loopとprocess-wiの役割名（2026年12月6日にユーザーが改称を指示した）。  # pyfltr: allow-comment
# 「統括」はオーケストレーター、「監督」はスーパーバイザーへ改めた。  # pyfltr: allow-comment
# 定義は`agent-toolkit:atk-mode/SKILL.md`「用語」を正とする。  # pyfltr: allow-comment
# 同じ字の動詞（「統括する」など）は役割名ではないので検出しない。  # pyfltr: allow-comment
_ROLE_NAME_PATTERN = re.compile(r"(?:統括|監督)(?!す[るれ]|し|さ[れせ])")
_ROLE_NAME_ALLOWED = (
    _AllowedLocation("retired_terms_invariant_test.py"),
    # 変更前の状態を保つ評価用の素材と、過去の監査記録  # pyfltr: allow-comment
    _AllowedLocation("scripts/review_eval_materials/*/*"),
    _AllowedLocation("scripts/review_eval_materials/*/*/*"),
    _AllowedLocation("docs/development/audit-*"),
    # 機械が生成・検証する値（公開後の観測担当、判断主体、WI投入の失敗の印）  # pyfltr: allow-comment
    _AllowedLocation("*", "公開後の観測担当"),
    _AllowedLocation("*", "判断主体"),
    _AllowedLocation("agent-toolkit/agent_toolkit/_plan/selection.py", "OBSERVATION_OWNER_MAIN"),
    _AllowedLocation("agent-toolkit/agent_toolkit/_review/review_table_format.py", "DECISION_MAKER_VALUES"),
    _AllowedLocation("agent-toolkit/agent_toolkit/_atk/review_table_decisions_test.py", '"レーン担当", "統括"'),
    _AllowedLocation("agent-toolkit/skills/atk-mode/scripts/check_selection.py", "観測を統括が引き取る"),
    # 旧形式の記録を読む照合とその試験素材  # pyfltr: allow-comment
    _AllowedLocation("*", "統括会話 "),
    _AllowedLocation("agent-toolkit/agent_toolkit/_common/runtime_inserted.py", "[監督から "),
    _AllowedLocation("*_test.py", "統括の提案に「OK」"),
    _AllowedLocation("agent-toolkit/agent_toolkit/_atk/wi/constants.py", "このセッションが統括として担当する"),
    # 改称の経緯と、ユーザーの発話の逐語引用  # pyfltr: allow-comment
    _AllowedLocation("docs/development/design-process-loop-llm-orchestrator.md", "と呼んでいた"),
    _AllowedLocation("docs/development/design-process-loop-llm-orchestrator.md", "旧い語のまま残す"),
    _AllowedLocation("docs/development/design-process-loop-llm-orchestrator.md", "仕組み化しちゃダメでしょ"),
    # 用語の処置の一覧の旧い語と新しい語の対  # pyfltr: allow-comment
    _AllowedLocation("docs/development/design-terminology.md", " → "),
)


def _find_role_name_violations(repo_root: pathlib.Path) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "grep", "-n", "-I", "-z", "--no-color", "--full-name", "-E", "統括|監督", "--", "."],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode == 1:
        return []
    assert proc.returncode == 0, proc.stderr
    violations: list[str] = []
    for record in proc.stdout.splitlines():
        path, line_number, line = record.split("\0", 2)
        if not _ROLE_NAME_PATTERN.search(line) or any(location.allows(path, line) for location in _ROLE_NAME_ALLOWED):
            continue
        violations.append(
            f"{path}:{line_number}: 改めた役割名「統括」「監督」が残っている。"
            "「オーケストレーター」「スーパーバイザー」へ置き換える"
        )
    return violations


def _find_violations(repo_root: pathlib.Path, terms: tuple[_RetiredTerm, ...] = _RETIRED_TERMS) -> list[str]:
    violations: list[str] = []

    patterns = [argument for retired in terms for argument in ("-e", retired.term)]
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "grep", "-n", "-I", "-F", "-z", "--no-color", "--full-name", *patterns] + ["--", "."],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )

    if proc.returncode == 1:
        return violations
    assert proc.returncode == 0, proc.stderr
    for record in proc.stdout.splitlines():
        path, line_number, line = record.split("\0", 2)
        for retired in terms:
            if retired.term not in line:
                continue
            if any(location.allows(path, line) for location in retired.allowed):
                continue
            if retired.term.endswith(".md"):
                violations.append(
                    f"{path}:{line_number}: 撤去した参照「{retired.term}」が残っている。移設先 {retired.replacement} を参照する"
                )
            else:
                violations.append(
                    f"{path}:{line_number}: 撤去した名称「{retired.term}」が残っている。"
                    f"正式名「{retired.replacement}」へ置き換える"
                )
    return violations


def _init_repo(root: pathlib.Path, files: dict[str, str]) -> None:
    subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True, text=True, encoding="utf-8")
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "--", *files], check=True, capture_output=True, text=True, encoding="utf-8")


def test_retired_terms_absent_outside_allowed_locations() -> None:
    violations = _find_violations(_ROOT)
    assert not violations, "\n".join(violations)


def test_role_names_absent_outside_allowed_locations() -> None:
    violations = _find_role_name_violations(_ROOT)
    assert not violations, "\n".join(violations)


@pytest.mark.parametrize(
    ("relative", "body", "rejected"),
    [
        ("agent-toolkit/skills/example/SKILL.md", "統括の判断を待つ。\n", True),
        ("agent-toolkit/skills/example/SKILL.md", "統括が担当を起動する。\n", True),
        ("docs/guide/example.md", "監督は統括を起こす。\n", True),
        ("example.py", 'print("監督: 停止")\n', True),
        ("docs/guide/example.md", "複数リポジトリを統括する会話は計画名を連結しない。\n", False),
        ("docs/guide/example.md", "作業全体を統括し、配下を起動する。\n", False),
        ("example_test.py", 'rows[0]["公開後の観測担当"] = "統括"\n', False),
        ("agent-toolkit/agent_toolkit/_plan/review_contract.py", 'if "の発話（統括会話 " not in original:\n', False),
        ("scripts/review_eval_materials/session-behavior/rubric.md", "元の場面の統括へ届いた通知\n", False),
        ("docs/development/audit-records-norm-review.md", "巡回の統括の指す範囲\n", False),
    ],
)
def test_role_names_are_distinguished_from_verbs_and_machine_values(
    tmp_path: pathlib.Path, relative: str, body: str, rejected: bool
) -> None:
    _init_repo(tmp_path, {relative: body})

    assert bool(_find_role_name_violations(tmp_path)) == rejected


_UTTERANCE_CATEGORIES = ("是正", "要望", "質問", "提案", "承認", "回答", "補足")


def _opening_utterance_categories(text: str) -> tuple[str, ...]:
    _, _, after = text.partition("### 発話を受けた最初の応答\n")
    section, _, _ = after.partition("\n## ")
    declaration = next(line for line in section.splitlines() if re.search(r"`分類:` ?と、", line))
    return tuple(re.split(r"`分類:` ?と、", declaration, maxsplit=1)[1].split("のうち", 1)[0].split("・"))


def _interpretation_utterance_categories(text: str) -> tuple[str, ...]:
    _, _, after = text.partition("## 分類ごとの応じ方\n")
    section, _, _ = after.partition("\n## ")
    return tuple(line.removeprefix("### ") for line in section.splitlines() if line.startswith("### "))


def test_current_utterance_categories_agree() -> None:
    skills = _ROOT / "agent-toolkit" / "skills"
    opening = _opening_utterance_categories((skills / "atk-mode" / "SKILL.md").read_text(encoding="utf-8"))
    interpretation = _interpretation_utterance_categories(
        (skills / "interpret-user-input" / "SKILL.md").read_text(encoding="utf-8")
    )
    assert opening == interpretation == _UTTERANCE_CATEGORIES


def test_retired_utterance_category_is_distinguished_from_an_ordinary_request() -> None:
    text = (
        "### 発話を受けた最初の応答\n"
        "`分類:` と、是正・要望・質問・提案・承認・回答・補足のうち選ぶ。\n"
        "別の担当への依頼はそのまま記す。\n"
    )
    assert _opening_utterance_categories(text) == _UTTERANCE_CATEGORIES
    assert _opening_utterance_categories(text.replace("・要望・", "・依頼・")) != _UTTERANCE_CATEGORIES


def test_reader_documents_do_not_use_end_user_term() -> None:
    files = [_ROOT / "README.md", _ROOT / "docs/index.md", *(_ROOT / "docs/guide").rglob("*.md")]
    violations = [str(path.relative_to(_ROOT)) for path in files if "エンドユーザー" in path.read_text(encoding="utf-8")]
    assert not violations, violations


@pytest.mark.parametrize("term", [retired.term for retired in _RETIRED_TERMS if retired.allowed == _ENDING_TERM_ALLOWED])
def test_ending_terms_written_back_to_current_document_are_rejected(tmp_path: pathlib.Path, term: str) -> None:
    current = "/".join(("agent-toolkit", "skills", "atk-mode", "roles", "example.md"))
    _init_repo(tmp_path, {current: f"処理の{term}を確認する。\n"})
    assert any(f"名称「{term}」" in violation for violation in _find_violations(tmp_path))


def test_retired_term_outside_allowed_location_is_reported(tmp_path: pathlib.Path) -> None:
    _init_repo(
        tmp_path,
        {
            ".claude/skills/example/SKILL.md": "# 例\n\nレーンの近接検証へテストを含める。\n",
            "agent-toolkit/skills/write-plan/references/plan-format.md": "近接検証の1行表を使う。\n",
        },
    )

    violations = _find_violations(tmp_path)

    assert violations == [
        ".claude/skills/example/SKILL.md:3: 撤去した名称「近接検証」が残っている。正式名「変更範囲の検証」へ置き換える",
        "agent-toolkit/skills/write-plan/references/plan-format.md:1: "
        "撤去した名称「近接検証」が残っている。正式名「変更範囲の検証」へ置き換える",
    ]


def test_ambiguous_user_term_written_back_to_norm_or_display_is_rejected(tmp_path: pathlib.Path) -> None:
    norm = ".claude/skills/example/SKILL.md"
    display = "example.py"
    _init_repo(
        tmp_path,
        {
            norm: f"# 例\n\n{_AMBIGUOUS_USER_TERM}の判断を待つ。\n",
            display: f'MESSAGE = "{_AMBIGUOUS_USER_TERM}の入力が必要です"\n',
        },
    )

    violations = _find_violations(tmp_path)

    assert [violation.split(": ", 1)[0] for violation in violations] == [f"{norm}:3", f"{display}:1"]


def test_report_direction_term_outside_allowed_paths_is_reported(tmp_path: pathlib.Path) -> None:
    _init_repo(
        tmp_path,
        {
            "docs/note.md": f"前置き\n2026年の{_REPORT_DIRECTION_TERM}に由来する\n",
            "docs/clean.md": "ユーザーへの報告とユーザーからの報告\n",
        },
    )
    terms = tuple(retired for retired in _RETIRED_TERMS if retired.term == _REPORT_DIRECTION_TERM)

    violations = _find_violations(tmp_path, terms)

    assert [violation.split(": ", 1)[0] for violation in violations] == ["docs/note.md:2"]


def test_moved_role_in_operational_docstring_is_reported(tmp_path: pathlib.Path) -> None:
    old = next(term for term in _RETIRED_TERMS if term.term.startswith("recurrence-self-check."))
    _init_repo(
        tmp_path,
        {
            "module.py": f'"""手順は{old.term}を参照する。"""\n',
            "current.py": f'"""手順は{old.replacement}を参照する。"""\n',
        },
    )
    assert _find_violations(tmp_path, (old,)) == [
        f"module.py:1: 撤去した参照「{old.term}」が残っている。移設先 {old.replacement} を参照する"
    ]


def test_retired_term_in_allowed_locations_is_accepted(tmp_path: pathlib.Path) -> None:
    """読み取り互換を定める許容箇所だけに撤去語が残る場合は違反としない。"""
    _init_repo(
        tmp_path,
        {
            "agent-toolkit/agent_toolkit/_plan/structure/constants.py": 'LEGACY = ("近接検証",)\n',
            "agent-toolkit/skills/write-plan/references/plan-format.md": ("旧名「近接検証」の表は読み取り互換で受理する。\n"),
            "agent-toolkit/agent_toolkit/_plan/structure/parsing_test.py": 'LEGACY = "近接検証"\n',
        },
    )

    assert not _find_violations(tmp_path)


@pytest.mark.parametrize(
    ("relative", "body", "rejected"),
    [
        (
            "docs/development/concepts-planning.md",
            "  「終端工程」は内容に応じて「公開工程」「公開後の操作」「終了工程」を指す。\n",
            False,
        ),
        ("docs/development/concepts-planning.md", "終端工程を開始する。\n", True),
        ("docs/development/design-review-acceptance.md", "過去の標識「証拠行」を読む。\n", True),
        ("docs/development/design-review-acceptance.md", "証拠行を新たに記す。\n", True),
        ("docs/development/design-review-acceptance.md", "振り返り担当を起動する。\n", True),
        ("docs/development/design-session-review-analysis.md", "撤去した振り返り担当の経緯。\n", False),
        ("docs/development/design-session-review-analysis.md", "起草担当を追加する。\n", True),
        ("docs/development/design.md", "標識「証拠行」を読む。\n", True),
        ("docs/development/design.md", "振り返り担当の経緯。\n", True),
        (
            "agent-basics/skills/writing-standards/SKILL.md",
            "成果物を使う人自身が読むガイドの見出しや案内では「利用者向け」も使える。\n",
            False,
        ),
        (
            "agent-basics/skills/writing-standards/SKILL.md",
            "利用者が実装する。\n",
            True,
        ),
    ],
)
def test_moved_design_records_preserve_allowed_line_scope(
    tmp_path: pathlib.Path, relative: str, body: str, rejected: bool
) -> None:
    _init_repo(tmp_path, {relative: body})

    violations = _find_violations(tmp_path)

    assert bool(violations) == rejected
    if rejected:
        assert len(violations) == 1
        assert violations[0].startswith(f"{relative}:1:")
