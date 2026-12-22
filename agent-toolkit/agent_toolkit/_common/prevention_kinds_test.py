from agent_toolkit._common import prevention_kinds


def test_temporary_instruction_is_not_prevention() -> None:
    assert prevention_kinds.temporary_only("確認項目: dir-870を記録しました")
    assert prevention_kinds.temporary_only("文書: 判断記録に残す")
    assert prevention_kinds.temporary_only("設計: 経路を1つにする。確認項目: dir-870を後任に伝える")
    assert not prevention_kinds.temporary_only("自動検出: 配布する検査で停止中の誤記を拒否する")
    assert not prevention_kinds.temporary_only("設計: 稼働情報を直接表示する")


def test_rule_text_is_no_longer_an_adopted_kind() -> None:
    for kind in ("文書", "確認項目"):
        assert prevention_kinds.retired_kind(f"{kind}: 条文を足す") == kind
        assert f"`{kind}`" not in prevention_kinds.KINDS_GUIDANCE
