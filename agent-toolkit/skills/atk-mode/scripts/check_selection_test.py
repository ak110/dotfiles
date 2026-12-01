# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

import json
import pathlib
import typing

import check_selection
import pytest
import selection_compact
import selection_contract
import yaml
from agent_toolkit._atk.wi.listing import selection_snapshot
from agent_toolkit._plan import locations
from agent_toolkit._testing import plan_fixture
from agent_toolkit._testing.selection_check_support import _awi, _dispatch, _run, _write_selection
from agent_toolkit._testing.selection_check_support import fixture_env as fixture_env


def test_public_check_limits_body_scope(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    _awi(notes, "new.md", "`src/model.py`を変更する。")
    _awi(notes, "second.md", "`README.md`を変更する。")
    decisions: list[dict[str, typing.Any]] = [
        {"WI": "old.md", "レーン": "lane-01", "書込対象": []},
        {"WI": "new.md", "レーン": "lane-01", "書込対象": ["src/model.py"]},
        {"WI": "second.md", "レーン": "lane-01", "書込対象": ["../README.md"]},
        {"WI": "none.md", "レーン": "なし", "書込対象": []},
    ]
    path = _write_selection(tmp_path / "selection.yaml", decisions)
    args = (str(path), "--work-dir", str(repo))
    scope = ("--body-wi", "new.md", "--body-wi", "second.md", "--body-wi", "new.md", "--body-wi", "none.md")
    assert _dispatch(*args, *scope) == 1
    result = capsys.readouterr()
    assert "second.md: `書込対象`のパスの不正: ../README.md" in result.err
    assert "old.md:" not in result.err
    assert "不正な要素" in result.err
    decisions[2]["書込対象"] = ["README.md"]
    _write_selection(path, decisions)
    assert _dispatch(*args, *scope) == 0
    result = capsys.readouterr()
    assert result.err == ""
    assert '本文検査対象: ["new.md", "second.md"]' in result.out
    assert "分類と配分の意味はWIの元本文" in result.out
    assert _dispatch(*args) == 1
    assert "old.md: 本文を特定できない" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("violation", "expected", "code"),
    [
        ("overlap", "重複パスの記録不足", 1),
        ("resume", "同じ再開計画を別レーン", 1),
        ("stage", "後段に先行レーンがない", 1),
        ("public", "`公開工程の書込対象`の根拠不足", 1),
        ("structure", "未知の欄", 2),
        ("model-type", "担当別のengine:model/effort", 2),
    ],
)
def test_public_check_keeps_global_checks(
    tmp_path: pathlib.Path,
    env: tuple[pathlib.Path, pathlib.Path],
    capsys: pytest.CaptureFixture[str],
    violation: str,
    expected: str,
    code: int,
) -> None:
    repo, notes = env
    _awi(notes, "new.md", "`README.md`を変更する。")
    old: dict[str, typing.Any] = {"WI": "old.md", "レーン": "lane-01", "書込対象": ["src/model.py"]}
    other: dict[str, typing.Any] = {"WI": "other.md", "レーン": "lane-02", "書込対象": []}
    new = {"WI": "new.md", "レーン": "lane-03", "書込対象": ["README.md"]}
    costs: list[dict[str, typing.Any]] = [{"レーン": f"lane-0{number}"} for number in range(1, 4)]
    if violation == "overlap":
        other["書込対象"] = ["src/model.py"]
    elif violation == "resume":
        old["再開位置"] = other["再開位置"] = "/plans/shared.md"
    elif violation == "stage":
        costs[0]["段階"] = 2
    elif violation == "public":
        old["公開工程の書込対象"] = ["README.md"]
        old["公開工程の規範根拠"] = []
    elif violation == "structure":
        old["unknown"] = True
    else:
        old["担当モデル"] = {"実装担当": "invalid"}
    path = _write_selection(tmp_path / "selection.yaml", [old, other, new], costs)
    assert _dispatch(str(path), "--work-dir", str(repo), "--body-wi", "new.md") == code
    result = capsys.readouterr()
    assert expected in result.err
    assert "本文を特定できない" not in result.err
    assert result.out == ""


@pytest.mark.parametrize("violation", ["classification", "norm-spec"])
def test_public_check_applies_body_rules_only_to_selected_wis(
    tmp_path: pathlib.Path,
    env: tuple[pathlib.Path, pathlib.Path],
    capsys: pytest.CaptureFixture[str],
    violation: str,
) -> None:
    repo, notes = env
    _awi(notes, "old.md", "`src/model.py`を変更する。")
    _awi(notes, "new.md", "`README.md`を変更する。")
    old: dict[str, typing.Any] = {"WI": "old.md", "レーン": "lane-01", "書込対象": ["src/model.py"]}
    if violation == "classification":
        old["書き込まない反映先"] = ["src/model.py"]
        expected = "区分間の重複"
    else:
        (repo / "pyproject.toml").write_text(
            '[[tool.agent-toolkit.pick-wi-check.norm-spec]]\nname = "仕様"\npaths = ["src/"]\nrequire-text = ["設計を読む"]\n',
            encoding="utf-8",
        )
        expected = "プロジェクト規範の指定の不足"
    path = _write_selection(
        tmp_path / "selection.yaml",
        [old, {"WI": "new.md", "レーン": "lane-01", "書込対象": ["README.md"]}],
    )
    args = (str(path), "--work-dir", str(repo))
    assert _dispatch(*args, "--body-wi", "new.md") == 0
    assert capsys.readouterr().err == ""
    assert _dispatch(*args, "--body-wi", "old.md") == 1
    assert f"old.md: {expected}" in capsys.readouterr().err
    assert _dispatch(*args) == 1
    assert f"old.md: {expected}" in capsys.readouterr().err


def test_public_check_rejects_unknown_body_wi(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _notes = env
    path = _write_selection(tmp_path / "selection.yaml", [])
    assert _dispatch(str(path), "--work-dir", str(repo), "--body-wi", "missing.md") == 2
    result = capsys.readouterr()
    assert "`--body-wi`に選定結果に無いWIがある: missing.md" in result.err
    assert result.out == ""


def test_reports_uncovered_broad_and_invalid_exclusion(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    _awi(notes, "a.md", "`src/model.py`と`docs/development/design.md`を変える。")
    _awi(notes, "b.md", "`src/model.py`を変える。")
    _awi(notes, "c.md", "`src/model.py`を変える。`README.md`は変更しない。")
    decisions: list[dict[str, typing.Any]] = [
        {"awi": "a.md", "lane": "lane-01", "write_files": ["src/model.py"]},
        {"awi": "b.md", "lane": "lane-01", "write_files": ["src/"]},
        {"awi": "c.md", "lane": "lane-02", "write_files": ["src/model.py"], "excluded_paths": ["README.md", "LICENSE"]},
    ]

    assert _run(tmp_path, repo, decisions) == 1

    err = capsys.readouterr().err
    assert "b.md: 広すぎる範囲: src/" in err
    assert "c.md: 書き込まない反映先の不正: LICENSE" in err
    assert "c.md: 書き込まない反映先の不正: README.md" not in err
    assert "次の操作: " in err


def test_reads_current_field_names_like_legacy_ones(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    _awi(notes, "a.md", "`src/model.py`と`docs/development/design.md`を変える。")
    _awi(notes, "c.md", "`src/model.py`を変える。`README.md`は変更しない。")
    _awi(notes, "d.md", "`docs/development/design.md`を変える。")
    decisions = [
        {"WI": "a.md", "レーン": "lane-01", "書込対象": ["src/model.py"]},
        {"WI": "c.md", "レーン": "lane-02", "書込対象": ["src/model.py"], "書き込まない反映先": ["LICENSE"]},
        {"WI": "d.md", "レーン": "なし", "書込対象": []},
    ]

    assert _run(tmp_path, repo, decisions) == 1

    err = capsys.readouterr().err
    assert "c.md: 書き込まない反映先の不正: LICENSE" in err
    assert "d.md" not in err


def test_accepts_covered_selection_and_skips_out_of_scope_decisions(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    reflected = (
        "`src/model.py:12-20`と新設の`src/new_module.py`、範囲`src/`を変える。"
        "`atk wi add`、`/abs/path.py`、`~/x.md`、`$ROOT/a.py`、`<file>`、`*.py`、`https://example.com/a/b`、`missing/dir/x.py`、`model.py`は反映先ではない。"
    )
    _awi(notes, "a.md", reflected)
    _awi(notes, "b.md", "`docs/development/design.md`を変える。")
    (notes / "processing" / "u.md").write_text("---\ntype: uwi\n---\n\n## 質問\n\nどちらか？\n", encoding="utf-8")
    decisions: list[dict[str, typing.Any]] = [
        {"awi": "a.md", "lane": "lane-01", "write_files": ["src/"]},
        {"awi": "b.md", "lane": "なし", "write_files": []},
        {"awi": "u.md", "lane": "lane-01", "write_files": ["src/"]},
    ]

    assert _run(tmp_path, repo, decisions) == 0
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("legacy", [False, True])
def test_legacy_write_scope_reasons_are_dropped(
    env: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], legacy: bool
) -> None:
    repo, notes = env
    _awi(notes, "a.md", "`README.md`を変える。")
    keys = ("awi", "lane", "write_files") if legacy else ("WI", "レーン", "書込対象")
    item = {keys[0]: "a.md", keys[1]: "lane-01", keys[2]: ["README.md", "src/"]}
    path = _write_selection(tmp_path / "selection.yaml", [item])
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    items = data["decisions" if legacy else "選定"]
    # 旧版では必須パスと記録の不一致（余分な記録と空の理由）で拒否された記録を置く。
    items[0]["書込範囲の理由"] = [{"パス": "README.md", "理由": " "}, {"パス": "README.md", "理由": "重複"}]
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    assert _dispatch(str(path), "--work-dir", str(repo)) == 0
    assert "書込範囲の理由" not in capsys.readouterr().err
    assert _dispatch(str(path), "--mark-integrated", "lane-01", "--output", str(path), "--work-dir", str(repo)) == 0
    assert "書込範囲の理由" not in path.read_text(encoding="utf-8")
    addition = tmp_path / "extend.yaml"
    addition.write_text(
        yaml.safe_dump(
            {"選定": [{"WI": "a.md", "書込対象": ["README.md"], "書込範囲の理由": [{"パス": "README.md", "理由": "x"}]}]},
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    before = path.read_bytes()
    assert _dispatch(str(path), "--work-dir", str(repo), "--extend-write-targets", str(addition), "--output", str(path)) == 2
    assert path.read_bytes() == before


def test_public_write_target_covers_reflection_and_can_be_shared_across_lanes(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """公開工程所有の同じpathは反映先を覆うが、別レーンの書込競合には加えない。"""
    repo, notes = env
    _awi(notes, "a.md", "`README.md`と`docs/development/design.md`を変える。")
    _awi(notes, "b.md", "`README.md`と`src/model.py`を変える。")
    decisions: list[dict[str, typing.Any]] = [
        {
            "WI": "a.md",
            "レーン": "lane-01",
            "書込対象": ["docs/development/design.md"],
            "公開工程の書込対象": ["README.md"],
        },
        {
            "WI": "b.md",
            "レーン": "lane-02",
            "書込対象": ["src/model.py"],
            "公開工程の書込対象": ["README.md"],
        },
    ]
    costs = [{"レーン": lane, "根拠": "同一レーン案と分割案を比較した"} for lane in ("lane-01", "lane-02")]
    (repo / "AGENTS.md").write_text("# 規範\n\n## 公開工程\n", encoding="utf-8")
    for item in decisions:
        item["公開工程の規範根拠"] = [{"パス": "README.md", "規範ファイル": "AGENTS.md", "節": "公開工程"}]
    selection = _write_selection(tmp_path / "selection.yaml", decisions, costs)

    assert check_selection.main(["--work-dir", str(repo), str(selection)]) == 0, capsys.readouterr().err


@pytest.mark.parametrize(
    "public_value,expected",
    [
        ("README.md", "`公開工程の書込対象`が文字列の列ではない"),
        (["README.md"], "区分間の重複: README.md"),
    ],
)
def test_rejects_invalid_or_overlapping_public_write_target(
    tmp_path: pathlib.Path,
    env: tuple[pathlib.Path, pathlib.Path],
    capsys: pytest.CaptureFixture[str],
    public_value: object,
    expected: str,
) -> None:
    repo, notes = env
    _awi(notes, "a.md", "`README.md`を変える。")
    decisions = [
        {
            "WI": "a.md",
            "レーン": "lane-01",
            "書込対象": ["README.md"],
            "公開工程の書込対象": public_value,
        }
    ]

    expected_exit = 2 if not isinstance(public_value, list) else 1
    assert _run(tmp_path, repo, decisions) == expected_exit
    stderr = capsys.readouterr().err
    assert expected in stderr
    if isinstance(public_value, list):
        assert "区分間で重複するパスは、所有する1区分だけへ残す" in stderr


def test_rejects_public_write_target_without_repository_rule_section_rationale(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    _awi(notes, "a.md", "`README.md`を変える。")
    decisions = [
        {"WI": "a.md", "レーン": "lane-01", "書込対象": [], "公開工程の書込対象": ["README.md"], "公開工程の規範根拠": []}
    ]

    assert _run(tmp_path, repo, decisions) == 1
    stderr = capsys.readouterr().err
    assert "`公開工程の書込対象`の根拠不足" in stderr
    assert "`公開工程の規範根拠`" in stderr


@pytest.mark.parametrize(
    ("first_resume", "second_resume"),
    [
        (
            "{working} の実装から再開する",
            "{working} のレビューから再開する",
        ),
        (
            "反映後の観測だけが残る（再開記録: AWI本文、計画: private-notes/plans/2026/10/05-1200_example.md）",
            "反映後の観測だけが残る（再開記録: AWI本文、計画: private-notes/plans/2026/10/05-1200_example.md）",
        ),
        (
            "{working} の実装から再開する",
            "反映後の観測だけが残る（再開記録: AWI本文、計画: private-notes/plans/2026/10/05-1200_example.md）",
        ),
    ],
)
def test_rejects_same_resume_plan_in_different_lanes(
    tmp_path: pathlib.Path,
    env: tuple[pathlib.Path, pathlib.Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    first_resume: str,
    second_resume: str,
) -> None:
    repo, notes = env
    names = ("20261005-120000-001.md", "20261005-120000-002.md")
    for name in names:
        _awi(notes, name, "反映先のパスを持たない説明。")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    working = locations.legacy_plans_root() / "05-1200_example.md"
    saved = notes / "plans" / "2026" / "10" / working.name
    body = plan_fixture.wi_list_plan(repo=repo, related_wi=tuple((name, "") for name in names))
    for plan in (working, saved):
        plan.parent.mkdir(parents=True)
        plan.write_text(body, encoding="utf-8")
    working.with_suffix(".created.json").write_text('{"date":"2026-10-05"}\n', encoding="utf-8")
    decisions = [
        {"WI": names[0], "レーン": "lane-01", "書込対象": [], "再開位置": first_resume.format(working=working)},
        {"WI": names[1], "レーン": "lane-02", "書込対象": [], "再開位置": second_resume.format(working=working)},
    ]

    assert _run(tmp_path, repo, decisions) == 1
    error = capsys.readouterr().err
    assert "同じ再開計画を別レーンへ割り当てている" in error
    assert f"{names[0]}（lane-01）と{names[1]}（lane-02）" in error


@pytest.mark.parametrize(
    ("first_resume", "second_resume"),
    [
        ("/home/aki/.claude/plans/05-1200_example.md の実装", "/home/aki/.claude/plans/05-1200_example.md のレビュー"),
        ("なし", "なし"),
        ("反映後の観測だけが残る（再開記録: AWI本文、計画: 計画なし）", "なし"),
        ("/home/aki/.claude/plans/05-1200_a.md の実装", "/home/aki/.claude/plans/05-1201_b.md の実装"),
    ],
)
def test_accepts_resume_plan_boundaries(
    tmp_path: pathlib.Path,
    env: tuple[pathlib.Path, pathlib.Path],
    capsys: pytest.CaptureFixture[str],
    first_resume: str,
    second_resume: str,
) -> None:
    repo, notes = env
    for name in ("a.md", "b.md"):
        _awi(notes, name, "反映先のパスを持たない説明。")
    same_plan = first_resume.endswith(" の実装") and second_resume.endswith(" のレビュー")
    decisions: list[dict[str, typing.Any]] = [
        {"WI": "a.md", "レーン": "lane-01", "書込対象": [], "再開位置": first_resume},
        {"WI": "b.md", "レーン": "lane-01" if same_plan else "lane-02", "書込対象": [], "再開位置": second_resume},
    ]

    assert _run(tmp_path, repo, decisions) == 0, capsys.readouterr().err


def test_uwi_paths_in_answer_and_materials_require_classification(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """UWIの判断材料と回答から抽出し、参照先の非書込列挙を求めない。"""
    repo, notes = env
    body = (
        "---\ntype: uwi\nsource: process-wi\n---\n\n## 質問\n\nこの対応で問題無いか？\n\n"
        "## 判断材料\n\n`docs/development/design.md`の記述に従って対応した。\n\n"
        "## 回答\n\n<!-- ユーザーはこの行以降に回答を追記する -->\n`src/model.py`の判定も直して。\n"
    )
    (notes / "processing" / "u.md").write_text(body, encoding="utf-8")

    assert check_selection.reflected_paths(body, repo) == {"src/model.py", "docs/development/design.md"}
    assert _run(tmp_path, repo, [{"WI": "u.md", "レーン": "lane-01", "書込対象": ["src/model.py"]}]) == 0
    assert not capsys.readouterr().err


def test_detects_observed_selection_defects(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    _awi(
        notes,
        "statusline.md",
        "`rust/claude-statusline/src/agents_server.rs`、`agent-toolkit/agent_toolkit/_agents_server/status_file.py`、"
        "`docs/development/design.md`を変える。",
    )
    _awi(notes, "update.md", "`bin/update-dotfiles`、`bin/update-dotfiles.cmd`、`scripts/update_dotfiles.py`を変える。")
    decisions = [
        {"awi": "statusline.md", "lane": "lane-01", "write_files": ["rust/claude-statusline/"]},
        {"awi": "update.md", "lane": "lane-02", "write_files": ["bin/update-dotfiles", "pytools/"]},
    ]

    assert _run(tmp_path, repo, decisions) == 1

    err = capsys.readouterr().err
    assert "statusline.md: 広すぎる範囲: rust/claude-statusline/" in err


def test_reports_missing_body_as_violation(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _notes = env

    assert _run(tmp_path, repo, [{"awi": "absent.md", "lane": "lane-01", "write_files": []}]) == 1
    assert "absent.md: 本文を特定できない" in capsys.readouterr().err


@pytest.mark.parametrize(
    "model",
    ["claude:opus[1m]/medium", "opencode:local/Qwen/Qwen3.8-27B@thinking", "opencode:local/Qwen/Qwen3.8-27B/high@medium"],
)
def test_selection_values_with_yaml_syntax_characters_round_trip(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str], model: str
) -> None:
    repo, notes = env
    _awi(notes, "a.md", "`src/model.py`を変える。")
    selection = tmp_path / "selection.yaml"
    selection.write_text(
        "選定:\n"
        "- WI: 'a.md'\n"
        "  レーン: 'lane-01'\n"
        "  鮮度: {status: current, later_commit_count: 0}\n"
        "  書込対象: ['src/model.py']\n"
        f"  担当モデル: {{実装担当: '{model}'}}\n"
        "  プロジェクト規範の指定: '観点群: 実装漏れと横展開 # 見出し, [括弧] {波括弧} と ''引用符'' の値'\n"
        "レーンの所要時間:\n"
        "- レーン: 'lane-01'\n"
        "  実装秒数: 600\n"
        "  統合秒数: 60\n"
        "  補正前の実装秒数: 600\n"
        "  補正前の統合秒数: 60\n"
        "  根拠: '同一レーン案: 3000秒\n"
        "\n"
        "    分割案: 2000秒'\n"
        "続行できない理由:\n"
        "- 'なし'\n"
        "見込みの補正: {係数: 1, 参照した記録: [], 除外した記録: []}\n"
        "初回配分:\n  候補WI: [a.md]\n  レーン割当: {a.md: lane-01}\n"
        "  不可分成分:\n  - WI: [a.md]\n    結合条件: []\n",
        encoding="utf-8",
    )

    assert _dispatch("--work-dir", str(repo), str(selection)) == 0, capsys.readouterr().err
    loaded = check_selection.load_selection(selection)
    decision = typing.cast(list[dict[str, object]], loaded["選定"])[0]
    assert decision["担当モデル"] == {"実装担当": model}
    assert decision["プロジェクト規範の指定"] == "観点群: 実装漏れと横展開 # 見出し, [括弧] {波括弧} と '引用符' の値"
    assert typing.cast(list[dict[str, object]], loaded["レーンの所要時間"])[0]["根拠"] == "同一レーン案: 3000秒\n分割案: 2000秒"


__all__ = ["fixture_env"]


def test_compact_selection_keeps_candidate_scope_and_dependency_order(
    tmp_path: pathlib.Path,
    env: tuple[pathlib.Path, pathlib.Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, notes = env
    prior, follower, ready = (f"20261129-00000{i}-001.md" for i in range(1, 4))
    _awi(notes, prior, "先行")
    _awi(notes, follower, "後続", dependencies=[prior])
    _awi(notes, ready, "独立")
    judgment, saved = (tmp_path / name for name in ("judgment.yaml", "selection.yaml"))

    def write(names: list[str]) -> None:
        judgment.write_text(
            yaml.safe_dump({"選定": [{"WI": name, "レーン": "lane-01", "書込対象": []} for name in names]}),
            encoding="utf-8",
        )

    argv = (str(judgment), "--generate", "--output", str(saved), "--work-dir", str(repo))
    write([prior, follower])
    assert _dispatch(*argv) != 0
    assert ready in capsys.readouterr().err and not saved.exists()
    write([follower, prior, ready])
    assert _dispatch(*argv) != 0
    assert "先行WIより後ろ" in capsys.readouterr().err
    write([prior, follower, ready])
    assert _dispatch(*argv) == 0
    assert "N=3、上限B=1" in capsys.readouterr().out
    result = yaml.safe_load(saved.read_text(encoding="utf-8"))
    assert set(result) == {"選定", "レーン順序"}
    assert [item["WI"] for item in result["選定"]] == [prior, follower, ready]
    assert all("実装秒数" not in row and "統合秒数" not in row for row in result["レーン順序"])
    assert _dispatch(str(saved), "--require-integrated") != 0
    assert _dispatch(str(saved), "--mark-integrated", "lane-01", "--output", str(saved), "--work-dir", str(repo)) == 0
    assert _dispatch(str(saved), "--require-integrated") == 0
    capsys.readouterr()
    assert _dispatch(str(saved), "--reopen-wi", ready, "--output", str(saved), "--work-dir", str(repo)) == 0
    assert "N=3、上限B=1" in capsys.readouterr().out
    assert _dispatch(str(saved), "--require-integrated") != 0


def test_compact_counts_a_follower_with_prerequisites_on_two_active_lanes() -> None:
    names = [f"20261129-040000-{sequence:03}.md" for sequence in range(1, 13)]
    prior_a, prior_b, follower = names[:3]
    facts = [
        {"filename": name, "prerequisites": [prior_a, prior_b] if name == follower else [], "staleness": "ok"} for name in names
    ]
    existing: dict[str, object] = {
        "選定": [{"WI": prior_a, "レーン": "lane-01"}, {"WI": prior_b, "レーン": "lane-02"}],
        "レーン順序": [{"レーン": "lane-01"}, {"レーン": "lane-02"}],
    }
    judgments: dict[str, object] = {"選定": [{"WI": wi, "レーン": "lane-01"} for wi in names[3:]]}
    compact, count = selection_compact.compact_selection(judgments, facts, existing)
    assert count == 12 and selection_contract.lane_bound(count) == 2
    assert compact["未割当"] == {follower: [prior_a, prior_b]}
    with pytest.raises(ValueError, match="同じレーンの後ろ"):
        selection_compact.compact_selection(
            {"選定": [*typing.cast(list, judgments["選定"]), {"WI": follower, "レーン": "lane-01"}]}, facts, existing
        )


def test_scoped_addition_does_not_count_existing_lanes_as_new() -> None:
    first, second, follower = (f"20261129-040000-{sequence:03}.md" for sequence in range(1, 4))
    existing: dict[str, object] = {
        "選定": [{"WI": first, "レーン": "lane-01"}, {"WI": second, "レーン": "lane-02"}],
        "レーン順序": [{"レーン": "lane-01"}, {"レーン": "lane-02"}],
    }
    facts = [
        {"filename": follower, "prerequisites": [first], "staleness": "ok"},
        {"filename": first, "prerequisites": [], "staleness": "ok"},
    ]
    addition, count = selection_compact.compact_selection(
        {"選定": [{"WI": follower, "レーン": "lane-01"}]}, facts, existing, {follower}
    )
    assert count == 3 and addition["レーン順序"] == [{"レーン": "lane-01"}]
    facts[0]["prerequisites"] = []
    with pytest.raises(ValueError, match="レーン数が上限を超える"):
        selection_compact.compact_selection({"選定": [{"WI": follower, "レーン": "lane-03"}]}, facts, existing, {follower})


def _many_lane_selection(unfinished: int, lanes: list[str]) -> dict[str, object]:
    items = [{"WI": f"20261201-150000-{number:03}.md", "レーン": lanes[number % len(lanes)]} for number in range(unfinished)]
    return {"選定": items, "レーン順序": [{"レーン": lane} for lane in lanes]}


def _two_additions() -> tuple[list[str], list[dict[str, typing.Any]]]:
    names = [f"20261201-160000-{number:03}.md" for number in range(1, 3)]
    return names, [{"filename": name, "prerequisites": [], "staleness": "ok"} for name in names]


@pytest.mark.parametrize(
    ("unfinished", "integrated", "target", "expected_count"),
    [
        (75, False, "lane-03", 77),
        (75, True, "lane-01", 77),
        (85, False, "lane-09", 87),
    ],
)
def test_addition_bound_counts_unfinished_and_added_wis(
    unfinished: int, integrated: bool, target: str, expected_count: int
) -> None:
    lanes = [f"lane-{number:02}" for number in range(1, 9)]
    if integrated:
        existing = _many_lane_selection(unfinished, lanes[1:])
        typing.cast(list, existing["選定"]).append(
            {"WI": "20261201-140000-001.md", "レーン": "lane-01", "統合状態": "統合済み"}
        )
        typing.cast(list, existing["レーン順序"]).insert(0, {"レーン": "lane-01", "統合状態": "統合済み"})
    else:
        existing = _many_lane_selection(unfinished, lanes)
    names, facts = _two_additions()
    _, count = selection_compact.compact_selection(
        {"選定": [{"WI": name, "レーン": target} for name in names]}, facts, existing, set(names)
    )
    assert count == expected_count and selection_contract.lane_bound(count) == (count + 9) // 10


def test_addition_rejects_new_lane_beyond_bound_after_addition() -> None:
    existing = _many_lane_selection(75, [f"lane-{number:02}" for number in range(1, 9)])
    names, facts = _two_additions()
    with pytest.raises(ValueError, match="N=77、上限B=8、実レーン数=9: レーン数が上限を超える"):
        selection_compact.compact_selection(
            {"選定": [{"WI": name, "レーン": "lane-09"} for name in names]}, facts, existing, set(names)
        )


def test_addition_merges_into_integrated_lane_beyond_bound() -> None:
    integrated, unfinished, follower = (f"20261201-161000-{number:03}.md" for number in range(1, 4))
    existing: dict[str, object] = {
        "選定": [{"WI": integrated, "レーン": "lane-01", "統合状態": "統合済み"}, {"WI": unfinished, "レーン": "lane-02"}],
        "レーン順序": [{"レーン": "lane-01", "統合状態": "統合済み"}, {"レーン": "lane-02"}],
    }
    facts = [{"filename": follower, "prerequisites": [], "staleness": "ok"}]
    _, count = selection_compact.compact_selection(
        {"選定": [{"WI": follower, "レーン": "lane-01"}]}, facts, existing, {follower}
    )
    assert count == 2 and selection_contract.lane_bound(count) == 1


def test_generation_keeps_the_existing_repository_snapshot_until_addition(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    prior, follower, new = (f"20261129-041000-{sequence:03}.md" for sequence in range(1, 4))
    _awi(notes, prior, "先行")
    _awi(notes, follower, "先行の公開後に着手する。", dependencies=[prior])
    candidate = tmp_path / "candidates.jsonl"
    candidate.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in selection_snapshot(notes, repo).candidate_records()),
        encoding="utf-8",
    )
    _awi(notes, new, "候補取得後の新着")
    judgment = tmp_path / "judgment.yaml"
    judgment.write_text(
        yaml.safe_dump(
            {"選定": [{"WI": prior, "レーン": "lane-01", "書込対象": []}], "公開待ち": {follower: [prior]}},
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    saved = tmp_path / "selection.yaml"
    args = (str(judgment), "--generate", "--output", str(saved), "--work-dir", str(repo))
    assert _dispatch(*args, "--candidate-file", str(candidate)) == 0
    assert "N=1、上限B=1" in capsys.readouterr().out
    data = yaml.safe_load(saved.read_text(encoding="utf-8"))
    assert data["公開待ち"] == {follower: [prior]}
    assert [row["WI"] for row in data["選定"]] == [prior]
    assert _dispatch(*args) != 0
    assert new in capsys.readouterr().err
    assert yaml.safe_load(saved.read_text(encoding="utf-8")) == data


def test_transfer_keeps_unfinished_prerequisite_with_its_follower(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    prior, follower, other = (f"20261129-042000-{number:03}.md" for number in range(1, 4))
    _awi(notes, prior, "先行", state="inbox")
    _awi(notes, follower, "後続", state="inbox", dependencies=[prior])
    _awi(notes, other, "独立", state="inbox")
    rows = [
        {"WI": name, "レーン": lane, "書込対象": [], "鮮度": {"status": "current"}, "詳細化要否": "詳細化あり"}
        for name, lane in [(prior, "lane-01"), (follower, "lane-01"), (other, "lane-02")]
    ]
    selection = {"選定": rows, "レーン順序": [{"レーン": "lane-01"}, {"レーン": "lane-02"}], "追加WI": [prior, follower]}
    saved = tmp_path / "selection.yaml"
    saved.write_text(yaml.safe_dump(selection, allow_unicode=True), encoding="utf-8")
    original = saved.read_bytes()
    args = (str(saved), "--output", str(saved), "--work-dir", str(repo), "--to-lane", "lane-02", "--transfer-wi")
    for name in (prior, follower):
        assert _dispatch(*args, name) != 0
        assert "同じレーンの後ろ" in capsys.readouterr().err
        assert saved.read_bytes() == original
    _awi(notes, prior, "先行", state="adopted")
    (notes / "inbox" / prior).unlink()
    rows[0]["統合状態"] = "統合済み"
    saved.write_text(yaml.safe_dump(selection, allow_unicode=True), encoding="utf-8")
    assert _dispatch(*args, follower) == 0, capsys.readouterr().err
