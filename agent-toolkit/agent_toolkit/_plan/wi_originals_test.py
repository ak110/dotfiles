import pytest

from agent_toolkit._common import next_action
from agent_toolkit._plan import wi_originals

_FIRST = "20261125-030100-001.md"
_SECOND = "20261125-030100-002.md"


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_wi_show_envelope_returns_the_saved_body(newline):
    saved = "---\ntype: awi\nsource: fixture\n---\n# 原本\n## 反映内容と反映先\n- 対象\n## 完成条件\n- 確認\n"
    display = f"## target_repo: github.com/example/repo\n### {_FIRST} [processing]\n{saved}"
    assert wi_originals.normalize_wi_original(display.replace("\n", newline), _FIRST) == saved
    with pytest.raises(ValueError, match="対象WI名"):
        wi_originals.normalize_wi_original(display, _SECOND)
    with pytest.raises(ValueError, match="表示見出し"):
        wi_originals.normalize_wi_original(display + "\n" + display)
    with pytest.raises(ValueError, match="frontmatter"):
        wi_originals.normalize_wi_original("余分な行\n" + saved, _FIRST)


def _show_warning(message: str) -> str:
    return (
        next_action.with_next_action(f"{next_action.WARNING_PREFIX}{message}", "最新の一覧が必要なら --pull を指定する") + "\n"
    )


def test_wi_show_output_with_atk_warnings_before_the_heading_is_normalized() -> None:
    """標準エラーをまとめて受け取った`atk wi show`の出力の、見出しの前の警告と次の操作の組だけを除く。  pyfltr: allow-comment"""
    saved = "---\ntype: awi\nsource: fixture\n---\n# 原本\n## 反映内容と反映先\n- 対象\n## 完成条件\n- 確認\n"
    display = f"## target_repo: github.com/example/repo\n### {_FIRST} [processing]\n{saved}"
    stale = _show_warning("ローカルのWIを表示するため、結果が古い可能性がある。裏の最終取得: 未取得")
    unhealthy = _show_warning("以前のprivate-notes同期が未回復")
    for prelude in (stale, stale + unhealthy):
        for newline in ("\n", "\r\n"):
            assert wi_originals.normalize_wi_original((prelude + display).replace("\n", newline), _FIRST) == saved
    with pytest.raises(ValueError, match="対象WI名"):
        wi_originals.normalize_wi_original(stale + display, _SECOND)


@pytest.mark.parametrize(
    "prelude",
    [
        "余分な行\n",
        "警告: 次の操作の行が無い\n",
        "次の操作: 警告の行が無い\n",
        "{warning}余分な行\n",
        "余分な行\n{warning}",
    ],
)
def test_prelude_other_than_atk_warnings_still_fails(prelude: str) -> None:
    """警告と次の操作の組以外の行が見出しの前にあれば、原本の取り違えとして今と同じく失敗する。  pyfltr: allow-comment"""
    saved = "---\ntype: awi\nsource: fixture\n---\n# 原本\n## 完成条件\n- 確認\n"
    display = f"## target_repo: github.com/example/repo\n### {_FIRST} [processing]\n{saved}"
    original = prelude.format(warning=_show_warning("古い可能性がある")) + display
    with pytest.raises(ValueError, match="frontmatterが本文の先頭に無い"):
        wi_originals.normalize_wi_original(original, _FIRST)


@pytest.mark.parametrize("pairs", [1, 2])
@pytest.mark.parametrize("trailing_newline", [True, False])
def test_atk_warnings_only_original_returns_unchanged(pairs: int, trailing_newline: bool) -> None:
    """警告と次の操作の組だけで見出しの無い原本は、添字の範囲外で落ちずに元の文字列のまま扱う。  pyfltr: allow-comment"""
    original = _show_warning("古い可能性がある") * pairs
    if not trailing_newline:
        original = original.removesuffix("\n")
    assert wi_originals.normalize_wi_original(original, _FIRST) == original


def test_atk_warnings_before_a_saved_body_still_fail() -> None:
    """表示見出しの無い保存本文の前の警告は除かず、今と同じく失敗する。  pyfltr: allow-comment"""
    saved = "---\ntype: awi\nsource: fixture\n---\n# 原本\n## 完成条件\n- 確認\n"
    with pytest.raises(ValueError, match="frontmatterが本文の先頭に無い"):
        wi_originals.normalize_wi_original(_show_warning("古い可能性がある") + saved, _FIRST)


def test_original_without_frontmatter_can_quote_a_yaml_example():
    original = "# 原文\n```yaml\n---\ntype: awi\n---\n```\n## 完成条件\n- 確認\n"
    assert wi_originals.normalize_wi_original(original, _FIRST) == original


def test_wi_show_envelope_with_target_branch():
    body = "---\ntype: awi\nsource: fixture\n---\n# 原本\n## 完成条件\n- 確認\n"
    show = f"## target_repo: github.com/example/repo\n### {_FIRST} [processing] target_branch=develop\n{body}"
    assert wi_originals.normalize_wi_original(show, _FIRST) == body
