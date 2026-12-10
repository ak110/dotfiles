# pylint: disable=useless-import-alias,unused-import  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

import pathlib
import typing

import check_plan_file
import pytest
import yaml
from agent_toolkit._testing import plan_fixture as _plan_fixture
from agent_toolkit._testing.plan_file_check_support import fixture_repo as fixture_repo

_UNMARKED = "20261101-000000-001.md"
_MARKED = "20261101-000000-002.md"
_EXEMPT = "20261101-000000-003.md"
_UWI = "20261101-000000-004.md"
_USER = "20261101-000000-005.md"
_ABSENT = "20261101-000000-009.md"


def _notes(tmp_path: pathlib.Path) -> pathlib.Path:
    notes = tmp_path / "notes"
    processing = notes / "processing"
    processing.mkdir(parents=True)
    entries = {
        _UNMARKED: "type: awi\nsource: process-wi",
        _MARKED: "type: awi\nsource: process-wi\ndetailed: true",
        _EXEMPT: "type: awi\nsource: add-awi-by-user",
        _UWI: "type: uwi\nsource: process-wi",
        _USER: "type: awi\nsource: user",
    }
    for name, metadata in entries.items():
        body = "# 要求\n\n## 調査結果と判断根拠\n\n`agent-toolkit/skills/sample/SKILL.md`の並行する更新を扱う。\n"
        (processing / name).write_text(f"---\n{metadata}\n---\n{body}", encoding="utf-8")
    return notes


def _check(
    repo: tuple[pathlib.Path, str],
    tmp_path: pathlib.Path,
    related: tuple[str, ...],
    **kwargs: typing.Any,
) -> list[str]:
    work_dir, _base = repo
    plan_path = work_dir / "plan.md"
    plan_path.write_text(
        _plan_fixture.wi_list_plan(repo=work_dir.resolve(), related_wi=tuple((name, "") for name in related)),
        encoding="utf-8",
    )
    return check_plan_file.check_plan_set((plan_path,), work_dir, private_notes=_notes(tmp_path), **kwargs)


def test_marked_exempt_and_uwi_entries_pass(repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path) -> None:
    errors = _check(repo, tmp_path, (_MARKED, _EXEMPT, _UWI))
    assert not errors, errors


def test_unmarked_user_source_awi_needs_detail_like_unset_source(
    repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path
) -> None:
    errors = _check(repo, tmp_path, (_USER,))
    assert any("詳細化済みの印が無い" in error and _USER in error for error in errors), errors


@pytest.mark.parametrize("retired_detail", [{}, {"詳細化要否": "詳細化なし", "計画要否": "計画なし"}])
def test_unmarked_detail_target_is_rejected(
    repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path, retired_detail: dict[str, str]
) -> None:
    names = (_MARKED, _UNMARKED)
    selected = tmp_path / "selection.yaml"
    selected.write_text(
        yaml.safe_dump(
            {"選定": [{"WI": name, "レーン": "lane-01", **retired_detail} for name in names]},
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    errors = _check(repo, tmp_path, names, selection_file=selected, lane="lane-01")
    assert any("詳細化済みの印が無い" in error and _UNMARKED in error for error in errors), errors
    assert not any(_MARKED in error for error in errors), errors


def test_absent_entry_is_reported(repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path) -> None:
    errors = _check(repo, tmp_path, (_ABSENT,))
    assert any("計画の対象WIを取得できない" in error and _ABSENT in error for error in errors), errors


@pytest.mark.parametrize(
    ("path", "accepted"),
    [("agent-toolkit/skills/sample/SKILL.md", True), ("agent-toolkit/skills/other/SKILL.md", False)],
)
def test_agent_rule_paths_are_matched_against_wi_bodies(
    repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path, path: str, accepted: bool
) -> None:
    errors = _check(repo, tmp_path, (_MARKED,), agent_rule_paths=(path,))
    assert (not any(path in error for error in errors)) is accepted, errors


def test_agent_rule_path_of_undetailed_wi_is_accepted_from_handoff(
    repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path
) -> None:
    # 詳細化しないWIは本文を置き換えられないため、編集するパスは引き継ぎ記録で受け付ける。  # pyfltr: allow-comment
    path = "agent-toolkit/skills/other/SKILL.md"
    errors = _check(repo, tmp_path, (_EXEMPT,), agent_rule_paths=(path,), handoff_texts=(f"- 編集: `{path}`\n",))
    assert not any(path in error for error in errors), errors


@pytest.mark.parametrize(
    "handoff",
    [(), ("- 形式検証の判定: 当てない（既存の排他で直列化している）\n",)],
    ids=["missing", "handoff"],
)
def test_formal_verification_words_do_not_gate_wi_list(
    repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path, handoff: tuple[str, ...]
) -> None:
    errors = _check(repo, tmp_path, (_EXEMPT,), handoff_texts=handoff)
    assert not errors, errors


def test_wi_list_plan_rejects_sections(repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path) -> None:
    work_dir, _base = repo
    plan_path = work_dir / "plan.md"
    plan_path.write_text(
        _plan_fixture.wi_list_plan(repo=work_dir.resolve(), related_wi=((_MARKED, ""),)) + "\n## 反映内容と反映先\n\n内容\n",
        encoding="utf-8",
    )
    errors = check_plan_file.check(plan_path, work_dir, private_notes=_notes(tmp_path))
    assert any("見出しはH1だけにする" in error for error in errors), errors


def test_cli_rejects_saved_legacy_plan_format(repo: tuple[pathlib.Path, str], capsys: pytest.CaptureFixture[str]) -> None:
    work_dir, _base = repo
    plan = work_dir / "plan.md"
    plan.write_text(_plan_fixture.awi_plan(repo=work_dir.resolve(), related_wi=_plan_fixture.WI_FILES), encoding="utf-8")
    before = plan.read_bytes()

    assert check_plan_file.main([str(plan), "--work-dir", str(work_dir)]) == 1
    assert "処理対象WI一覧の形式ではない" in capsys.readouterr().err
    assert plan.read_bytes() == before


@pytest.mark.parametrize(
    ("extra_args", "related", "status", "diagnostic"),
    [
        (True, (_MARKED, _UWI, _EXEMPT), 0, ""),
        (True, (_MARKED,), 0, ""),
        (True, (_MARKED, _UWI, _EXEMPT, _UNMARKED), 1, f"--added-wiでもない対象WIがある: ['{_UNMARKED}']"),
        (False, (_MARKED, _UWI, _EXEMPT), 2, "--added-wiは--selection-file・--laneと組で指定する"),
    ],
    ids=["match", "subset", "surplus", "no-selection"],
)
def test_cli_compares_added_wi_with_lane_selection(
    repo: tuple[pathlib.Path, str],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra_args: bool,
    related: tuple[str, ...],
    status: int,
    diagnostic: str,
) -> None:
    work_dir, _base = repo
    notes = _notes(tmp_path)
    extra = notes / "processing" / _UNMARKED
    extra.write_text("---\ntype: awi\nsource: add-awi-by-user\n---\n# 余分な要求\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    plan = work_dir / "plan.md"
    plan.write_text(
        _plan_fixture.wi_list_plan(repo=work_dir.resolve(), related_wi=tuple((name, "") for name in related)),
        encoding="utf-8",
    )
    selection = work_dir / "selection.yaml"
    selection.write_text(
        yaml.safe_dump(
            {"選定": [{"WI": wi, "レーン": "lane-01"} for wi in (_MARKED, _UWI)]},
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    flags = ["--selection-file", str(selection), "--lane", "lane-01"] if extra_args else []

    assert check_plan_file.main([str(plan), "--work-dir", str(work_dir), "--added-wi", _EXEMPT, *flags]) == status
    if diagnostic:
        assert diagnostic in capsys.readouterr().err


_COMPLETE_IMPACT = (
    "基盤の影響範囲:\n"
    "- 変わる事実: 委譲結果の受領の印\n"
    "- 保持先: agents_serverの結果の原本\n"
    "- 書き手: wait\n"
    "- 利用入口: MCPのwait、hookの通知、atk serveの表示\n"
    "- 失敗後の再開: 結果の原本から受領をやり直す\n"
)


def _runtime_notes(tmp_path: pathlib.Path, body: str) -> pathlib.Path:
    notes = tmp_path / "runtime-notes"
    (notes / "processing").mkdir(parents=True)
    (notes / "processing" / _MARKED).write_text(
        f"---\ntype: awi\nsource: process-wi\ndetailed: true\n---\n# 要求\n\n## 反映内容と反映先\n\n{body}", encoding="utf-8"
    )
    return notes


def _runtime_check(repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path, body: str, **kwargs: typing.Any) -> list[str]:
    work_dir, _base = repo
    plan_path = work_dir / "plan.md"
    plan_path.write_text(_plan_fixture.wi_list_plan(repo=work_dir.resolve(), related_wi=((_MARKED, ""),)), encoding="utf-8")
    return check_plan_file.check_plan_set((plan_path,), work_dir, private_notes=_runtime_notes(tmp_path, body), **kwargs)


def test_runtime_change_without_impact_field_is_rejected(repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path) -> None:
    errors = _runtime_check(repo, tmp_path, "変更内容だけを書く。\n", runtime_change=True)
    assert any("`基盤の影響範囲:`の欄が対象WIの本文にも引き継ぎ記録にもない" in error for error in errors), errors


def test_runtime_change_reports_missing_and_empty_items(repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path) -> None:
    body = _COMPLETE_IMPACT.replace("- 保持先: agents_serverの結果の原本\n", "").replace(
        "- 利用入口: MCPのwait、hookの通知、atk serveの表示", "- 利用入口:"
    )
    errors = _runtime_check(repo, tmp_path, body, runtime_change=True)
    assert any("内容のある項目が足りない: 保持先、利用入口" in error for error in errors), errors


@pytest.mark.parametrize("in_handoff", [False, True], ids=["wi-body", "handoff"])
def test_runtime_change_with_complete_impact_field_passes(
    repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path, in_handoff: bool
) -> None:
    body = "変更内容\n" if in_handoff else _COMPLETE_IMPACT
    handoff = (_COMPLETE_IMPACT,) if in_handoff else ()
    errors = _runtime_check(repo, tmp_path, body, runtime_change=True, handoff_texts=handoff)
    assert not errors, errors


def test_plan_without_runtime_change_does_not_require_impact_field(
    repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path
) -> None:
    errors = _runtime_check(repo, tmp_path, "文書だけを変える。\n")
    assert not errors, errors


@pytest.mark.parametrize(("body", "status"), [("変更内容\n", 1), (_COMPLETE_IMPACT, 0)], ids=["missing", "complete"])
def test_cli_runtime_change_checks_impact_field(
    repo: tuple[pathlib.Path, str],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    body: str,
    status: int,
) -> None:
    work_dir, _base = repo
    plan = work_dir / "plan.md"
    plan.write_text(_plan_fixture.wi_list_plan(repo=work_dir.resolve(), related_wi=((_MARKED, ""),)), encoding="utf-8")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(_runtime_notes(tmp_path, body)))

    assert check_plan_file.main([str(plan), "--work-dir", str(work_dir), "--runtime-change"]) == status
    assert ("基盤の影響範囲" in capsys.readouterr().err) == bool(status)


@pytest.mark.parametrize(("body", "ok"), [("変更内容\n", False), (_COMPLETE_IMPACT, True)], ids=["missing", "complete"])
def test_runtime_change_checks_split_plans_together(
    repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path, body: str, ok: bool
) -> None:
    work_dir, _base = repo
    notes = _runtime_notes(tmp_path, body)
    (notes / "processing" / _EXEMPT).write_text("---\ntype: awi\nsource: add-awi-by-user\n---\n# 文書\n", encoding="utf-8")
    plans = []
    for name in (_MARKED, _EXEMPT):
        plan = work_dir / f"plan-{name}"
        plan.write_text(_plan_fixture.wi_list_plan(repo=work_dir.resolve(), related_wi=((name, ""),)), encoding="utf-8")
        plans.append(plan)
    errors = check_plan_file.check_plan_set(tuple(plans), work_dir, private_notes=notes, runtime_change=True)
    assert (not any("基盤の影響範囲" in error for error in errors)) == ok, errors


def test_duplicate_wi_across_plans_and_expected_set(repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path) -> None:
    work_dir, _base = repo
    notes = _notes(tmp_path)
    plans = []
    for index in range(2):
        plan = work_dir / f"plan-{index}.md"
        plan.write_text(_plan_fixture.wi_list_plan(repo=work_dir.resolve(), related_wi=((_MARKED, ""),)), encoding="utf-8")
        plans.append(plan)
    errors = check_plan_file.check_plan_set(tuple(plans), work_dir, private_notes=notes, expected_wi=(_MARKED, _EXEMPT))
    assert any("一覧の間で対象WIが重複する" in error for error in errors), errors
    assert any(f"欠落=['{_EXEMPT}']" in error for error in errors), errors


def test_cli_accepts_retired_options_from_saved_commands(
    repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir, _base = repo
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(_notes(tmp_path)))
    plan = work_dir / "plan.md"
    plan.write_text(_plan_fixture.wi_list_plan(repo=work_dir.resolve(), related_wi=((_MARKED, ""),)), encoding="utf-8")
    prior = work_dir / "prior.md"
    prior.write_text(_plan_fixture.wi_list_plan(repo=work_dir.resolve(), related_wi=((_EXEMPT, ""),)), encoding="utf-8")
    args = ["--reject-migration-warnings", "--reject-progress-log-rows", "--starting-wi", _MARKED, "--prior-plan", str(prior)]
    assert check_plan_file.main([*args, "--work-dir", str(work_dir), str(plan)]) == 0


@pytest.mark.parametrize("case", ["unclosed-fence", "foreign-repo"])
def test_rejects_unclosed_fence_and_foreign_target_repo(
    repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path, case: str
) -> None:
    work_dir, _base = repo
    target = tmp_path / "other" if case == "foreign-repo" else work_dir.resolve()
    content = _plan_fixture.wi_list_plan(repo=target, related_wi=((_MARKED, ""),))
    if case == "unclosed-fence":
        content = content.replace("\n---\n", "\n---\n```\n", 1)
    plan = work_dir / "plan.md"
    plan.write_text(content, encoding="utf-8")
    errors = check_plan_file.check(plan, work_dir, private_notes=_notes(tmp_path))
    expected = "閉じていないMarkdownフェンス" if case == "unclosed-fence" else "作業ディレクトリのGitルートと一致しない"
    assert any(expected in error for error in errors), errors


@pytest.mark.parametrize(("filename", "rejected"), [("example-plan.md", True), ("13-1310_計画名検査.md", False)])
def test_working_plan_filename_follows_save_stage_condition(
    repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path, filename: str, rejected: bool
) -> None:
    work_dir, _base = repo
    home = tmp_path / "home"
    plan = home / ".claude/plans" / filename
    plan.parent.mkdir(parents=True)
    plan.write_text(_plan_fixture.wi_list_plan(repo=work_dir.resolve(), related_wi=((_MARKED, ""),)), encoding="utf-8")
    errors = check_plan_file.check(plan, work_dir, private_notes=_notes(tmp_path), home=home)
    assert any("ファイル名が保存工程の受理条件を満たさない" in error for error in errors) is rejected, errors
