# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

import io
import json
import pathlib
import sys

import check_selection_loading
import pytest
import yaml
from agent_toolkit._atk import lane_records
from agent_toolkit._atk.wi.listing import selection_snapshot
from agent_toolkit._testing import git_repository, plan_fixture, wi_entry_files
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_selection,
    _plan_operation,
)
from agent_toolkit._testing.lane_support import _create, _invoke
from agent_toolkit._testing.selection_check_support import (
    _awi,
    _dispatch,
    _initial_allocation,
    _write_selection,
    additional_active_items,
)
from agent_toolkit._testing.selection_check_support import fixture_env as fixture_env


@pytest.mark.parametrize("compact", [False, True])
def test_lane_creation_and_mark_use_same_saved_selection_contract(env, tmp_path, monkeypatch, capsys, compact):
    repo, notes = env
    name = "20261204-045937-007.md"
    _awi(notes, name, "`README.md`を変更する。")
    git_repository.run_git(repo, "commit", "--allow-empty", "-m", "基点")
    monkeypatch.setenv(lane_records.SESSION_ENV, "selection-structure-pair")
    original = _write_selection(tmp_path / "selection.yaml", [{"WI": name, "レーン": "lane-01"}])
    if compact:
        legacy = yaml.safe_load(original.read_bytes())
        data = {
            "選定": legacy["選定"],
            "レーン順序": [{"レーン": "lane-01"}],
            "レーン上限の候補数": 1,
        }
        original.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    bad = tmp_path / "broken.yaml"
    data = yaml.safe_load(original.read_bytes())
    del data["レーン上限の候補数" if compact else "初回配分"]
    data["選定"][0]["未定義"] = "値"
    bad.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    stem = ("create", "--integration-worktree", str(repo), "--lane", "lane-01", "--selection-file")
    marked = tmp_path / "marked.yaml"
    mark = ("--work-dir", str(repo), "--mark-integrated", "lane-01", "--output", str(marked))
    code, _, error = _invoke(capsys, *stem, str(bad))
    assert code == 2 and _dispatch(str(bad), *mark) == 2
    selection_error = capsys.readouterr().err
    expected = "レーン上限の候補数" if compact else "初回配分がない"
    assert all(word in error and word in selection_error for word in ("未知の欄: 未定義", expected))
    assert not marked.exists()
    code, record, error = _invoke(capsys, *stem, str(original))
    assert code == 0 and record["ready"], error
    assert _dispatch(str(original), *mark) == 0
    assert yaml.safe_load(marked.read_bytes())["選定"][0]["統合状態"] == "統合済み"


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize(
    ("shared_plan", "split_lanes", "accepted"),
    [(True, True, False), (False, True, True), (True, False, True)],
)
def test_lane_creation_and_mark_check_resume_plan_assignment(
    env, tmp_path, monkeypatch, capsys, compact, shared_plan, split_lanes, accepted
):
    repo, notes = env
    first, second = "20261204-045937-007.md", "20261204-045937-008.md"
    for name in (first, second):
        _awi(notes, name, "試験用WI")
    git_repository.run_git(repo, "commit", "--allow-empty", "-m", "基点")
    session = "selection-resume-plan-pair"
    monkeypatch.setenv(lane_records.SESSION_ENV, session)
    lane = "lane-02" if split_lanes else "lane-01"
    costs = [{"レーン": value} for value in sorted({"lane-01", lane})]
    reference = notes / "plans" / "2026" / "12" / "first.md"
    other = reference if shared_plan else reference.with_name("second.md")
    reference.parent.mkdir(parents=True)
    names_by_plan = {reference: (first, second)} if shared_plan else {reference: (first,), other: (second,)}
    for plan, names in names_by_plan.items():
        plan.write_text(plan_fixture.wi_list_plan(repo=repo, related_wi=tuple((name, "") for name in names)), encoding="utf-8")
    portable = other.relative_to(notes).as_posix()
    observed_resume = f"反映後の観測だけが残る（再開記録: AWI本文、計画: {portable}）"
    source = _write_selection(
        tmp_path / "resume.yaml",
        [
            {"WI": first, "レーン": "lane-01", "再開位置": str(reference)},
            {"WI": second, "レーン": lane, "再開位置": observed_resume},
        ],
        costs,
    )
    if compact:
        data = {"選定": yaml.safe_load(source.read_bytes())["選定"], "レーン順序": costs, "レーン上限の候補数": 11}
        source.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    before = source.read_bytes()
    worktrees = lane_records.worktrees(repo)
    branches = git_repository.run_git(repo, "for-each-ref", "refs/heads").stdout
    code, record, error = _invoke(
        capsys, "create", "--integration-worktree", str(repo), "--lane", "lane-01", "--selection-file", str(source)
    )
    output = tmp_path / "marked.yaml"
    mark = _dispatch(str(source), "--work-dir", str(repo), "--mark-integrated", "lane-01", "--output", str(output))
    assert source.read_bytes() == before
    if accepted:
        assert code == mark == 0 and record["ready"] and output.exists(), error
    else:
        assert code == 2 and mark == 1
        expected = "同じ再開計画を別レーンへ割り当てている"
        assert expected in error and expected in capsys.readouterr().err
        assert not output.exists()
        assert not (lane_records.session_directory(session) / "lane-01.json").exists()
        assert lane_records.worktrees(repo) == worktrees
        assert git_repository.run_git(repo, "for-each-ref", "refs/heads").stdout == branches


def test_handoff_keeps_observation_out_of_lane_integration(
    env: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path
) -> None:
    repo, notes = env
    _awi(notes, "implementation.md", "`README.md`を変更する。")
    _awi(notes, "observation.md", "`README.md`を観測する。")
    source = _write_selection(
        tmp_path / "input.yaml",
        [
            {"WI": "implementation.md", "レーン": "lane-01", "書込対象": []},
            {"WI": "observation.md", "レーン": "lane-01", "書込対象": []},
        ],
        [{"レーン": "lane-01"}],
    )
    before = source.read_bytes()
    handed_off = tmp_path / "handoff.yaml"
    assert (
        _dispatch("--work-dir", str(repo), str(source), "--handoff-observation", "observation.md", "--output", str(handed_off))
        == 0
    )
    assert source.read_bytes() == before
    final = tmp_path / "final.yaml"
    assert _dispatch("--work-dir", str(repo), str(handed_off), "--mark-integrated", "lane-01", "--output", str(final)) == 0
    document = yaml.safe_load(final.read_text(encoding="utf-8"))
    first, second = document["選定"]
    assert first["統合状態"] == "統合済み"
    assert second["公開後の観測担当"] == "統括" and "統合状態" not in second
    assert document["レーンの所要時間"][0]["統合状態"] == "統合済み"


@pytest.mark.parametrize("legacy_reference", ["2026/10", "private-notes/plans/2026/10"])
def test_observation_resume_uses_recorded_saved_source(
    env: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], legacy_reference: str
) -> None:
    repo, notes = env
    old_wi, new_wi = "20261005-120000-001.md", "20261005-120000-002.md"
    filename = "05-1200_same name）.md"
    for directory, name in (("plans", old_wi), ("wi-processing-lists", new_wi)):
        _awi(notes, name, "反映後の挙動を確かめる。")
        saved = notes / directory / "2026" / "10" / filename
        saved.parent.mkdir(parents=True)
        saved.write_text(plan_fixture.wi_list_plan(repo=repo, related_wi=((name, ""),)), encoding="utf-8")
    old_resume = f"反映後の観測だけが残る（再開記録: AWI本文、計画: {legacy_reference}/{filename}）"
    new_resume = f"反映後の観測だけが残る（再開記録: AWI本文、計画: wi-processing-lists/2026/10/{filename}）"
    decisions = [
        {"WI": old_wi, "レーン": "lane-01", "書込対象": [], "再開位置": old_resume},
        {"WI": new_wi, "レーン": "lane-02", "書込対象": [], "再開位置": new_resume},
    ]
    source = tmp_path / "mixed.yaml"
    costs = [{"レーン": "lane-01"}, {"レーン": "lane-02"}]
    _write_selection(source, decisions, costs)
    assert _dispatch(str(source), "--work-dir", str(repo)) == 0, capsys.readouterr().err
    capsys.readouterr()

    decisions[0]["再開位置"] = new_resume
    _write_selection(source, decisions, costs)
    assert _dispatch(str(source), "--work-dir", str(repo)) == 1
    new_source = notes / "wi-processing-lists" / "2026" / "10" / filename
    assert f"再開位置の記録の関連WIにない: {new_source}: {old_wi}" in capsys.readouterr().err


@pytest.mark.parametrize("owner_mode", ["ambient", "automatic", "explicit"])
def test_handoff_survives_unavailable_selection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], owner_mode: str
) -> None:
    repo, selection_file, created = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selection_file, monkeypatch, repo)
    wi = "20261023-000000-001.md"
    observation = "20261023-000000-002.md"
    notes = tmp_path / "notes"
    original = wi_entry_files.entry_path(notes, wi, state="processing")
    wi_entry_files.entry_path(notes, observation, state="processing").write_bytes(original.read_bytes())
    selection = yaml.safe_load(selection_file.read_text(encoding="utf-8"))
    selection["追加WI"] = [observation]
    selection["選定"].append(dict(selection["選定"][0], WI=observation))
    selection_file.write_text(yaml.safe_dump(selection, allow_unicode=True), encoding="utf-8")
    record_path = pathlib.Path(created["record_path"])
    record = json.loads(record_path.read_text(encoding="utf-8"))
    lane_records.require_selection(record)
    lane_records.save(record_path, record)

    handoff = ("--handoff-observation", observation, "--work-dir", str(repo))
    other = tmp_path / "other.yaml"
    _plan_operation(capsys, "pick-wi-check", str(selection_file), *handoff, "--output", str(other))
    assert json.loads(record_path.read_text(encoding="utf-8"))["selection"]["lane_wis"] == [wi, observation]
    if owner_mode != "ambient":
        monkeypatch.delenv(lane_records.SESSION_ENV)
        monkeypatch.setenv("CODEX_THREAD_ID", "orchestrator-conversation-id")
    if owner_mode == "explicit":
        before = selection_file.read_bytes(), record_path.read_bytes()
        wrong_owner = ("--lane-session-id", "orchestrator-conversation-id")
        assert _dispatch(str(selection_file), *handoff, *wrong_owner, "--output", str(selection_file)) == 2
        assert "所有登録を特定できない" in capsys.readouterr().err
        assert (selection_file.read_bytes(), record_path.read_bytes()) == before
    owner = ("--lane-session-id", record["session_id"]) if owner_mode == "explicit" else ()
    _plan_operation(capsys, "pick-wi-check", str(selection_file), *handoff, *owner, "--output", str(selection_file))
    assert json.loads(record_path.read_text(encoding="utf-8"))["selection"]["lane_wis"] == [wi]
    selection_file.rename(selection_file.with_suffix(".expired"))

    lane = pathlib.Path(created["worktree"])
    (lane / "feature.txt").write_text("new", encoding="utf-8")
    head = git_repository.commit_all(lane, "実装")
    manifest = tmp_path / "integration.json"
    plan = tmp_path / "plan.md"
    plan.write_text("検収済み", encoding="utf-8")
    manifest.write_text(
        json.dumps({"plans": [{"name": plan.name, "commands": [], "saved": str(plan)}], "wis": [{"name": wi, "commands": []}]}),
        encoding="utf-8",
    )
    monkeypatch.setenv(lane_records.SESSION_ENV, record["session_id"])
    code, result, error = _invoke(capsys, *_integration_args(created, repo, manifest, head))
    assert code == 0, error
    assert result["phase"] == "finalized"


def test_require_integrated_checks_all_stages_without_current_wi(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_selection(
        tmp_path / "selection.yaml",
        [
            {"WI": "a.md", "レーン": "lane-01", "書込対象": ["removed.py"], "統合状態": "統合済み"},
            {"WI": "b.md", "レーン": "lane-02", "書込対象": ["removed.py"]},
            {"WI": "c.md", "レーン": "lane-03", "書込対象": ["removed.py"]},
        ],
        [
            {"レーン": "lane-01", "統合状態": "統合済み"},
            {"レーン": "lane-02", "段階": 2, "先行レーン": ["lane-01"]},
            {"レーン": "lane-03", "段階": 3, "先行レーン": ["lane-02"]},
        ],
    )
    before = path.read_bytes()
    assert _dispatch(str(path), "--require-integrated") == 1
    output = capsys.readouterr()
    assert all(value in output.err for value in ("lane-02", "lane-03", "b.md", "c.md", "2", "3"))
    assert path.read_bytes() == before
    assert _dispatch(str(path), "--require-integrated", "--publication-lane", "lane-01") == 0
    assert _dispatch(str(path), "--require-integrated", "--publication-lane", "lane-03") == 1
    assert _dispatch(str(path), "--require-integrated", "--publication-lane", "unknown") == 2
    assert path.read_bytes() == before
    data = yaml.safe_load(before)

    data["レーンの所要時間"][2]["統合状態"] = "統合済み"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    assert _dispatch(str(path), "--require-integrated", "--publication-lane", "lane-03") == 1
    for row in data["レーンの所要時間"]:
        row["統合状態"] = "統合済み"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    assert _dispatch(str(path), "--require-integrated") == 0


@pytest.mark.parametrize("state", ["未知", 1])
def test_require_integrated_rejects_invalid_state(
    tmp_path: pathlib.Path, state: object, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_selection(
        tmp_path / "selection.yaml", [{"WI": "a.md", "レーン": "lane-01", "書込対象": [], "統合状態": state}]
    )
    assert _dispatch(str(path), "--require-integrated") == 2
    assert "統合状態" in capsys.readouterr().err


@pytest.mark.parametrize("mode", ["--require-integrated", "--history"])
def test_read_only_modes_reject_new_plan_without_reopen(tmp_path: pathlib.Path, mode: str) -> None:
    path = _write_selection(tmp_path / "selection.yaml", [])
    before = path.read_bytes()
    assert _dispatch(str(path), mode, "--new-plan") == 2
    assert path.read_bytes() == before
    assert _dispatch(str(path), mode) == 0


@pytest.mark.parametrize("case", ["empty", "missing", "malformed", "unassigned-lane"])
def test_require_integrated_empty_and_unreadable_inputs(tmp_path: pathlib.Path, case: str) -> None:
    path = tmp_path / "selection.yaml"
    if case == "empty":
        _write_selection(path, [])
    elif case == "malformed":
        path.write_text("選定: [\n", encoding="utf-8")
    elif case == "unassigned-lane":
        _write_selection(path, [], costs=[{"レーン": "lane-01"}])
    before = path.read_bytes() if path.exists() else None
    assert _dispatch(str(path), "--require-integrated") == (0 if case == "empty" else 2)
    assert (path.read_bytes() if path.exists() else None) == before


@pytest.mark.parametrize("new_plan", [False, True])
def test_reopen_wi_retains_original_allocation_and_other_integrations(
    env: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path, new_plan: bool
) -> None:
    repo, notes = env
    _awi(notes, "a.md", "`README.md`を変更する。")
    _awi(notes, "b.md", "`README.md`を変更する。")
    _awi(notes, "c.md", "`src/model.py`を変更する。")
    path = _write_selection(
        tmp_path / "selection.yaml",
        [
            {"WI": "a.md", "レーン": "lane-01", "書込対象": ["README.md"]},
            {"WI": "b.md", "レーン": "lane-01", "書込対象": ["README.md"]},
            {"WI": "c.md", "レーン": "lane-02", "書込対象": ["src/model.py"]},
        ],
        [{"レーン": "lane-01", "統合状態": "統合済み"}, {"レーン": "lane-02", "統合状態": "統合済み"}],
    )
    source = notes / "processing" / "c.md"
    source.write_text(source.read_text(encoding="utf-8").replace("source: test", "source: add-awi-by-user"), encoding="utf-8")
    before = yaml.safe_load(path.read_text(encoding="utf-8"))
    before["選定"][1]["詳細化要否"] = "詳細化なし"
    old_plan = str(tmp_path / "removed-worktree" / "old-plan.md")
    for item in before["選定"][:2]:
        item["再開位置"] = old_plan
    before["初回配分"]["不可分成分"] = [
        {
            "WI": ["a.md", "b.md"],
            "結合条件": [{"WI1": "a.md", "WI2": "b.md", "種別": "再開計画", "根拠": {"計画1": old_plan, "計画2": old_plan}}],
        },
        {"WI": ["c.md"], "結合条件": []},
    ]
    path.write_text(yaml.safe_dump(before, allow_unicode=True), encoding="utf-8")
    options = ["--new-plan"] if new_plan else []
    assert _dispatch(str(path), "--reopen-wi", "a.md", *options, "--output", str(path), "--work-dir", str(repo)) == 0
    after = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert after["初回配分"] == before["初回配分"]
    assert after["選定"][0].get("再開位置") == ("なし" if new_plan else before["選定"][0].get("再開位置"))
    assert after["選定"][1]["再開位置"] == old_plan
    assert [row["統合状態"] for row in after["レーンの所要時間"]] == ["未統合", "統合済み"]
    assert [row["統合状態"] for row in after["選定"]] == ["未統合", "統合済み", "統合済み"]
    assert all("詳細化要否" not in row and "計画要否" not in row for row in after["選定"])
    saved = path.read_bytes()
    assert _dispatch(str(path), "--reopen-wi", "missing.md", "--output", str(path), "--work-dir", str(repo)) == 2
    assert path.read_bytes() == saved


@pytest.mark.parametrize(("state", "expected"), [("adopted", 0), ("rejected", 0), ("processing", 1)])
def test_reopen_wi_ignores_changed_dependency_of_finished_source(
    env: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    state: str,
    expected: int,
) -> None:
    repo, notes = env
    target = "20261120-000000-001.md"
    source = "20261120-000000-002.md"
    _awi(notes, target, "`README.md`を変更する。")
    _awi(notes, source, "`README.md`を変更する。")
    legacy_source = notes / "processing" / source
    dated_source = wi_entry_files.entry_path(notes, source)
    text = legacy_source.read_text(encoding="utf-8")
    dated_source.write_text(text.replace("type: awi\n", f"type: awi\nstate: {state}\n", 1), encoding="utf-8")
    legacy_source.unlink()
    path = _write_selection(
        tmp_path / "selection.yaml",
        [{"WI": wi, "レーン": "lane-01", "書込対象": ["README.md"], "統合状態": "統合済み"} for wi in (target, source)],
        [{"レーン": "lane-01", "統合状態": "統合済み"}],
    )
    before = yaml.safe_load(path.read_text(encoding="utf-8"))
    before["初回配分"]["不可分成分"] = [
        {
            "WI": [target, source],
            "結合条件": [
                {
                    "WI1": target,
                    "WI2": source,
                    "種別": "依存",
                    "根拠": {
                        "リポジトリ1": "github.com/test/repo",
                        "リポジトリ2": "github.com/test/repo",
                        "依存元": source,
                        "depends_on": [target],
                    },
                }
            ],
        },
    ]
    path.write_text(yaml.safe_dump(before, allow_unicode=True), encoding="utf-8")
    written = path.read_bytes()

    assert _dispatch(str(path), "--reopen-wi", target, "--output", str(path), "--work-dir", str(repo)) == expected
    if expected != 0:
        assert "結合根拠が元入力と一致しない" in capsys.readouterr().err
        assert path.read_bytes() == written
        return
    after = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert after["初回配分"] == before["初回配分"]
    assert [item["統合状態"] for item in after["選定"]] == ["未統合", "統合済み"]


def test_reopen_wi_keeps_explicit_pending_item_of_other_integrated_lane(
    env: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path
) -> None:
    repo, notes = env
    _awi(notes, "a.md", "`README.md`を変更する。")
    _awi(notes, "b.md", "`src/model.py`を変更する。")
    path = _write_selection(
        tmp_path / "selection.yaml",
        [
            {"WI": "a.md", "レーン": "lane-01", "書込対象": ["README.md"], "統合状態": "未統合"},
            {"WI": "b.md", "レーン": "lane-02", "書込対象": ["src/model.py"]},
        ],
        [{"レーン": "lane-01", "統合状態": "統合済み"}, {"レーン": "lane-02", "統合状態": "統合済み"}],
    )
    assert _dispatch(str(path), "--reopen-wi", "b.md", "--output", str(path), "--work-dir", str(repo)) == 0
    after = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert [item["統合状態"] for item in after["選定"]] == ["未統合", "未統合"]
    assert _dispatch(str(path), "--require-integrated", "--publication-lane", "lane-01") == 1


@pytest.mark.parametrize(
    ("selected", "same_lane", "prior_lane", "expected"),
    [
        ("urgent.md", "統合済み", "統合済み", 0),
        ("urgent.md", "統合済み", "未統合", 1),
        ("urgent.md", "未統合", "統合済み", 1),
        ("normal.md", "統合済み", "統合済み", 1),
        ("unknown.md", "統合済み", "統合済み", 2),
    ],
)
def test_publication_wi_checks_partial_integration_and_prior_lane(
    tmp_path: pathlib.Path, selected: str, same_lane: str, prior_lane: str, expected: int
) -> None:
    path = _write_selection(
        tmp_path / "state.yaml",
        [
            {"WI": "prior.md", "レーン": "lane-01", "統合状態": prior_lane},
            {"WI": "urgent.md", "レーン": "lane-02", "統合状態": same_lane},
            {"WI": "normal.md", "レーン": "lane-02"},
        ],
        [
            {"レーン": "lane-01", "統合状態": prior_lane},
            {"レーン": "lane-02", "先行レーン": ["lane-01"], "段階": 2},
        ],
    )
    before = path.read_bytes()
    assert _dispatch(str(path), "--require-integrated", "--publication-wi", selected) == expected
    assert _dispatch(str(path), "--require-integrated", "--publication-lane", "lane-02") == 1
    assert path.read_bytes() == before


def test_public_command_records_integrated_lane(env: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path) -> None:
    repo, notes = env
    _awi(notes, "a.md", "`README.md`を変える。")
    path = _write_selection(tmp_path / "state.yaml", [{"WI": "a.md", "レーン": "lane-01", "書込対象": ["README.md"]}])
    for _ in range(2):
        assert _dispatch(str(path), "--mark-integrated", "lane-01", "--output", str(path), "--work-dir", str(repo)) == 0
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["レーンの所要時間"][0]["統合状態"] == "統合済み"
    assert data["選定"][0]["WI"] == "a.md"
    assert _dispatch(str(path), "--work-dir", str(repo)) == 0
    before = path.read_bytes()
    assert _dispatch(str(path), "--mark-integrated", "lane-99", "--output", str(path), "--work-dir", str(repo)) == 2
    assert path.read_bytes() == before


@pytest.mark.parametrize("observation_only", [False, True])
def test_publication_ignores_lane_with_no_remaining_owned_wi(tmp_path: pathlib.Path, observation_only: bool) -> None:
    former = {"WI": "former.md", "レーン": "lane-01", "統合状態": "統合済み"}
    if observation_only:
        former.update({"統合状態": "未統合", "公開後の観測担当": "統括"})
    path = _write_selection(
        tmp_path / "state.yaml",
        [former, {"WI": "current.md", "レーン": "lane-02", "統合状態": "未統合"}],
        [{"レーン": "lane-01"}, {"レーン": "lane-02", "統合状態": "統合済み"}],
    )
    before = path.read_bytes()
    assert _dispatch(str(path), "--require-integrated", "--publication-lane", "lane-01") == 0
    assert _dispatch(str(path), "--require-integrated", "--publication-lane", "lane-02") == 1
    assert _dispatch(str(path), "--require-integrated") == 1
    assert path.read_bytes() == before


@pytest.mark.parametrize("owner", ["lane-02", "lane-03"])
def test_publication_waits_for_transferred_prior_wi(tmp_path: pathlib.Path, owner: str) -> None:
    items = [
        {"WI": "old.md", "レーン": "lane-01", "統合状態": "統合済み"},
        {"WI": "moved.md", "レーン": owner, "移管元レーン": ["lane-01"]},
        {"WI": "target.md", "レーン": "lane-02", "統合状態": "統合済み"},
        {"WI": "other.md", "レーン": "lane-03"},
    ]
    costs = [
        {"レーン": "lane-01"},
        {"レーン": "lane-02", "先行レーン": ["lane-01"], "段階": 2},
        {"レーン": "lane-03"},
    ]
    path = _write_selection(tmp_path / "state.yaml", items, costs)
    assert _dispatch(str(path), "--require-integrated", "--publication-wi", "target.md") == 1
    items[1]["統合状態"] = "統合済み"
    _write_selection(path, items, costs)
    assert _dispatch(str(path), "--require-integrated", "--publication-wi", "target.md") == 0


@pytest.mark.parametrize("scope", [(), ("--publication-lane", "lane-03"), ("--publication-wi", "target.md")])
def test_publication_keeps_observation_distinct_from_a_required_integrated_result(
    tmp_path: pathlib.Path, scope: tuple[str, ...]
) -> None:
    items = [
        {"WI": "old.md", "レーン": "lane-01", "統合状態": "統合済み"},
        {"WI": "moved.md", "レーン": "lane-02", "移管元レーン": ["lane-01"], "公開後の観測担当": "統括"},
        {"WI": "target.md", "レーン": "lane-03", "統合状態": "統合済み"},
    ]
    costs = [{"レーン": "lane-01"}, {"レーン": "lane-02"}, {"レーン": "lane-03", "先行レーン": ["lane-01"], "段階": 2}]
    path = _write_selection(tmp_path / "state.yaml", items, costs)
    assert _dispatch(str(path), "--require-integrated", *scope) == 1
    assert _dispatch(str(path), "--require-integrated", "--publication-lane", "lane-02") == 0
    items[1]["統合状態"] = "統合済み"
    items[1].pop("公開後の観測担当")
    _write_selection(path, items, costs)
    assert _dispatch(str(path), "--require-integrated", *scope) == 0


@pytest.mark.parametrize("scope", [(), ("--publication-lane", "lane-03")])
def test_publication_does_not_follow_prior_of_an_observation_only_lane(tmp_path: pathlib.Path, scope: tuple[str, ...]) -> None:
    items = [
        {"WI": "old.md", "レーン": "lane-01", "統合状態": "統合済み"},
        {"WI": "moved.md", "レーン": "lane-02", "移管元レーン": ["lane-01"], "公開後の観測担当": "統括"},
        {"WI": "target.md", "レーン": "lane-03", "公開後の観測担当": "統括"},
    ]
    costs = [{"レーン": "lane-01"}, {"レーン": "lane-02"}, {"レーン": "lane-03", "先行レーン": ["lane-01"], "段階": 2}]
    path = _write_selection(tmp_path / "state.yaml", items, costs)
    assert _dispatch(str(path), "--require-integrated", *scope) == 0


def test_publication_tracks_exact_transitive_wis_without_unrelated_lane_members(tmp_path: pathlib.Path) -> None:
    items = [
        {"WI": "done.md", "レーン": "lane-01", "統合状態": "統合済み"},
        {"WI": "moved.md", "レーン": "lane-01", "統合状態": "未統合"},
        {"WI": "target.md", "レーン": "lane-02", "統合状態": "統合済み", "移管元レーン": ["lane-01"]},
        {"WI": "leaf.md", "レーン": "lane-03", "統合状態": "統合済み", "移管元レーン": ["lane-01", "lane-02"]},
    ]
    costs = [
        {"レーン": "lane-01"},
        {"レーン": "lane-02", "先行レーン": ["lane-01"], "段階": 2},
        {"レーン": "lane-03", "先行レーン": ["lane-02"], "段階": 3},
    ]
    path = _write_selection(tmp_path / "state.yaml", items, costs)
    selection = yaml.safe_load(path.read_text(encoding="utf-8"))
    allocation = _initial_allocation([{**item, "レーン": "lane-01"} for item in items])
    names = [item["WI"] for item in items]
    allocation["不可分成分"] = [
        {"WI": ["moved.md"], "結合条件": []},
        {
            "WI": [name for name in names if name != "moved.md"],
            "結合条件": [
                {
                    "WI1": prior,
                    "WI2": follower,
                    "種別": "依存",
                    "根拠": {
                        "依存元": follower,
                        "depends_on": [prior],
                        "リポジトリ1": "github.com/test/repo",
                        "リポジトリ2": "github.com/test/repo",
                    },
                }
                for prior, follower in (("done.md", "target.md"), ("target.md", "leaf.md"))
            ],
        },
    ]
    selection["初回配分"] = allocation
    path.write_text(yaml.safe_dump(selection, allow_unicode=True), encoding="utf-8")
    args = (str(path), "--require-integrated")
    assert _dispatch(*args, "--publication-wi", "leaf.md") == 0
    assert _dispatch(*args, "--publication-lane", "lane-03") == 0
    selection["選定"][0]["統合状態"] = "未統合"
    path.write_text(yaml.safe_dump(selection, allow_unicode=True), encoding="utf-8")
    assert _dispatch(*args, "--publication-wi", "leaf.md") == 1


def test_marks_only_processed_wis_and_requires_every_wi(env: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path) -> None:
    repo, notes = env
    names = ("done.md", "partial.md", "new.md")
    paths = ("README.md", "src/model.py", "README.md")
    for name, path_name in zip(names, paths, strict=True):
        _awi(notes, name, f"`{path_name}`を変える。")
    path = _write_selection(
        tmp_path / "state.yaml",
        [{"WI": name, "レーン": "lane-01", "書込対象": [path_name]} for name, path_name in zip(names, paths, strict=True)],
    )
    args = (str(path), "--mark-integrated", "lane-01", "--output", str(path), "--work-dir", str(repo))
    good = path.read_bytes()
    invalid = yaml.safe_load(good)
    invalid["レーンの所要時間"][0]["段階"] = 3
    path.write_text(yaml.safe_dump(invalid, allow_unicode=True), encoding="utf-8")
    bad = path.read_bytes()
    assert _dispatch(*args, "--mark-integrated-wis", '["done.md"]') == 1
    assert path.read_bytes() == bad
    path.write_bytes(good)
    assert _dispatch(*args, "--mark-integrated-wis", '["done.md"]') == 0
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert [row.get("統合状態", "未統合") for row in data["選定"]] == ["統合済み", "未統合", "未統合"]
    assert _dispatch(str(path), "--require-integrated", "--work-dir", str(repo)) == 1
    before = path.read_bytes()
    assert _dispatch(*args, "--mark-integrated-wis", '["unknown.md"]') == 2
    assert path.read_bytes() == before
    assert _dispatch(*args, "--mark-integrated-wis", '["partial.md","new.md"]') == 0
    assert _dispatch(str(path), "--require-integrated", "--work-dir", str(repo)) == 0


def test_partial_integration_keeps_existing_precedence_readable(
    env: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path
) -> None:
    repo, notes = env
    cases = [
        ("a.md", "lane-01", "src/model.py"),
        ("b.md", "lane-01", "README.md"),
        ("c.md", "lane-02", "src/model.py"),
        ("d.md", "lane-03", "pytools/post_apply.py"),
    ]
    for name, _, target in cases:
        _awi(notes, name, f"`{target}`を変更する。")
    path = _write_selection(
        tmp_path / "selection.yaml",
        [{"WI": name, "レーン": lane} for name, lane, _ in cases],
        [{"レーン": "lane-01"}, {"レーン": "lane-02", "段階": 2, "先行レーン": ["lane-01"]}, {"レーン": "lane-03"}],
    )
    args = (str(path), "--work-dir", str(repo))
    assert _dispatch(*args) == 0
    assert _dispatch(*args, "--mark-integrated", "lane-01", "--mark-integrated-wis", '["a.md"]', "--output", str(path)) == 0
    saved = yaml.safe_load(path.read_bytes())
    assert [item["WI"] for item in saved["選定"] if item.get("統合状態") == "統合済み"] == ["a.md"]
    assert saved["レーンの所要時間"][1]["先行レーン"] == ["lane-01"]
    assert _dispatch(*args) == 0
    assert _dispatch(*args, "--history") == 0
    assert _dispatch(*args, "--mark-integrated", "lane-03", "--output", str(path)) == 0
    updated = yaml.safe_load(path.read_bytes())
    assert [item["WI"] for item in updated["選定"] if item.get("統合状態") == "統合済み"] == ["a.md", "d.md"]
    assert _dispatch(*args, "--require-integrated") == 1


@pytest.mark.parametrize("problem", ["unknown-state", "state-type", "unknown-prior"])
def test_state_update_preserves_output_on_failure(
    env: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    problem: str,
) -> None:
    repo, notes = env
    _awi(notes, "1.md", "`README.md`を変える。")
    path = _write_selection(tmp_path / "state.yaml", [{"WI": "1.md", "レーン": "lane-01"}])
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    row = data["レーンの所要時間"][0]
    if problem in ("unknown-state", "state-type"):
        row["統合状態"] = "完了" if problem == "unknown-state" else []
    else:
        row["統合状態"] = "統合済み"
        row["先行レーン"] = ["lane-99"]
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    before = path.read_bytes()
    assert _dispatch(str(path), "--mark-integrated", "lane-01", "--output", str(path), "--work-dir", str(repo)) != 0
    assert path.read_bytes() == before


def _integrated_lane_selection(tmp_path: pathlib.Path, notes: pathlib.Path) -> pathlib.Path:
    _awi(notes, "a.md", "モデルの実装を見直す。")
    _awi(notes, "b.md", "`README.md`を変える。")
    _awi(notes, "c.md", "`docs/development/design.md`を変える。")
    return _write_selection(
        tmp_path / "selection.yaml",
        [
            {"WI": "a.md", "レーン": "lane-01", "書込対象": ["src/model.py"]},
            {"WI": "b.md", "レーン": "lane-02", "書込対象": ["README.md"]},
            {"WI": "c.md", "レーン": "lane-03", "書込対象": ["docs/development/design.md"]},
        ],
    )


def test_mark_integrated_accepts_renamed_write_target(
    env: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    path = _integrated_lane_selection(tmp_path, notes)
    assert _dispatch(str(path), "--work-dir", str(repo)) == 0
    (repo / "src/model.py").rename(repo / "src/model2.py")
    assert _dispatch(str(path), "--mark-integrated", "lane-01", "--output", str(path), "--work-dir", str(repo)) == 0
    result = yaml.safe_load(path.read_text(encoding="utf-8"))
    states = {row["レーン"]: row.get("統合状態", "未統合") for row in result["レーンの所要時間"]}
    assert states == {"lane-01": "統合済み", "lane-02": "未統合", "lane-03": "未統合"}
    items = {item["WI"]: item.get("統合状態", "未統合") for item in result["選定"]}
    assert items == {"a.md": "統合済み", "b.md": "未統合", "c.md": "未統合"}
    assert "src/model.py" not in capsys.readouterr().err


def test_legacy_deprecated_fields_are_dropped_on_merge_and_integration(
    env: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = env
    for name in ("a.md", "b.md", "c.md"):
        _awi(notes, name, "`README.md`を変える。")
    path = _write_selection(
        tmp_path / "legacy.yaml",
        [
            {
                "WI": "a.md",
                "レーン": "lane-01",
                "書込対象": ["removed/deleted.md"],
                "公開工程の書込対象": ["removed/public.md"],
                "公開工程の規範根拠": [{"パス": "removed/public.md", "規範ファイル": "missing.md", "節": "なし"}],
                "導出した新設先": [{"パス": "removed/new.py", "反映範囲": "removed/", "要求": "旧", "配置根拠": "旧"}],
                "書き込まない反映先": ["README.md"],
                "プロジェクト規範の指定": "古い規範の指定",
            },
            {"WI": "b.md", "レーン": "lane-02", "書込対象": ["README.md"]},
            *additional_active_items(repo, notes, "lane-02", 9),
        ],
    )
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["レーン間の重なり"] = [
        {
            "レーン1": "lane-01",
            "レーン2": "lane-02",
            "共通パス": "README.md",
            "レーン1の定義": ["旧"],
            "レーン2の定義": ["旧"],
            "判定": "交わる",
        }
    ]
    data["初回配分"]["不可分成分"][0] = {
        "WI": ["a.md"],
        "結合条件": [
            {
                "WI1": "a.md",
                "WI2": "a.md",
                "種別": "書込重複",
                "根拠": {"定義1": ["f"], "定義2": ["f"], "段階比較": "同段階"},
            }
        ],
    }
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    added = tmp_path / "added.yaml"
    added.write_text(
        yaml.safe_dump(
            {
                "選定": [{"WI": "c.md", "レーン": "lane-09", "鮮度": {"status": "current", "later_commit_count": 0}}],
                "見込みの補正": {"係数": 1, "参照した記録": [], "除外した記録": []},
                "レーンの所要時間": [
                    {
                        "レーン": "lane-09",
                        "実装秒数": 10,
                        "統合秒数": 2,
                        "補正前の実装秒数": 10,
                        "補正前の統合秒数": 2,
                        "根拠": "追加",
                    }
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    mapping = tmp_path / "map.json"
    mapping.write_text(json.dumps({"lane-09": "lane-02"}), encoding="utf-8")
    merge_args = (str(path), "--merge", str(added), "--lane-map", str(mapping), "--output", str(path), "--work-dir", str(repo))
    assert _dispatch(*merge_args) == 0
    assert _dispatch(str(path), "--mark-integrated", "lane-01", "--output", str(path), "--work-dir", str(repo)) == 0
    assert _dispatch(str(path), "--mark-integrated", "lane-02", "--output", str(path), "--work-dir", str(repo)) == 0
    assert _dispatch(str(path), "--require-integrated") == 0
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert "レーン間の重なり" not in saved
    forbidden = {
        "書込対象",
        "公開工程の書込対象",
        "公開工程の規範根拠",
        "導出した新設先",
        "書込範囲の理由",
        "書き込まない反映先",
        "プロジェクト規範の指定",
    }
    assert all(not (forbidden & set(item)) for item in saved["選定"])
    assert all(
        edge.get("種別") != "書込重複" for component in saved["初回配分"]["不可分成分"] for edge in component["結合条件"]
    )
    assert "removed/deleted.md" not in capsys.readouterr().err


@pytest.mark.parametrize("source", ["mark-integrated", "lane-row-only", "concurrent"])
def test_merged_lane_keeps_integrated_items_exempt(
    env: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    source: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, notes = env
    path = _integrated_lane_selection(tmp_path, notes)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    active = additional_active_items(repo, notes, "lane-02", 17)
    data["選定"].extend(active)
    data["初回配分"] = _initial_allocation(data["選定"])
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    if source == "mark-integrated":
        assert _dispatch(str(path), "--mark-integrated", "lane-01", "--output", str(path), "--work-dir", str(repo)) == 0
    elif source == "lane-row-only":
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data["レーンの所要時間"][0]["統合状態"] = "統合済み"
        path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    _awi(notes, "d.md", "`pytools/post_apply.py`を変える。")
    added = tmp_path / "added.yaml"
    added.write_text(
        yaml.safe_dump(
            {
                "選定": [
                    {
                        "WI": "d.md",
                        "レーン": "lane-09",
                        "鮮度": {"status": "current", "later_commit_count": 0},
                        "書込対象": ["pytools/post_apply.py"],
                        "統合状態": "統合済み",
                    },
                    *additional_active_items(repo, notes, "lane-09", 1),
                ],
                "見込みの補正": {"係数": 1, "参照した記録": [], "除外した記録": []},
                "レーンの所要時間": [
                    {
                        "レーン": "lane-09",
                        "実装秒数": 10,
                        "統合秒数": 2,
                        "補正前の実装秒数": 10,
                        "補正前の統合秒数": 2,
                        "根拠": "追加の根拠",
                    }
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    mapping = tmp_path / "map.json"
    mapping.write_text(json.dumps({"lane-09": "lane-01"}), encoding="utf-8")
    args = ("--merge", str(added), "--lane-map", str(mapping), "--output", str(path), "--work-dir", str(repo))
    if source == "concurrent":
        # mergeが読んだ後でmark-integratedを完了させ、実時間の待機なしで書込の順を固定する。
        load = check_selection_loading.load_selection
        saved = None

        def load_and_mark(selection_file, **kwargs):
            nonlocal saved
            selection = load(selection_file, **kwargs)
            if selection_file == path:
                monkeypatch.setattr(check_selection_loading, "load_selection", load)
                assert _dispatch(str(path), "--mark-integrated", "lane-01", "--output", str(path), "--work-dir", str(repo)) == 0
                saved = path.read_bytes()
            return selection

        monkeypatch.setattr(check_selection_loading, "load_selection", load_and_mark)
        assert _dispatch(str(path), *args) == 2
        error = capsys.readouterr().err
        assert "保存先を更新した" in error
        assert "再実行" in error
        assert saved is not None and path.read_bytes() == saved
    assert _dispatch(str(path), *args) == 0
    result = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert result["レーンの所要時間"][0]["統合状態"] == "未統合"
    items = {item["WI"]: item.get("統合状態", "未統合") for item in result["選定"] if not item["WI"].startswith("active-")}
    assert items == {"a.md": "統合済み", "b.md": "未統合", "c.md": "未統合", "d.md": "未統合"}
    (repo / "src/model.py").rename(repo / "src/model2.py")
    assert _dispatch(str(path), "--work-dir", str(repo)) == 0


__all__ = ["fixture_env"]


def test_revalidation_discards_legacy_detail_fields_without_source(env, tmp_path):
    repo, notes = env
    _awi(notes, "missing.md", "`README.md`を変更する。")
    entry = notes / "processing" / "missing.md"
    entry.write_text(entry.read_text(encoding="utf-8").replace("source: test\n", ""), encoding="utf-8")
    selection = _write_selection(
        tmp_path / "selection.yaml",
        [{"WI": "missing.md", "レーン": "lane-01", "統合状態": "統合済み", "書込対象": ["README.md"]}],
    )
    original = yaml.safe_load(selection.read_bytes())
    original["選定"][0].update({"詳細化要否": {"廃止": True}, "計画要否": None})
    selection.write_text(yaml.safe_dump(original, allow_unicode=True), encoding="utf-8")
    assert _dispatch(str(selection), "--output", str(selection), "--work-dir", str(repo)) == 0
    result = yaml.safe_load(selection.read_bytes())
    assert all("詳細化要否" not in row and "計画要否" not in row for row in result["選定"])


@pytest.mark.parametrize("scoped", [False, True])
def test_merge_keeps_integrated_and_handed_off_candidates_out_of_new_assignments(
    env: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    scoped: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, notes = env
    integrated, observation, follower, waiting = (f"20261202-080000-{n:03}.md" for n in range(1, 5))
    for name in (integrated, observation):
        _awi(notes, name, "既存のWI", state="processing")
    selection, judgment, handoff, candidate, merged = (
        tmp_path / name for name in ("old.yaml", "judgment.yaml", "handoff.yaml", "candidates.jsonl", "merged.yaml")
    )
    judgment.write_text(
        yaml.safe_dump({"選定": [{"WI": name, "レーン": "lane-01"} for name in (integrated, observation)]}, allow_unicode=True),
        encoding="utf-8",
    )
    args = ("--work-dir", str(repo))
    assert _dispatch(str(judgment), "--generate", "--output", str(selection), *args) == 0
    assert _dispatch(str(selection), "--handoff-observation", observation, "--output", str(handoff), *args) == 0
    assert _dispatch(str(handoff), "--mark-integrated", "lane-01", "--output", str(selection), *args) == 0
    _awi(notes, follower, "統合済みを先行とする", dependencies=[integrated])
    _awi(notes, waiting, "観測待ちを先行とする", dependencies=[observation])
    rows = selection_snapshot(notes, repo).candidate_records()
    assert {row["filename"] for row in rows} == {integrated, observation, follower, waiting}
    candidate.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    before = selection.read_bytes(), candidate.read_bytes()

    def add(*names: str) -> int:
        value = yaml.safe_dump({"選定": [{"WI": name, "レーン": "lane-01"} for name in names]}, allow_unicode=True)
        monkeypatch.setattr(sys, "stdin", io.StringIO(value))
        scope = tuple(arg for name in (integrated, observation, follower, waiting) for arg in ("--wi", name)) if scoped else ()
        return _dispatch(
            str(selection), "--merge", "-", "--candidate-file", str(candidate), "--output", str(merged), *args, *scope
        )

    malformed = {"選定": [{"WI": waiting, "レーン": []}, {"WI": follower, "レーン": "lane-01", "鮮度": {}}]}
    monkeypatch.setattr(sys, "stdin", io.StringIO(yaml.safe_dump(malformed, allow_unicode=True)))
    assert _dispatch(str(selection), "--merge", "-", "--candidate-file", str(candidate), "--output", str(merged), *args) == 2
    errors = capsys.readouterr().err
    assert f"{waiting}: レーン割当を文字列で指定する" in errors
    assert f"{follower}: 鮮度は候補原本から得る" in errors
    assert not merged.exists() and (selection.read_bytes(), candidate.read_bytes()) == before
    for bad_freshness, bad_order in ((True, False), (False, True), (True, True)):
        entry = {"WI": follower, "レーン": "lane-01"}
        if bad_freshness:
            entry["鮮度"] = {}
        value = {"選定": [entry]}
        if bad_order:
            value["レーン順序"] = {"レーン": "lane-01"}
        monkeypatch.setattr(sys, "stdin", io.StringIO(yaml.safe_dump(value, allow_unicode=True)))
        assert (
            _dispatch(str(selection), "--merge", "-", "--candidate-file", str(candidate), "--output", str(merged), *args) == 2
        )
        errors = capsys.readouterr().err
        assert (f"{follower}: 鮮度は候補原本から得る" in errors) is bad_freshness
        assert ("レーン順序は列で指定する" in errors) is bad_order
        assert not merged.exists() and (selection.read_bytes(), candidate.read_bytes()) == before
    malformed_order = {
        "選定": [{"WI": follower, "レーン": "lane-01", "鮮度": {}}, {"WI": waiting, "レーン": []}],
        "レーン順序": [{"レーン": "lane-01", "着手前に必要なレーン": "lane-02"}, {"レーン": "lane-01"}],
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(yaml.safe_dump(malformed_order, allow_unicode=True)))
    assert _dispatch(str(selection), "--merge", "-", "--candidate-file", str(candidate), "--output", str(merged), *args) == 2
    errors = capsys.readouterr().err
    assert "鮮度は候補原本から得る" in errors
    assert "レーン割当を文字列で指定する" in errors
    assert "`着手前に必要なレーン`が重複のない文字列の列ではない" in errors
    assert "レーン順序のレーンが重複している" in errors
    assert not merged.exists() and (selection.read_bytes(), candidate.read_bytes()) == before
    assert add(waiting, follower) != 0
    assert add(follower) == 0
    assert (selection.read_bytes(), candidate.read_bytes()) == before
    old = yaml.safe_load(before[0])
    new = yaml.safe_load(merged.read_bytes())
    assert (old["レーン上限の候補数"], new["レーン上限の候補数"], new["選定"][:-1]) == (2, 1 if scoped else 2, old["選定"])
    assert new["選定"][-1]["WI"] == follower
    assert new["選定"][0]["統合状態"] == "統合済み"
    assert new["選定"][1]["公開後の観測担当"] == "統括" and "統合状態" not in new["選定"][1]
