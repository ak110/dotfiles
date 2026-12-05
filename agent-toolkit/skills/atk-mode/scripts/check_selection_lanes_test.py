# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

import pathlib
import typing

import check_selection
import pytest
import yaml
from agent_toolkit._plan import selection as contract
from agent_toolkit._testing.selection_check_support import (
    _awi,
    _dispatch,
    _initial_allocation,
    _write_selection,
)
from agent_toolkit._testing.selection_check_support import fixture_env as fixture_env


@pytest.mark.parametrize("option", ["--merge", "--lane-map"])
def test_merge_options_must_be_provided_together(tmp_path: pathlib.Path, option: str) -> None:
    with pytest.raises(SystemExit) as error:
        check_selection.main([str(tmp_path / "selection.yaml"), option, str(tmp_path / "other")])
    assert error.value.code == 2


def test_cost_updates_require_merge(tmp_path: pathlib.Path) -> None:
    assert _dispatch(str(tmp_path / "selection.yaml"), "--lane-cost-updates", str(tmp_path / "updates.json")) == 2


def test_public_check_requires_single_stage_estimate(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    for wi in ("a.md", "b.md"):
        _awi(notes, wi, "`src/model.py`を変える。")
    path = _write_selection(
        tmp_path / "selection.yaml",
        [{"WI": wi, "レーン": lane, "書込対象": ["src/model.py"]} for wi, lane in (("a.md", "lane-01"), ("b.md", "lane-02"))],
        [{"レーン": "lane-01"}, {"レーン": "lane-02", "段階": 2, "先行レーン": ["lane-01"]}],
    )
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    field = "単一段階案の完了見込み秒数"
    for value in (None, 0, 1320):
        data.pop(field, None)
        if value is not None:
            data[field] = value
        path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
        assert _dispatch(str(path), "--work-dir", str(repo), "--body-wi", "a.md") == 0
        result = capsys.readouterr()
        assert not result.err
        assert (field in result.out) == (value is not None)
    path = _write_selection(tmp_path / "single.yaml", [{"WI": "a.md", "レーン": "lane-01", "書込対象": ["src/model.py"]}])
    assert _dispatch(str(path), "--work-dir", str(repo)) == 0
    assert field not in capsys.readouterr().out


@pytest.mark.parametrize("value", ["100", True, -1, [], None])
def test_public_check_rejects_invalid_single_stage_estimate(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str], value: object
) -> None:
    repo, _notes = env
    path = _write_selection(tmp_path / "selection.yaml", [])
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["単一段階案の完了見込み秒数"] = value
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    assert _dispatch(str(path), "--work-dir", str(repo)) == 2
    message = capsys.readouterr().err
    assert "単一段階案の完了見込み秒数" in message and "型" in message and "次の操作:" in message


def test_public_check_accepts_zero_candidate_selection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = tmp_path / "notes"
    (notes / "processing").mkdir(parents=True)
    path = tmp_path / "selection.yaml"
    _write_selection(path, [])
    monkeypatch.setattr(check_selection._plan_file, "private_notes_root", lambda: notes)  # pylint: disable=protected-access
    assert check_selection.main([str(path), "--work-dir", str(tmp_path)]) == 0, capsys.readouterr().err


def test_public_check_model_and_stage_selection_contract(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    for name in ("a.md", "b.md"):
        _awi(notes, name, "`src/model.py`を書き込む。")

    def run(second_lane: str, second_models: dict[str, str], prior: list[str]) -> tuple[int, str]:
        selection = _write_selection(
            tmp_path / "selection.yaml",
            [
                {
                    "WI": "a.md",
                    "レーン": "lane-01",
                    "書込対象": ["src/model.py"],
                    "担当モデル": {"実装担当": "claude:opus/high"},
                },
                {"WI": "b.md", "レーン": second_lane, "書込対象": ["src/model.py"], "担当モデル": second_models},
            ],
            [
                {"レーン": "lane-01", "段階": 1, "根拠": "先行"},
                *([{"レーン": "lane-02", "段階": 2, "先行レーン": prior, "根拠": "後段"}] if second_lane == "lane-02" else []),
            ],
        )
        code = _dispatch("--work-dir", str(repo), str(selection))
        return code, capsys.readouterr().err

    assert run("lane-02", {"実行レビュー担当": "codex:gpt-6-sol/medium"}, ["lane-01"]) == (0, "")

    code, err = run("lane-02", {"実行レビュー担当": "codex:gpt-6-sol/medium"}, [])
    assert code == 1
    assert "lane-02: 段階2の後段に先行レーンがない" in err

    assert run("lane-01", {"実装担当": "codex:gpt-6-sol/medium"}, []) == (0, "")


_SUMMARY = {
    "staged": (
        "WI総数: 4",
        "通常レーン数: 2",
        '着手条件を満たすレーン: ["lane-01", "lane-02"]',
        "単一段階案の完了見込み秒数: 1500",
        'lane-01: WI 2件、段階 1、先行レーン []、実装秒数 900、統合秒数 120、WI ["a.md", "b.md"]',
        'lane-02: WI 1件、段階 2、先行レーン ["lane-01"]、実装秒数 300.5、統合秒数 30、WI ["d.md"]',
        'レーン: なし: ["c.md"]',
    ),
    "legacy": (
        "WI総数: 2",
        "通常レーン数: 1",
        'lane-01: WI 1件、段階 1、先行レーン []、実装秒数 450、統合秒数 45、WI ["a.md"]',
        'レーン: なし: ["c.md"]',
    ),
    "empty": ("WI総数: 0", "通常レーン数: 0", "レーン: なし: []"),
}


@pytest.mark.parametrize("layout", ["staged", "legacy", "empty"])
def test_public_command_prints_lane_summary_on_success(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str], layout: str
) -> None:
    repo, notes = env
    for name in ("a.md", "b.md", "c.md"):
        _awi(notes, name, "`src/model.py`を変える。")
    _awi(notes, "d.md", "`docs/development/design.md`を変える。")
    selection: dict[str, typing.Any]
    if layout == "staged":
        _awi(notes, "d.md", "`src/model.py`を変える。")
        selection = {
            "選定": [
                {"WI": "a.md", "レーン": "lane-01", "書込対象": ["src/model.py"]},
                {"WI": "b.md", "レーン": "lane-01", "書込対象": ["src/model.py"]},
                {"WI": "d.md", "レーン": "lane-02", "書込対象": ["src/model.py"]},
                {"WI": "c.md", "レーン": "なし", "書込対象": []},
            ],
            "レーンの所要時間": [
                {"レーン": "lane-01", "実装秒数": 900, "統合秒数": 120, "根拠": "先行"},
                {"レーン": "lane-02", "段階": 2, "先行レーン": ["lane-01"], "実装秒数": 300.5, "統合秒数": 30, "根拠": "後段"},
            ],
            "単一段階案の完了見込み秒数": 1500,
        }
    elif layout == "legacy":
        selection = {
            "decisions": [
                {"awi": "a.md", "lane": "lane-01", "write_files": ["src/model.py"]},
                {"awi": "c.md", "lane": "なし", "write_files": []},
            ],
            "lane_costs": [
                {"lane": "lane-01", "implementation_seconds": 450, "integration_seconds": 45, "rationale": "旧形式"}
            ],
        }
    else:
        selection = {"選定": [], "レーンの所要時間": []}
    selection["見込みの補正"] = {"係数": 1, "参照した記録": [], "除外した記録": []}
    for row in selection.get("レーンの所要時間", selection.get("lane_costs", [])):
        row["補正前の実装秒数"] = row.get("実装秒数", row.get("implementation_seconds"))
        row["補正前の統合秒数"] = row.get("統合秒数", row.get("integration_seconds"))
    for item in selection.get("選定", selection.get("decisions", [])):
        item.setdefault("鮮度" if "WI" in item else "staleness", {"status": "current", "later_commit_count": 0})
    selection["初回配分"] = _initial_allocation(selection.get("選定", selection.get("decisions", [])))
    path = tmp_path / "selection.yaml"
    path.write_text(yaml.safe_dump(selection, allow_unicode=True), encoding="utf-8")

    assert _dispatch("--work-dir", str(repo), str(path)) == 0
    result = capsys.readouterr()
    assert result.err == ""
    assert set(_SUMMARY[layout]) <= set(result.out.splitlines())


@pytest.mark.parametrize(
    ("dependency", "integrated", "ready", "waiting"),
    [
        (None, False, '["lane-01", "lane-02"]', "{}"),
        ([], False, '["lane-01", "lane-02"]', "{}"),
        (["lane-01"], False, '["lane-01"]', '{"lane-02": ["lane-01"]}'),
        (["lane-01"], True, '["lane-02"]', "{}"),
    ],
)
def test_start_summary_distinguishes_start_dependencies_from_integration_order(dependency, integrated, ready, waiting):
    first = {"レーン": "lane-01"}
    if integrated:
        first["統合状態"] = contract.INTEGRATED
    second = {"レーン": "lane-02", "段階": 2, "先行レーン": ["lane-01"]}
    if dependency is not None:
        second["着手前に必要なレーン"] = dependency
    selection: dict[str, object] = {
        "選定": [{"WI": "a.md", "レーン": "lane-01"}, {"WI": "b.md", "レーン": "lane-02"}],
        "レーンの所要時間": [first, second],
    }
    lines = check_selection.summary_lines(selection)
    assert f"着手条件を満たすレーン: {ready}" in lines
    assert f"着手に必要な成果を待つレーン: {waiting}" in lines
    history = check_selection.summary_lines(selection, history=True)
    assert not any(line.startswith("着手") for line in history)


@pytest.mark.parametrize("destination, wait", [("lane-02", "{}"), ("lane-03", '{"lane-02": ["lane-03"]}')])
def test_start_summary_follows_transferred_prerequisite(destination, wait):
    items = [
        {"WI": "done.md", "レーン": "lane-01", "統合状態": "統合済み"},
        {"WI": "moved.md", "レーン": destination, "移管元レーン": ["lane-01"]},
        {"WI": "dependent.md", "レーン": "lane-02"},
        {"WI": "peer.md", "レーン": "lane-03"},
    ]
    costs = [
        {"レーン": "lane-01"},
        {"レーン": "lane-02", "着手前に必要なレーン": ["lane-01"]},
        {"レーン": "lane-03"},
    ]
    lines = check_selection.summary_lines({"選定": items, "レーンの所要時間": costs})
    assert f"着手に必要な成果を待つレーン: {wait}" in lines
    assert not any(line.startswith("着手条件") and "lane-01" in line for line in lines)


@pytest.mark.parametrize("failure", ["content", "input"])
def test_public_command_prints_no_summary_on_failure(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str], failure: str
) -> None:
    repo, notes = env
    _awi(notes, "a.md", "`src/model.py`を変える。")
    decisions: list[dict[str, typing.Any]] = [{"WI": "a.md", "レーン": "lane-01"}]
    costs = [{"レーン": "lane-01", "段階": 3}] if failure == "content" else None
    path = _write_selection(tmp_path / "selection.yaml", decisions, costs)
    if failure == "input":
        path.write_text("選定: [\n", encoding="utf-8")
    assert _dispatch("--work-dir", str(repo), str(path)) == (2 if failure == "input" else 1)
    result = capsys.readouterr()
    assert "次の操作: " in result.err
    assert "WI総数" not in result.out and "通常レーン数" not in result.out


__all__ = ["fixture_env"]


def test_write_order_does_not_imply_start_dependency(tmp_path: pathlib.Path) -> None:
    costs: list[dict[str, typing.Any]] = [
        {"レーン": "lane-01"},
        {"レーン": "lane-02", "段階": 2, "先行レーン": ["lane-01"]},
        {"レーン": "lane-03", "段階": 2, "先行レーン": ["lane-01"], "着手前に必要なレーン": ["lane-01"]},
    ]
    items = [
        {"WI": "a.md", "レーン": "lane-01"},
        {"WI": "b.md", "レーン": "lane-02"},
        {"WI": "c.md", "レーン": "lane-03"},
    ]
    data = yaml.safe_load(_write_selection(tmp_path / "selection.yaml", items, costs).read_text(encoding="utf-8"))
    pending = {row["レーン"]: row for row in contract.pending_lanes(data)}
    assert pending["lane-02"]["先行レーン"] == pending["lane-03"]["先行レーン"] == ["lane-01"]
    assert pending["lane-02"]["着手前に必要なレーン"] == []
    assert pending["lane-03"]["着手前に必要なレーン"] == ["lane-01"]


def test_public_command_derives_stages_from_reordered_rows(
    env: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path
) -> None:
    repo, notes = env
    targets = {"a": "src/model.py", "b": "src/model.py", "c": "src/independent.py", "d": "src/consumer.py"}
    items = []
    for lane, target in targets.items():
        (repo / target).write_text("x", encoding="utf-8")
        _awi(notes, f"{lane}.md", f"`{target}`を変更する。")
        items.append({"WI": f"{lane}.md", "レーン": lane})
    costs = [
        {"レーン": "b", "段階": 2, "先行レーン": ["a"]},
        {"レーン": "a", "段階": 1},
        {"レーン": "c", "段階": 1},
        {"レーン": "d", "段階": 1, "先行レーン": [], "着手前に必要なレーン": ["b"]},
    ]
    source = _write_selection(tmp_path / "selection.yaml", items, costs)
    output = tmp_path / "reordered.yaml"
    assert _dispatch(str(source), "--work-dir", str(repo), "--output", str(output)) == 0
    saved = yaml.safe_load(output.read_text(encoding="utf-8"))
    assert {row["レーン"]: (row["段階"], row["先行レーン"]) for row in saved["レーンの所要時間"]} == {
        "a": (1, []),
        "b": (1, []),
        "c": (1, []),
        "d": (2, ["b"]),
    }


def test_public_command_rejects_order_conflicting_with_required_output(
    env: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    path_name = "src/model.py"
    (repo / path_name).write_text("x", encoding="utf-8")
    for name in ("a.md", "b.md"):
        _awi(notes, name, f"`{path_name}`を変更する。")
    source = _write_selection(
        tmp_path / "selection.yaml",
        [{"WI": f"{lane}.md", "レーン": lane} for lane in ("a", "b")],
        [{"レーン": "a", "着手前に必要なレーン": ["b"]}, {"レーン": "b", "着手前に必要なレーン": ["a"]}],
    )
    output = tmp_path / "reordered.yaml"
    output.write_text("以前の選定", encoding="utf-8")
    assert _dispatch(str(source), "--work-dir", str(repo), "--output", str(output)) == 2
    assert "循環" in capsys.readouterr().err
    assert output.read_text(encoding="utf-8") == "以前の選定"


@pytest.mark.parametrize("key", ["着手前に必要なレーン", "先行レーン"])
def test_public_command_rejects_an_explicit_self_dependency(
    env: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], key: str
) -> None:
    repo, notes = env
    _awi(notes, "a.md", "`README.md`を変える。")
    source = _write_selection(
        tmp_path / "selection.yaml", [{"WI": "a.md", "レーン": "lane-01"}], [{"レーン": "lane-01", key: ["lane-01"]}]
    )
    saved = source.read_bytes()
    for options in ((), ("--output", str(source)), ("--require-integrated",)):
        assert _dispatch(str(source), "--work-dir", str(repo), *options) != 0
        assert "自身を先行レーン" in capsys.readouterr().err
        assert source.read_bytes() == saved
