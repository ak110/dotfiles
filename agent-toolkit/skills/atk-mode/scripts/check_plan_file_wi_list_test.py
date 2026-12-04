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
) -> tuple[list[str], list[str]]:
    work_dir, _base = repo
    plan_path = work_dir / "plan.md"
    plan_path.write_text(
        _plan_fixture.wi_list_plan(repo=work_dir.resolve(), related_wi=tuple((name, "") for name in related)),
        encoding="utf-8",
    )
    return check_plan_file.check(plan_path, work_dir, private_notes=_notes(tmp_path), **kwargs)


def test_marked_exempt_unmarked_user_and_uwi_entries_pass(repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path) -> None:
    errors, _warnings = _check(repo, tmp_path, (_MARKED, _EXEMPT, _UWI, _USER))
    assert not errors, errors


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
    errors, _warnings = _check(repo, tmp_path, names, selection_file=selected, lane="lane-01")
    assert any("詳細化済みの印が無い" in error and _UNMARKED in error for error in errors), errors
    assert not any(_MARKED in error for error in errors), errors


def test_absent_entry_is_reported(repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path) -> None:
    errors, _warnings = _check(repo, tmp_path, (_ABSENT,))
    assert any("計画の対象WIを取得できない" in error and _ABSENT in error for error in errors), errors


@pytest.mark.parametrize(
    ("path", "accepted"),
    [("agent-toolkit/skills/sample/SKILL.md", True), ("agent-toolkit/skills/other/SKILL.md", False)],
)
def test_agent_rule_paths_are_matched_against_wi_bodies(
    repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path, path: str, accepted: bool
) -> None:
    errors, _warnings = _check(repo, tmp_path, (_MARKED,), agent_rule_paths=(path,))
    assert (not any(path in error for error in errors)) is accepted, errors


def test_agent_rule_path_of_undetailed_wi_is_accepted_from_handoff(
    repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path
) -> None:
    # 詳細化しないWIは本文を置き換えられないため、編集するパスは引き継ぎ記録で受け付ける。  # pyfltr: allow-comment
    path = "agent-toolkit/skills/other/SKILL.md"
    errors, _warnings = _check(repo, tmp_path, (_EXEMPT,), agent_rule_paths=(path,), handoff_texts=(f"- 編集: `{path}`\n",))
    assert not any(path in error for error in errors), errors


@pytest.mark.parametrize(
    "handoff",
    [(), ("- 形式検証の判定: 当てない（既存の排他で直列化している）\n",)],
    ids=["missing", "handoff"],
)
def test_formal_verification_words_do_not_gate_wi_list(
    repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path, handoff: tuple[str, ...]
) -> None:
    errors, warnings = _check(repo, tmp_path, (_EXEMPT,), handoff_texts=handoff)
    assert not errors, errors
    assert not any("形式検証の判定" in warning for warning in warnings), warnings


def test_wi_list_plan_rejects_sections(repo: tuple[pathlib.Path, str], tmp_path: pathlib.Path) -> None:
    work_dir, _base = repo
    plan_path = work_dir / "plan.md"
    plan_path.write_text(
        _plan_fixture.wi_list_plan(repo=work_dir.resolve(), related_wi=((_MARKED, ""),)) + "\n## 反映内容と反映先\n\n内容\n",
        encoding="utf-8",
    )
    errors, _warnings = check_plan_file.check(plan_path, work_dir, private_notes=_notes(tmp_path))
    assert any("見出しはH1だけにする" in error for error in errors), errors


@pytest.mark.parametrize("strict", [False, True], ids=["migration-warning", "migration-rejection"])
def test_cli_checks_legacy_awi_plan(repo: tuple[pathlib.Path, str], capsys: pytest.CaptureFixture[str], strict: bool) -> None:
    work_dir, _base = repo
    plan = work_dir / "plan.md"
    plan.write_text(_plan_fixture.awi_plan(repo=work_dir.resolve(), related_wi=_plan_fixture.WI_FILES), encoding="utf-8")
    flags = ["--reject-migration-warnings"] if strict else []

    assert check_plan_file.main([str(plan), "--work-dir", str(work_dir), *flags]) == int(strict)
    diagnostic = capsys.readouterr().err.splitlines()
    warning = check_plan_file.AWI_FORMAT_MIGRATION_WARNING
    assert (warning if strict else f"[warn] {warning}") in diagnostic


@pytest.mark.parametrize(
    ("extra_args", "related", "status", "diagnostic"),
    [
        (True, (_MARKED, _UWI, _EXEMPT), 0, ""),
        (True, (_MARKED, _UWI), 1, f"欠落=['{_EXEMPT}']"),
        (True, (_MARKED, _UWI, _EXEMPT, _UNMARKED), 1, f"余剰=['{_UNMARKED}']"),
        (False, (_MARKED, _UWI, _EXEMPT), 2, "--added-wiは--selection-file・--laneと組で指定する"),
    ],
    ids=["match", "missing", "surplus", "no-selection"],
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
