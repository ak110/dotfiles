import json
import pathlib

import pytest
import yaml
from agent_toolkit._testing.selection_check_support import additional_active_items
from selection_merge_test import (
    _allocation,
    _cost,
    _dispatch,
    _item,
    _merge_with_costs,
    _merge_with_restricted_body,
    fixture_inputs,
)


def test_public_merge_transforms_existing_predecessor(
    inputs: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
) -> None:
    repo, existing, added = inputs
    old = yaml.safe_load(existing.read_text(encoding="utf-8"))
    old["レーンの所要時間"][1].update({"段階": 2, "先行レーン": ["lane-01"]})
    existing.write_text(yaml.safe_dump(old, allow_unicode=True), encoding="utf-8")
    added.write_text(
        yaml.safe_dump(
            {
                "選定": [_item("c.md", "lane-03"), _item("d.md", "lane-04")],
                "見込みの補正": {"係数": 1, "参照した記録": [], "除外した記録": []},
                "レーンの所要時間": [_cost("lane-03"), _cost("lane-04", **{"段階": 2, "先行レーン": ["lane-03"]})],
                "単一段階案の完了見込み秒数": 30,
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    mapping = tmp_path / "map.json"
    mapping.write_text(json.dumps({"lane-03": "lane-01", "lane-04": "lane-02"}), encoding="utf-8")
    output = tmp_path / "result.yaml"
    assert (
        _dispatch(
            str(existing), "--merge", str(added), "--lane-map", str(mapping), "--output", str(output), "--work-dir", str(repo)
        )
        == 0
    )
    result = yaml.safe_load(output.read_text(encoding="utf-8"))
    assert result["レーンの所要時間"][1]["先行レーン"] == ["lane-01"]
    assert result["選定"][-1]["レーン"] == "lane-02"


def test_public_merge_applies_final_cost_updates_and_preserves_metadata(
    inputs: tuple[pathlib.Path, pathlib.Path, pathlib.Path], tmp_path: pathlib.Path
) -> None:
    repo, existing, added = inputs
    metadata = {
        "再開位置": "計画なし",
        "上流投入": "なし",
        "上流投入先": ["/upstream"],
        "上流要求": "契約",
        "プロジェクト固有の公開後の操作の順序": "公開後に反映",
    }
    originals = []
    for path in (existing, added):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        for item in data["選定"]:
            item.update({**metadata, "詳細化要否": "詳細化あり"})
        originals.extend(data["選定"])
        path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    mapping = tmp_path / "map.json"
    mapping.write_text(json.dumps({"lane-03": "lane-01", "lane-04": "lane-02"}), encoding="utf-8")
    updates = {
        "lane-01": {"実装秒数": 15.5, "統合秒数": 0, "補正前の実装秒数": 15.5, "補正前の統合秒数": 0, "根拠": "再見積りを確定"}
    }
    costs = tmp_path / "costs.json"
    costs.write_text(json.dumps(updates, ensure_ascii=False), encoding="utf-8")
    before = {path: path.read_bytes() for path in (existing, added, mapping, costs)}
    output = tmp_path / "output.yaml"
    assert _merge_with_costs(repo, existing, added, mapping, costs, output) == 0
    result = yaml.safe_load(output.read_text(encoding="utf-8"))
    assert result["選定"][:-2] == originals[:-2]
    for item, original in zip(result["選定"][-2:], originals[-2:], strict=True):
        assert item == {**original, "レーン": {"lane-03": "lane-01", "lane-04": "lane-02"}[original["レーン"]]}
    assert result["レーンの所要時間"][0] == {"レーン": "lane-01", "先行レーン": [], "統合状態": "未統合", **updates["lane-01"]}
    assert result["レーンの所要時間"][1]["実装秒数"] == 20
    assert all(path.read_bytes() == value for path, value in before.items())

    (repo / "EXTRA.md").write_text("# 別の反映先\n", encoding="utf-8")
    (repo.parent / "notes/processing/e.md").write_text(
        "---\ntype: awi\n---\n\n## 反映内容と反映先\n\n`EXTRA.md`を変える。\n", encoding="utf-8"
    )
    additional = tmp_path / "additional.yaml"
    additional.write_text(
        yaml.safe_dump(
            {
                "選定": [_item("e.md", "lane-03")],
                "見込みの補正": {"係数": 1, "参照した記録": [], "除外した記録": []},
                "レーンの所要時間": [_cost("lane-03")],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    second_map = tmp_path / "second-map.json"
    second_map.write_text(json.dumps({"lane-03": "lane-01"}), encoding="utf-8")
    second_costs = tmp_path / "second-costs.json"
    final_cost = {"実装秒数": 11, "統合秒数": 1, "補正前の実装秒数": 11, "補正前の統合秒数": 1, "根拠": "既存レーンの確定値"}
    second_costs.write_text(json.dumps({"lane-01": final_cost}, ensure_ascii=False), encoding="utf-8")
    assert _merge_with_costs(repo, output, additional, second_map, second_costs, output) == 0
    final = yaml.safe_load(output.read_text(encoding="utf-8"))
    assert final["選定"][:-1] == result["選定"]
    assert [item["WI"] for item in final["選定"] if not item["WI"].startswith("active-")] == [
        "a.md",
        "b.md",
        "c.md",
        "d.md",
        "e.md",
    ]
    assert final["選定"][-1]["レーン"] == "lane-01"
    assert final["レーンの所要時間"][1] == result["レーンの所要時間"][1]
    assert final["レーンの所要時間"][0] == {"レーン": "lane-01", "先行レーン": [], "統合状態": "未統合", **final_cost}
    assert all(path.read_bytes() == value for path, value in before.items())


@pytest.mark.parametrize(
    "updates",
    [
        None,
        [],
        {"lane-09": {"実装秒数": 1, "統合秒数": 1, "根拠": "外部"}},
        {"lane-01": {"実装秒数": True, "統合秒数": 1, "根拠": "型"}},
        {"lane-01": {"実装秒数": 1, "統合秒数": -1, "根拠": "型"}},
        {"lane-01": {"実装秒数": 1, "根拠": "欠落"}},
        {"lane-01": {"実装秒数": 1, "統合秒数": 1, "根拠": " "}},
        {"lane-01": {"実装秒数": 1, "統合秒数": 1, "根拠": "値", "段階": 2}},
    ],
)
def test_public_merge_rejects_invalid_cost_updates(
    inputs: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    updates: object,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, existing, added = inputs
    mapping = tmp_path / "map.json"
    mapping.write_text(json.dumps({"lane-03": "lane-01", "lane-04": "lane-02"}), encoding="utf-8")
    costs = tmp_path / "costs.json"
    costs.write_text(json.dumps(updates, ensure_ascii=False), encoding="utf-8")
    before = {path: path.read_bytes() for path in (existing, added, mapping, costs)}
    assert _merge_with_costs(repo, existing, added, mapping, costs, existing) == 2
    assert "次の操作:" in capsys.readouterr().err
    assert all(path.read_bytes() == value for path, value in before.items())


@pytest.mark.parametrize("existing_comparison", [None, 99])
def test_public_merge_accepts_whole_selection_with_or_without_legacy_comparison(
    inputs: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    existing_comparison: int | None,
) -> None:
    repo, existing, added = inputs
    selected = [_item("a.md", "lane-01"), _item("b.md", "lane-02")]
    selected.extend(additional_active_items(repo, repo.parent / "notes", "lane-01", 9))
    original: dict[str, object] = {
        "選定": selected,
        "見込みの補正": {"係数": 1, "参照した記録": [], "除外した記録": []},
        "レーンの所要時間": [_cost("lane-01"), _cost("lane-02", **{"段階": 2, "先行レーン": ["lane-01"]})],
        "初回配分": _allocation({str(row["WI"]): str(row["レーン"]) for row in selected}, 11),
    }
    if existing_comparison is not None:
        original["単一段階案の完了見込み秒数"] = existing_comparison
    existing.write_text(yaml.safe_dump(original), encoding="utf-8")
    data: dict[str, object] = {
        "選定": [_item("c.md", "lane-03"), _item("d.md", "lane-04")],
        "見込みの補正": {"係数": 1, "参照した記録": [], "除外した記録": []},
        "レーンの所要時間": [_cost("lane-03"), _cost("lane-04", **{"段階": 2, "先行レーン": ["lane-03"]})],
    }
    mapping = tmp_path / "map.json"
    mapping.write_text(json.dumps({"lane-03": "lane-01", "lane-04": "lane-02"}), encoding="utf-8")
    for comparison in (None, 31):
        if comparison is not None:
            data["単一段階案の完了見込み秒数"] = comparison
        added.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
        output = tmp_path / "result.yaml"
        assert _merge_with_restricted_body(inputs, mapping, output, "c.md") == 0, capsys.readouterr().err
        assert yaml.safe_load(output.read_text(encoding="utf-8")).get("単一段階案の完了見込み秒数") == comparison
        assert _dispatch(str(output), "--history", "--work-dir", str(repo)) == 0


def test_merge_preserves_item_integration_state(
    inputs: tuple[pathlib.Path, pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
) -> None:
    repo, existing, added = inputs
    original = yaml.safe_load(existing.read_text(encoding="utf-8"))
    original["レーンの所要時間"][0]["統合状態"] = "統合済み"
    existing.write_text(yaml.safe_dump(original, allow_unicode=True), encoding="utf-8")
    addition = yaml.safe_load(added.read_text(encoding="utf-8"))
    addition["選定"][0]["統合状態"] = "統合済み"
    addition["選定"].extend(additional_active_items(repo, repo.parent / "notes", "lane-03", 8))
    added.write_text(yaml.safe_dump(addition, allow_unicode=True), encoding="utf-8")
    mapping = tmp_path / "map.json"
    mapping.write_text(json.dumps({"lane-03": "lane-01", "lane-04": "lane-02"}), encoding="utf-8")
    output = tmp_path / "whole.yaml"
    assert (
        _dispatch(
            str(existing), "--merge", str(added), "--lane-map", str(mapping), "--output", str(output), "--work-dir", str(repo)
        )
        == 0
    )
    result = yaml.safe_load(output.read_text(encoding="utf-8"))
    assert {row["レーン"]: row["統合状態"] for row in result["レーンの所要時間"]} == {"lane-01": "未統合", "lane-02": "未統合"}
    items = {
        item["WI"]: item.get("統合状態", "未統合") for item in result["選定"] if not item["WI"].startswith("active-lane-03-")
    }
    assert items == {
        "a.md": "統合済み",
        "b.md": "未統合",
        "c.md": "未統合",
        "d.md": "未統合",
        **{f"active-lane-01-{index}.md": "統合済み" for index in range(9)},
    }


__all__ = ["fixture_inputs"]
