# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

import json
import pathlib

import pytest
import yaml
from selection_merge_test import _cost, _item, _merge_into_existing
from selection_merge_test import fixture_inputs as fixture_inputs


def test_merge_rejects_temporary_lane_named_after_other_existing_lane(
    inputs: tuple[pathlib.Path, pathlib.Path, pathlib.Path], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, existing, added = inputs
    saved = existing.read_text(encoding="utf-8")
    addition = yaml.safe_load(added.read_text(encoding="utf-8"))
    addition["選定"] = [_item("c.md", "lane-02")]
    addition["レーンの所要時間"] = [_cost("lane-02")]
    added.write_text(yaml.safe_dump(addition, allow_unicode=True), encoding="utf-8")
    mapping = tmp_path / "map.json"
    mapping.write_text(json.dumps({"lane-02": "lane-01"}), encoding="utf-8")
    capsys.readouterr()
    assert _merge_into_existing(repo, existing, added, mapping) == 2
    err = capsys.readouterr().err
    assert "lane-02" in err
    assert "仮名を既存レーン名と重ならない名前へ付け替えて同じコマンドを再実行する" in err
    assert existing.read_text(encoding="utf-8") == saved
    addition["選定"] = [_item("c.md", "lane-09")]
    addition["レーンの所要時間"] = [_cost("lane-09")]
    added.write_text(yaml.safe_dump(addition, allow_unicode=True), encoding="utf-8")
    mapping.write_text(json.dumps({"lane-09": "lane-01"}), encoding="utf-8")
    assert _merge_into_existing(repo, existing, added, mapping) == 0, capsys.readouterr().err


__all__ = ["fixture_inputs"]
