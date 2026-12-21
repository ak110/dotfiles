from agent_toolkit._common import prevention_kinds


def test_temporary_instruction_is_not_prevention() -> None:
    assert prevention_kinds.temporary_only("確認項目: dir-870を記録しました")
    assert not prevention_kinds.temporary_only("自動検出: 配布する検査で停止中の誤記を拒否する")
    assert not prevention_kinds.temporary_only("設計: 稼働情報を直接表示する")
