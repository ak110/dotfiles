import pytest
import session_evidence_candidates_wi as candidates_wi


@pytest.mark.parametrize(
    ("question", "report"),
    [
        ("2026-10-06のrepoの作業結果について、この対応で問題ありませんか？", True),
        ("2026年10月6日のrepoの作業結果と振り返りについて、この対応で問題ありませんか？", True),
        ("2026-12-07の振り返り（batch）（dotfiles）の結果について、この対応で問題ありませんか？", True),
        ("2026-12-07の週次の外部情報の調査（dotfiles）の結果について、この対応で問題ありませんか？", True),
        ("この作業の結果について、この対応で問題ありませんか？", False),
        ("この変更を公開してよいですか？", False),
    ],
)
def test_report_question_matches_old_and_new_forms(question, report):
    # 保存済みの旧い問い文と新しい固定形の両方を作業完了報告として除く契約。  pyfltr: allow-comment
    assert (candidates_wi._REPORT_UWI_QUESTION.search(question) is not None) is report  # noqa: SLF001  # pylint: disable=protected-access
