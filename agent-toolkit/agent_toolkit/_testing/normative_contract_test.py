import pytest

from agent_toolkit._testing.normative_contract import read_contract


@pytest.mark.parametrize("defect", ["", "condition", "target", "section", "empty"])
def test_contract_requires_selected_whole_document_route(tmp_path, defect):
    root = tmp_path / "agent-toolkit"
    references = root / "skills/entry/references"
    references.mkdir(parents=True)
    manifest = root / ".claude-plugin/plugin.json"
    manifest.parent.mkdir()
    manifest.write_text('{"name":"agent-toolkit"}', encoding="utf-8")
    source = references / "entry.md"
    target = references / "selected.md"
    target.write_text("" if defect == "empty" else "# 選択資料\n\n## 本文\n\n必要な本文。\n", encoding="utf-8")
    (references / "other.md").write_text("# 別資料\n\n別用途。\n", encoding="utf-8")
    condition = "別条件" if defect == "condition" else "実装前"
    material = f"agent-toolkit:entry/references/{'other' if defect == 'target' else 'selected'}.md"
    if defect == "section":
        material += "#本文"
    source.write_text(
        f"# 入口\n\n| 時点または条件 | 全文読む資料 |\n| --- | --- |\n| {condition} | `{material}` |\n",
        encoding="utf-8",
    )
    if defect:
        with pytest.raises((AssertionError, ValueError)):
            read_contract(source, root, ("agent-toolkit:entry/references/selected.md", "実装前"))
    else:
        text = read_contract(source, root, ("agent-toolkit:entry/references/selected.md", "実装前"))
        assert "必要な本文。" in text
        assert "別用途。" not in text


@pytest.mark.parametrize("defect", ["", "condition", "target", "section"])
def test_contract_accepts_trigger_sentence_route(tmp_path, defect):
    references = tmp_path / "agent-toolkit/skills/entry/references"
    references.mkdir(parents=True)
    source = references / "entry.md"
    (references / "selected.md").write_text("# 選択資料\n\n必要な本文。\n", encoding="utf-8")
    (references / "other.md").write_text("# 別資料\n\n別用途。\n", encoding="utf-8")
    condition = "別条件の前" if defect == "condition" else "実装を始める前"
    material = f"agent-toolkit:entry/references/{'other' if defect == 'target' else 'selected'}.md"
    if defect == "section":
        material += "#本文"
    source.write_text(f"# 入口\n\n- {condition}は、`{material}`を読む。\n", encoding="utf-8")
    if defect:
        with pytest.raises(AssertionError):
            read_contract(source, tmp_path / "agent-toolkit", ("agent-toolkit:entry/references/selected.md", "実装を始める前"))
    else:
        assert "必要な本文。" in read_contract(
            source, tmp_path / "agent-toolkit", ("agent-toolkit:entry/references/selected.md", "実装を始める前")
        )
