import io
import json
import pathlib
import sys
import typing

import check_selection
import pytest
import selection_compact
import yaml
from agent_toolkit._atk.wi.listing import selection_snapshot
from agent_toolkit._plan import locations
from agent_toolkit._plan.selection import lane_bound
from agent_toolkit._testing import plan_fixture
from agent_toolkit._testing.selection_check_support import _awi, _dispatch, _run, _write_selection
from agent_toolkit._testing.selection_check_support import fixture_env as fixture_env


def test_public_check_limits_body_scope(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    _awi(notes, "new.md", "`src/model.py`を変更する。")
    decisions: list[dict[str, typing.Any]] = [
        {"WI": "old.md", "レーン": "lane-01"},
        {"WI": "new.md", "レーン": "lane-01"},
        {"WI": "second.md", "レーン": "lane-01"},
        {"WI": "none.md", "レーン": "なし"},
    ]
    path = _write_selection(tmp_path / "selection.yaml", decisions)
    args = (str(path), "--work-dir", str(repo))
    scope = ("--body-wi", "new.md", "--body-wi", "second.md", "--body-wi", "new.md", "--body-wi", "none.md")
    assert _dispatch(*args, *scope) == 1
    result = capsys.readouterr()
    assert "second.md: 本文を特定できない" in result.err
    assert "old.md:" not in result.err
    _awi(notes, "second.md", "`README.md`を変更する。")
    assert _dispatch(*args, *scope) == 0
    result = capsys.readouterr()
    assert result.err == ""
    assert '本文検査対象: ["new.md", "second.md"]' in result.out
    assert _dispatch(*args) == 1
    assert "old.md: 本文を特定できない" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("violation", "expected", "code"),
    [
        ("resume", "同じ再開計画を別レーン", 1),
        ("stage", "後段に先行レーンがない", 1),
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
    old: dict[str, typing.Any] = {"WI": "old.md", "レーン": "lane-01"}
    other: dict[str, typing.Any] = {"WI": "other.md", "レーン": "lane-02"}
    new = {"WI": "new.md", "レーン": "lane-03"}
    costs: list[dict[str, typing.Any]] = [{"レーン": f"lane-0{number}"} for number in range(1, 4)]
    if violation == "resume":
        old["再開位置"] = other["再開位置"] = "/plans/shared.md"
    elif violation == "stage":
        costs[0]["段階"] = 2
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


def test_public_check_rejects_unknown_body_wi(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _notes = env
    path = _write_selection(tmp_path / "selection.yaml", [])
    assert _dispatch(str(path), "--work-dir", str(repo), "--body-wi", "missing.md") == 2
    result = capsys.readouterr()
    assert "`--body-wi`に選定結果に無いWIがある: missing.md" in result.err
    assert result.out == ""


@pytest.mark.parametrize("legacy", [False, True])
def test_legacy_deprecated_fields_are_dropped(
    env: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], legacy: bool
) -> None:
    repo, notes = env
    _awi(notes, "a.md", "`README.md`を変える。")
    keys = ("awi", "lane", "write_files") if legacy else ("WI", "レーン", "書込対象")
    item = {keys[0]: "a.md", keys[1]: "lane-01", keys[2]: ["README.md", "src/"]}
    path = _write_selection(tmp_path / "selection.yaml", [item])
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    items = data["decisions" if legacy else "選定"]
    items[0]["書込範囲の理由"] = [{"パス": "README.md", "理由": " "}, {"パス": "README.md", "理由": "重複"}]
    items[0]["公開工程の書込対象"] = ["README.md"]
    items[0]["公開工程の規範根拠"] = []
    items[0]["プロジェクト規範の指定"] = "旧規範"
    data["レーン間の重なり"] = [{"レーン1": "lane-01", "レーン2": "lane-02", "共通パス": "README.md"}]
    data["初回配分"]["不可分成分"][0] = {
        "WI": ["a.md"],
        "結合条件": [
            {"WI1": "a.md", "WI2": "a.md", "種別": "書込重複", "根拠": {"定義1": ["f"], "定義2": ["f"], "段階比較": "同段階"}}
        ],
    }
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    assert _dispatch(str(path), "--work-dir", str(repo)) == 0
    assert capsys.readouterr().err == ""
    assert _dispatch(str(path), "--mark-integrated", "lane-01", "--output", str(path), "--work-dir", str(repo)) == 0
    saved = path.read_text(encoding="utf-8")
    for obsolete in (
        "書込対象",
        "書込範囲の理由",
        "公開工程の書込対象",
        "公開工程の規範根拠",
        "プロジェクト規範の指定",
        "レーン間の重なり",
        "書込重複",
    ):
        assert obsolete not in saved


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
        {"WI": names[0], "レーン": "lane-01", "再開位置": first_resume.format(working=working)},
        {"WI": names[1], "レーン": "lane-02", "再開位置": second_resume.format(working=working)},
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
        {"WI": "a.md", "レーン": "lane-01", "再開位置": first_resume},
        {"WI": "b.md", "レーン": "lane-01" if same_plan else "lane-02", "再開位置": second_resume},
    ]

    assert _run(tmp_path, repo, decisions) == 0, capsys.readouterr().err


def test_reports_missing_body_as_violation(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _notes = env

    assert _run(tmp_path, repo, [{"awi": "absent.md", "lane": "lane-01"}]) == 1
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
        f"  担当モデル: {{実装担当: '{model}'}}\n"
        "  再開位置: '観点群: 実装漏れと横展開 # 見出し, [括弧] {波括弧} と ''引用符'' の値'\n"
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
    assert decision["再開位置"] == "観点群: 実装漏れと横展開 # 見出し, [括弧] {波括弧} と '引用符' の値"
    assert typing.cast(list[dict[str, object]], loaded["レーンの所要時間"])[0]["根拠"] == "同一レーン案: 3000秒\n分割案: 2000秒"


__all__ = ["fixture_env"]


@pytest.mark.parametrize(
    ("record", "position", "valid"),
    [
        ("needs-verify", None, False),
        ("needs-verify", "なし", False),
        ("needs-verify", "反映後の観測だけが残る", False),
        ("needs-verify", "反映後の観測だけが残る（再開記録: AWI本文、計画: plans/2026/12/02-1200_other.md）", False),
        ("needs-verify", "反映後の観測だけが残る（再開記録: AWI本文の最後の節、計画: 計画なし）", True),
        ("reimplement", None, True),
        ("missing", "反映後の観測だけが残る（再開記録: AWI本文、計画: 計画なし）", False),
        ("plan", "反映後の観測だけが残る（再開記録: AWI本文、計画: plans/2026/12/02-1200_right.md）", True),
    ],
)
def test_generate_checks_latest_observation_record_before_saving(env, tmp_path, capsys, record, position, valid):
    repo, notes = env
    name = "20261202-120000-001.md"
    _awi(notes, name, "`README.md`を変更する。")
    body = notes / "processing" / name
    history = "\n## 反映後の観測の再開記録\n\n- 再開区分: 反映後の観測だけが残る\n- 計画: "
    if record != "missing":
        text = body.read_text(encoding="utf-8")
        plan = "plans/2026/12/02-1200_right.md" if record == "plan" else "計画なし"
        text += history + plan + "\n"
        if record == "reimplement":
            text += "\n## 反映後の観測の再開記録\n\n- 再開区分: 再実装へ戻す\n- 計画: 計画なし\n"
        if record == "plan":
            saved_plan = notes / plan
            saved_plan.parent.mkdir(parents=True)
            saved_plan.write_text(plan_fixture.awi_plan(repo=repo, related_wi=((name, "観測"),)), encoding="utf-8")
        body.write_text(text, encoding="utf-8")
    row = {"WI": name, "レーン": "lane-01"}
    if position is not None:
        row["再開位置"] = position
    judgment, saved = tmp_path / "judgment.yaml", tmp_path / "result.yaml"
    judgment.write_text(yaml.safe_dump({"選定": [row]}), encoding="utf-8")

    code = _dispatch(str(judgment), "--generate", "--output", str(saved), "--work-dir", str(repo))
    report = capsys.readouterr()
    assert code == (0 if valid else 1), report.err
    assert saved.exists() == valid
    if not valid:
        assert name in report.err and "再開位置" in report.err and "次の操作" in report.err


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
            yaml.safe_dump({"選定": [{"WI": name, "レーン": "lane-01"} for name in names]}),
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
    assert set(result) == {"選定", "レーン順序", "レーン上限の候補数"}
    assert result["レーン上限の候補数"] == 3
    assert [item["WI"] for item in result["選定"]] == [prior, follower, ready]
    assert all("実装秒数" not in row and "統合秒数" not in row for row in result["レーン順序"])
    assert _dispatch(str(saved), "--require-integrated") != 0
    assert _dispatch(str(saved), "--mark-integrated", "lane-01", "--output", str(saved), "--work-dir", str(repo)) == 0
    assert _dispatch(str(saved), "--require-integrated") == 0
    capsys.readouterr()
    assert _dispatch(str(saved), "--reopen-wi", ready, "--output", str(saved), "--work-dir", str(repo)) == 0
    assert "N=1、上限B=1" in capsys.readouterr().out
    assert yaml.safe_load(saved.read_bytes())["レーン上限の候補数"] == 1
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
    assert count == 12 and lane_bound(count) == 2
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


@pytest.fixture(name="many_cpus")
def _many_cpus(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_toolkit._plan.selection.os.cpu_count", lambda: 32)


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
@pytest.mark.usefixtures("many_cpus")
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
    assert count == expected_count and lane_bound(count) == (count + 9) // 10


@pytest.mark.usefixtures("many_cpus")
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
    facts = [
        {"filename": integrated, "prerequisites": [], "staleness": "ok"},
        {"filename": follower, "prerequisites": [integrated], "staleness": "ok"},
    ]
    _, count = selection_compact.compact_selection(
        {"選定": [{"WI": follower, "レーン": "lane-01"}]}, facts, existing, {integrated, follower}
    )
    assert count == 2 and lane_bound(count) == 1


@pytest.mark.parametrize(
    ("prerequisite", "destination", "valid"),
    [(None, "lane-01", True), ("pending.md", "lane-02", False), ("observation.md", "lane-01", False)],
)
def test_addition_keeps_explicit_pending_and_observation_in_existing_lane(
    prerequisite: str | None, destination: str, valid: bool
) -> None:
    existing: dict[str, object] = {
        "選定": [
            {"WI": "completed.md", "レーン": "lane-01"},
            {"WI": "pending.md", "レーン": "lane-01", "統合状態": "未統合"},
            {"WI": "observation.md", "レーン": "lane-01", "公開後の観測担当": "統括"},
        ],
        "レーン順序": [{"レーン": "lane-01", "統合状態": "統合済み"}],
    }
    candidates: list[dict[str, typing.Any]] = [
        {"filename": name, "prerequisites": [], "staleness": "ok"} for name in ("completed.md", "pending.md", "observation.md")
    ]
    candidates.append({"filename": "new.md", "prerequisites": [prerequisite] if prerequisite else [], "staleness": "ok"})
    judgments = {"選定": [{"WI": "new.md", "レーン": destination}]}
    if not valid:
        with pytest.raises(ValueError, match="未完の先行WI"):
            selection_compact.compact_selection(judgments, candidates, existing)
        return
    generated, count = selection_compact.compact_selection(judgments, candidates, existing)
    assert [row["WI"] for row in typing.cast(list[dict[str, object]], generated["選定"])] == ["new.md"]
    assert count == 2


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
            {"選定": [{"WI": prior, "レーン": "lane-01"}], "公開待ち": {follower: [prior]}},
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


@pytest.mark.parametrize("invalid", ["repo", "branch", "prerequisites", "mixed_warning"])
def test_compact_candidate_input_recommends_clean_selection_jsonl(
    invalid: str, tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    name = "20261129-041000-001.md"
    _awi(notes, name, "対象")
    row = dict(selection_snapshot(notes, repo).candidate_records()[0])
    if invalid == "repo":
        row["target_repo"] = "github.com/other/repo"
    elif invalid == "branch":
        row["target_branch"] = "other"
    elif invalid == "prerequisites":
        del row["prerequisites"]
    candidates = tmp_path / "candidate.jsonl"
    candidates.write_text(
        json.dumps(row, ensure_ascii=False) + ("\n警告: 入力混在\n" if invalid == "mixed_warning" else "\n"),
        encoding="utf-8",
    )
    judgment, saved = tmp_path / "judgment.yaml", tmp_path / "result.yaml"
    judgment.write_text(yaml.safe_dump({"選定": [{"WI": name, "レーン": "lane-01"}]}), encoding="utf-8")
    saved.write_text("既存の出力\n", encoding="utf-8")
    code = _dispatch(
        str(judgment), "--generate", "--candidate-file", str(candidates), "--output", str(saved), "--work-dir", str(repo)
    )
    assert code == 2
    errors = capsys.readouterr().err
    assert "--selection-candidates" in errors and "標準エラー" in errors
    assert saved.read_text(encoding="utf-8") == "既存の出力\n"


@pytest.mark.parametrize("prior_state", ["adopted", "deferred", "observation", "explicit-pending"])
def test_transfer_keeps_unfinished_prerequisite_with_its_follower(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str], prior_state: str
) -> None:
    repo, notes = env
    prior, follower, other = (f"20261129-042000-{number:03}.md" for number in range(1, 4))
    _awi(notes, prior, "先行", state="inbox")
    _awi(notes, follower, "後続", state="inbox", dependencies=[prior])
    _awi(notes, other, "独立", state="inbox")
    rows = [
        {"WI": name, "レーン": lane, "鮮度": {"status": "current"}}
        for name, lane in [(prior, "lane-01"), (follower, "lane-01"), (other, "lane-02")]
    ]
    lane_order = [{"レーン": "lane-01"}, {"レーン": "lane-02"}]
    selection = {"選定": rows, "レーン順序": lane_order, "追加WI": [prior, follower]}
    saved = tmp_path / "selection.yaml"
    saved.write_text(yaml.safe_dump(selection, allow_unicode=True), encoding="utf-8")
    original = saved.read_bytes()
    args = (str(saved), "--output", str(saved), "--work-dir", str(repo), "--to-lane", "lane-02", "--transfer-wi")
    for name in (prior, follower):
        assert _dispatch(*args, name) != 0
        assert "同じレーンの後ろ" in capsys.readouterr().err
        assert saved.read_bytes() == original
    if prior_state == "adopted":
        _awi(notes, prior, "先行", state="adopted")
        (notes / "inbox" / prior).unlink()
    if prior_state in {"adopted", "deferred"}:
        rows[0]["統合状態"] = "統合済み"
    elif prior_state == "observation":
        rows[0]["公開後の観測担当"] = "統括"
    else:
        rows[0]["統合状態"] = "未統合"
        rows[1]["統合状態"] = "未統合"
        lane_order[0]["統合状態"] = "統合済み"
    saved.write_text(yaml.safe_dump(selection, allow_unicode=True), encoding="utf-8")
    code = _dispatch(*args, follower)
    error = capsys.readouterr().err
    if prior_state in {"adopted", "deferred"}:
        assert code == 0, error
    else:
        assert code != 0 and "同じレーンの後ろ" in error


@pytest.mark.parametrize("problem", ["missing", "negative", "boolean", "string", "other", "valid"])
def test_candidate_bound_repair_preserves_existing_rows(
    problem: str, tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    prior, current, candidate = (f"20261129-041000-{index:03d}.md" for index in range(1, 4))
    for name in (prior, current):
        _awi(notes, name, "対象")
    judgment, saved, repaired = (tmp_path / filename for filename in ("initial.yaml", "saved.yaml", "repaired.yaml"))
    judgment.write_text(
        yaml.safe_dump({"選定": [{"WI": name, "レーン": "lane-01"} for name in (prior, current)]}),
        encoding="utf-8",
    )
    work_dir = ("--work-dir", str(repo))
    assert _dispatch(str(judgment), "--generate", "--output", str(saved), *work_dir) == 0
    assert (
        _dispatch(
            str(saved),
            "--mark-integrated",
            "lane-01",
            "--mark-integrated-wis",
            json.dumps([prior]),
            "--output",
            str(saved),
            *work_dir,
        )
        == 0
    )
    document = yaml.safe_load(saved.read_bytes())
    assert document["選定"][0]["統合状態"] == "統合済み"
    _awi(notes, candidate, "新着")
    if problem == "missing":
        del document["レーン上限の候補数"]
    if problem in {"negative", "boolean", "string"}:
        document["レーン上限の候補数"] = {"negative": -1, "boolean": False, "string": "2"}[problem]
    if problem == "other":
        document["レーン上限の候補数"] = -1
        document["選定"][1]["レーン"] = []
    before = yaml.safe_dump(document, allow_unicode=True).encode()
    saved.write_bytes(before)
    repaired.write_text("元の保存先\n", encoding="utf-8")
    capsys.readouterr()
    code = _dispatch(str(saved), "--repair-lane-bound", "--output", str(repaired), *work_dir)
    report = capsys.readouterr()
    assert saved.read_bytes() == before
    if problem in {"other", "valid"}:
        assert code == 2 and repaired.read_text(encoding="utf-8") == "元の保存先\n", report
        return
    assert code == 0 and "N=2、上限B=1" in report.out, report
    assert yaml.safe_load(repaired.read_bytes()) == {**document, "レーン上限の候補数": 2}
    if problem == "missing":
        expected = repaired.read_bytes()
        for value in ("詳細化あり", "詳細化なし"):
            document["選定"][0]["詳細化要否"] = value
            document["選定"][1]["計画要否"] = "計画なし"
            old = yaml.safe_dump(document, allow_unicode=True).encode()
            saved.write_bytes(old)
            capsys.readouterr()
            assert _dispatch(str(saved), "--repair-lane-bound", "--output", str(repaired), *work_dir) == 0
            assert "除いた廃止欄: 計画要否 1件、詳細化要否 1件" in capsys.readouterr().out
            assert repaired.read_bytes() == expected
            assert saved.read_bytes() == old


@pytest.mark.parametrize("dependency_format", ["current", "legacy"])
def test_candidate_bound_repair_keeps_publication_waits(
    dependency_format: str, tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    names = [f"20261129-041000-{index:03d}.md" for index in range(1, 13)]
    selected, waiting, follower = names[:10], names[10], names[11]
    for name in selected:
        _awi(notes, name, "対象")
    _awi(notes, waiting, "公開を待つ", state="inbox", dependencies=[selected[0]])
    owner = notes / "inbox" / waiting
    if dependency_format == "legacy":
        owner.write_text(
            owner.read_text(encoding="utf-8").replace(
                f"depends_on:\n- {selected[0]}\n",
                f"queue_schedule:\n  dependency:\n    kind: entries\n    filenames: [{selected[0]}]\n",
            ),
            encoding="utf-8",
        )
    _awi(notes, follower, "後続", state="inbox", dependencies=[waiting])
    judgment, saved, repaired = (tmp_path / name for name in ("initial.yaml", "saved.yaml", "repaired.yaml"))
    judgment.write_text(
        yaml.safe_dump(
            {"選定": [{"WI": name, "レーン": "lane-01"} for name in selected], "公開待ち": {waiting: [selected[0]]}}
        ),
        encoding="utf-8",
    )
    work_dir = ("--work-dir", str(repo))
    assert _dispatch(str(judgment), "--generate", "--output", str(saved), *work_dir) == 0
    generated = yaml.safe_load(saved.read_bytes())
    assert generated["レーン上限の候補数"] == 10
    damaged = {**generated, "レーン上限の候補数": -1}
    before = yaml.safe_dump(damaged, allow_unicode=True).encode()
    saved.write_bytes(before)
    assert _dispatch(str(saved), "--repair-lane-bound", "--output", str(repaired), *work_dir) == 0
    assert "N=10、上限B=1" in capsys.readouterr().out
    assert saved.read_bytes() == before
    assert yaml.safe_load(repaired.read_bytes()) == generated
    assert _dispatch(str(repaired), *work_dir) == 0

    if dependency_format == "current":
        owner.write_text(
            owner.read_text(encoding="utf-8").replace(f"- {selected[0]}\n", f"- [{selected[0]}]\n"),
            encoding="utf-8",
        )
        previous_output = repaired.read_bytes()
        assert _dispatch(str(saved), "--repair-lane-bound", "--output", str(repaired), *work_dir) == 2
        diagnostic = capsys.readouterr().err
        assert "元WIのdepends_onをファイル名のリストへ直す" in diagnostic and "次の操作:" in diagnostic
        assert saved.read_bytes() == before and repaired.read_bytes() == previous_output


@pytest.mark.parametrize("problem", ["unrelated-dependency", "unknown-wi"])
def test_candidate_bound_repair_rejects_unfounded_publication_wait(
    problem: str, tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    names = [f"20261204-050000-{index:03d}.md" for index in range(1, 12)]
    for name in names:
        _awi(notes, name, "独立した候補")
    judgment, saved, repaired = (tmp_path / name for name in ("initial.yaml", "saved.yaml", "repaired.yaml"))
    decision = {"選定": [{"WI": name, "レーン": "lane-01" if name != names[-1] else "なし"} for name in names]}
    judgment.write_text(yaml.safe_dump(decision), encoding="utf-8")
    work = ("--work-dir", str(repo))
    assert _dispatch(str(judgment), "--generate", "--output", str(saved), *work) == 0
    generated = yaml.safe_load(saved.read_bytes())
    assert generated["レーン上限の候補数"] == 11
    waiting = {names[-1] if problem == "unrelated-dependency" else "20261204-050000-012.md": [names[0]]}
    judgment.write_text(yaml.safe_dump({**decision, "公開待ち": waiting}), encoding="utf-8")
    before = yaml.safe_dump({**generated, "公開待ち": waiting, "レーン上限の候補数": -1}).encode()
    saved.write_bytes(before)
    repaired.write_bytes(b"existing\n")
    for source, action in ((judgment, "--generate"), (saved, "--repair-lane-bound")):
        assert _dispatch(str(source), action, "--output", str(repaired), *work) == 2
        assert "公開待ちには元WIの未成立の依存先だけを指定する" in capsys.readouterr().err
        assert saved.read_bytes() == before and repaired.read_bytes() == b"existing\n"


@pytest.mark.parametrize(
    ("operation", "replaced"),
    [
        ("generate", "選定結果の該当する欄"),
        ("merge", "追加入力の判断"),
        ("reopen", "保存済み選定の元WI名"),
        ("transfer", "移管対象・移管先"),
        ("repair", "private_notes"),
        ("unassigned-ready", "選定原本・worktree・WIキューを復元"),
    ],
)
def test_unresolved_target_branch_keeps_its_next_action(
    operation: str,
    replaced: str,
    tmp_path: pathlib.Path,
    env: tuple[pathlib.Path, pathlib.Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, notes = env
    # 2レーンを置ける上限B=2になるよう、11件の候補を作る。pyfltr: allow-comment
    names = [f"20261204-210000-{index:03d}.md" for index in range(1, 12)]
    first, second = names[:2]
    for name in names:
        _awi(notes, name, "対象")
    judgment, saved, output = (tmp_path / name for name in ("judgment.yaml", "selection.yaml", "output.yaml"))
    judgment.write_text(
        yaml.safe_dump({"選定": [{"WI": name, "レーン": "lane-02" if name == second else "lane-01"} for name in names]}),
        encoding="utf-8",
    )
    work_dir = ("--work-dir", str(repo))
    assert _dispatch(str(judgment), "--generate", "--output", str(saved), *work_dir) == 0
    if operation == "reopen":
        assert _dispatch(str(saved), "--mark-integrated", "lane-01", "--output", str(saved), *work_dir) == 0
    if operation == "repair":
        saved.write_text(
            yaml.safe_dump({**yaml.safe_load(saved.read_bytes()), "レーン上限の候補数": -1}, allow_unicode=True),
            encoding="utf-8",
        )
    if operation == "merge":
        monkeypatch.setattr(sys, "stdin", io.StringIO(yaml.safe_dump({"選定": [{"WI": first, "レーン": "lane-03"}]})))
    output.write_text("元の保存先\n", encoding="utf-8")
    before = saved.read_bytes()
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES",
        json.dumps(
            {
                "github.com/test/repo": {
                    "edit": "allow",
                    "path": str(repo),
                    "process_loop": True,
                    "branches": ["develop"],
                    "default_branch": "develop",
                }
            }
        ),
    )
    capsys.readouterr()
    arguments = {
        "generate": (str(judgment), "--generate"),
        "merge": (str(saved), "--merge", "-"),
        "reopen": (str(saved), "--reopen-wi", first),
        "transfer": (str(saved), "--transfer-wi", second, "--to-lane", "lane-01"),
        "repair": (str(saved), "--repair-lane-bound"),
        "unassigned-ready": (str(saved), "--unassigned-ready"),
    }[operation]
    outputs = () if operation == "unassigned-ready" else ("--output", str(output))
    code = _dispatch(*arguments, *outputs, *work_dir)
    report = capsys.readouterr()
    assert code == 2, report
    assert "登録した系統ではない" in report.err
    assert "次の操作: 登録した系統のブランチを追跡する作業ツリー" in report.err and "`--work-dir`" in report.err
    assert "--target-branch" not in report.err
    assert replaced not in report.err
    assert saved.read_bytes() == before
    assert output.read_text(encoding="utf-8") == "元の保存先\n"


def test_compact_selection_uses_the_when_idle_candidate_set(
    tmp_path: pathlib.Path, env: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    minor, normal = ("20261218-172000-001.md", "20261218-172000-002.md")
    for name in (minor, normal):
        _awi(notes, name, "選定対象", state="inbox")
    path = notes / "inbox" / minor
    path.write_text(path.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\nwhen_idle: true\n"), encoding="utf-8")
    judgment, saved = (tmp_path / name for name in ("judgment.yaml", "selection.yaml"))
    argv = (str(judgment), "--generate", "--output", str(saved), "--work-dir", str(repo))

    judgment.write_text(
        yaml.safe_dump({"選定": [{"WI": name, "レーン": "lane-01"} for name in (normal, minor)]}), encoding="utf-8"
    )
    assert _dispatch(*argv) != 0
    assert minor in capsys.readouterr().err
    judgment.write_text(yaml.safe_dump({"選定": [{"WI": normal, "レーン": "lane-01"}]}), encoding="utf-8")
    assert _dispatch(*argv) == 0
    assert "N=1、上限B=1" in capsys.readouterr().out
    assert yaml.safe_load(saved.read_bytes())["レーン上限の候補数"] == 1
