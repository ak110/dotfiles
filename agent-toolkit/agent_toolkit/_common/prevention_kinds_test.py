import pytest

from agent_toolkit._common import prevention_kinds


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("自動検出: 検査を足す。文書: 実例を載せる。", True),
        ("被覆 既存の検査が防ぐ。", True),
        ("**見送り**: 継続コストが大きい。", True),
        ("引き継ぎ。観測: …", True),
        ("設計書を直す。", False),
        ("文書化する。", False),
        ("担当が注意する。", False),
        ("手順: 次から気を付ける。", False),
    ],
)
def test_starts_with_kind(text: str, *, expected: bool) -> None:
    assert prevention_kinds.starts_with_kind(text) is expected


@pytest.mark.parametrize(
    ("text", "missing"),
    [
        ("被覆: 20261208-170303-001の対策が止めた。", []),
        ("引き継ぎ: 20261208-170303-001.mdへ渡した。", []),
        ("被覆: f844dba55の警告が止めた。", []),
        ("引き継ぎ: {{key:prevention}}で調べる。", []),
        ("引き継ぎ: まだ登録していない。", ["引き継ぎ"]),
        ("自動検出: 検査を足す。被覆: 既存の検査が防ぐ。", ["被覆"]),
        ("被覆: 2026年12月8日の変更が止めた。", ["被覆"]),
        ("文書: 実例を載せる。", []),
    ],
)
def test_kinds_missing_location(text: str, missing: list[str]) -> None:
    assert prevention_kinds.kinds_missing_location(text) == missing
    assert prevention_kinds.states_summary(text) is (not missing)


def test_temporary_instruction_is_not_prevention() -> None:
    assert not prevention_kinds.states_summary("確認項目: dir-870を記録しました")
    assert prevention_kinds.states_summary("自動検出: 配布する検査で停止中の誤記を拒否する")
    assert prevention_kinds.states_summary("設計: 稼働情報を直接表示する")
