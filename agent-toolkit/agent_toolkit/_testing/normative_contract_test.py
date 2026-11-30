import pytest

from agent_toolkit._testing.normative_contract import read_contract, read_contract_section


@pytest.mark.parametrize("defect", ["", "condition", "target", "section", "empty"])
def test_contract_requires_selected_whole_document_route(tmp_path, defect):
    root = tmp_path / "agent-toolkit"
    references = root / "skills" / "entry" / "references"
    references.mkdir(parents=True)
    manifest = root / ".claude-plugin/plugin.json"
    manifest.parent.mkdir()
    manifest.write_text('{"name":"agent-toolkit"}', encoding="utf-8")
    source = references / "entry.md"
    target = references / "selected.md"
    target.write_text("" if defect == "empty" else "# 選択資料\n\n## 本文\n\n必要な本文。\n", encoding="utf-8")
    (references / "other.md").write_text("# 別資料\n\n別用途。\n", encoding="utf-8")
    condition = "別条件" if defect == "condition" else "実装前"
    material = "other.md" if defect == "target" else "selected.md"
    if defect == "section":
        material += "#本文"
    source.write_text(
        f"# 入口\n\n| 時点または条件 | 全文読む資料 |\n| --- | --- |\n| {condition} | `{material}` |\n",
        encoding="utf-8",
    )
    if defect:
        with pytest.raises((AssertionError, ValueError)):
            read_contract(source, root, ("selected.md", "実装前"))
    else:
        text = read_contract(source, root, ("selected.md", "実装前"))
        assert "必要な本文。" in text
        assert "別用途。" not in text


@pytest.mark.parametrize("defect", ["", "condition", "target", "section"])
def test_contract_accepts_trigger_sentence_route(tmp_path, defect):
    references = tmp_path / "agent-toolkit" / "skills" / "entry" / "references"
    references.mkdir(parents=True)
    source = references / "entry.md"
    (references / "selected.md").write_text("# 選択資料\n\n必要な本文。\n", encoding="utf-8")
    (references / "other.md").write_text("# 別資料\n\n別用途。\n", encoding="utf-8")
    condition = "別条件の前" if defect == "condition" else "実装を始める前"
    material = "other.md" if defect == "target" else "selected.md"
    if defect == "section":
        material += "#本文"
    source.write_text(f"# 入口\n\n- {condition}は、`{material}`を読む。\n", encoding="utf-8")
    if defect:
        with pytest.raises(AssertionError):
            read_contract(source, tmp_path / "agent-toolkit", ("selected.md", "実装を始める前"))
    else:
        assert "必要な本文。" in read_contract(source, tmp_path / "agent-toolkit", ("selected.md", "実装を始める前"))


@pytest.mark.parametrize("form", ["lead", "line", "path", "missing", "other-heading", "duplicate"])
def test_contract_section_route_by_skill_name(tmp_path, form):
    plugin = tmp_path / "agent-toolkit"
    roles = plugin / "skills" / "delegate" / "roles"
    roles.mkdir(parents=True)
    review = plugin / "skills" / "review"
    review.mkdir(parents=True)
    (review / "SKILL.md").write_text("# レビュー\n\n## 受領\n\n受領の本文。\n\n## 起動\n\n起動の本文。\n", encoding="utf-8")
    heading = "起動" if form == "other-heading" else "受領"
    bodies = {
        "lead": f"各工程の前に、reviewの該当する節に従う。\n\n- 返却を受領する前は「{heading}」に従う。\n",
        "line": f"- 返却を受領する前は、reviewの「{heading}」に従う。\n",
        "path": f"- 返却を受領する前は`../../review/SKILL.md`「{heading}」に従う。\n",
        "missing": f"- 返却を受領する前は「{heading}」に従う。\n",
        "other-heading": f"- 返却を受領する前は、reviewの「{heading}」に従う。\n",
        "duplicate": (
            f"- 返却を受領する前は、reviewの「{heading}」に従う。\n- 返却を受領する前は、reviewの「{heading}」を読む。\n"
        ),
    }
    source = roles / "sample.parent.md"
    source.write_text(f"# 起動\n\n## 条件と行動\n\n{bodies[form]}\n## 次\n", encoding="utf-8")
    if form in ("missing", "other-heading", "duplicate"):
        with pytest.raises(AssertionError):
            read_contract_section(source, plugin, "../../review/SKILL.md", "返却を受領する前", "受領")
    else:
        assert "受領の本文。" in read_contract_section(source, plugin, "../../review/SKILL.md", "返却を受領する前", "受領")
