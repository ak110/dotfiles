import io
import pathlib
import sys

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import processing_owner
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi.layout import entry_state_of
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_mutations_support import _disable_transition_git, _init_notes_with_origin
from agent_toolkit._testing.wi_mutations_transitions_support import (
    _BulkTtyInput,
    _patch_bulk_git,
    _write_bulk_entry,
    _write_bulk_uwi,
)
from agent_toolkit.atk_test import _FIXED_DT, _setup_notes


@pytest.mark.parametrize(
    ("action", "source_state", "destination", "summary"),
    [
        ("start-processing", "inbox", "processing", "成功: 1件をprocessingへ移した"),
        ("hold", "inbox", "hold", "成功: 1件をholdへ移した"),
        ("unhold", "hold", "inbox", "成功: 1件をholdからinboxへ戻した"),
        ("return-to-inbox", "processing", "inbox", "成功: 1件をinboxへ差し戻した"),
        ("adopt", "inbox", "adopted", "成功: 1件をadoptedへ移した"),
        ("reject", "inbox", "rejected", "成功: 1件をrejectedへ移した"),
    ],
)
def test_bulk_transition_applies_to_filtered_candidates(
    action: str,
    source_state: str,
    destination: str,
    summary: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    target = _write_bulk_entry(notes, source_state, "target.md")
    other = _write_bulk_entry(notes, source_state, "other.md", target_repo="github.com/example/bar")
    commits: list[str] = []
    _patch_bulk_git(monkeypatch, commits)

    with pytest.raises(SystemExit) as exc_info:
        atk.main(
            ["wi", action, "--all", "--target-repo=github.com/example/foo", "--status=all", "--yes"],
            home=tmp_path,
            now=_FIXED_DT,
        )

    assert exc_info.value.code == 0
    assert target.is_file()
    assert entry_state_of(target) == destination
    assert other.exists()
    assert len(commits) == 1
    assert summary in capsys.readouterr().out


@pytest.mark.parametrize(
    ("action", "state"),
    [("unhold", "inbox"), ("start-processing", "adopted"), ("return-to-inbox", "inbox")],
)
def test_bulk_transition_excludes_entries_outside_source_states(
    action: str,
    state: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    kept = _write_bulk_entry(notes, state, "kept.md")
    commits: list[str] = []
    _patch_bulk_git(monkeypatch, commits)

    with pytest.raises(SystemExit) as exc_info:
        atk.main(
            ["wi", action, "--all", "--target-repo=github.com/example/foo", "--status=all", "--yes"],
            home=tmp_path,
            now=_FIXED_DT,
        )

    assert exc_info.value.code == 0
    assert kept.is_file()
    assert not commits

    output = capsys.readouterr().out
    assert output.startswith("成功: 対象0件のため")
    assert "（変更は無い）" in output


@pytest.mark.parametrize(
    ("action", "upstream"),
    [("hold", "unchanged")]
    + [
        (action, upstream)
        for action in ("adopt", "reject", "return-to-inbox")
        for upstream in (
            "unrelated",
            "moved",
            "processing",
            "feedback/processing",
            "tbd/processing",
            "planning",
            "feedback/planning",
            "tbd/planning",
            "feedback/processing:uwi",
            "tbd/processing:awi",
        )
    ],
)
def test_owned_bulk_transition_reports_dirty_queue_only_for_candidates(
    action: str,
    upstream: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    path = _write_bulk_entry(notes, "processing", "owned.md")
    owned = path.read_text(encoding="utf-8").replace(
        "\n---\n", "\nprocessing_owner:\n  host: test-host\n  session: queue-owner\n---\n", 1
    )
    layout, _, explicit_type = upstream.partition(":")
    if explicit_type == "uwi" or (layout.startswith("tbd/") and not explicit_type):
        owned = owned.replace("type: awi", "type: uwi")
    path.write_text(owned, encoding="utf-8")
    remote = tmp_path / "origin.git"
    _init_notes_with_origin(notes, remote)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(processing_owner, "current", lambda: processing_owner.Owner("test-host", "queue-owner"))

    draft = notes / "draft.txt"
    draft.write_text("未保存の変更", encoding="utf-8")
    head = git_repository.git_output(notes, "rev-parse", "HEAD")
    remote_head = head
    alternate_month = "01" if path.parent.name != "01" else "02"
    legacy = layout.endswith(("processing", "planning"))
    moved = notes / layout / path.name if legacy else path.parents[1] / alternate_month / path.name
    if upstream != "unchanged":
        other = tmp_path / "other-clone"
        git_repository.run_git(tmp_path, "clone", str(remote), str(other))
        if legacy or upstream == "moved":
            destination = other / moved.relative_to(notes)
            destination.parent.mkdir(parents=True, exist_ok=True)
            (other / path.relative_to(notes)).rename(destination)
            if layout.endswith("planning"):
                destination.write_text(owned.replace("state: processing", "state: planning"), encoding="utf-8")
        else:
            (other / "unrelated.txt").write_text("別の更新", encoding="utf-8")
        remote_head = git_repository.commit_all(other, f"Upstream update: {upstream}")
        git_repository.run_git(other, "push")
    with pytest.raises(SystemExit) as result:
        atk.main(
            ["wi", action, "--all", "--target-repo=github.com/example/foo", "--status=all", "--yes"],
            home=tmp_path,
            now=_FIXED_DT,
        )

    out, err = capsys.readouterr()
    if action == "hold":
        assert result.value.code == 0
        assert "成功: 対象0件のため" in out
        assert "未保存の変更がある" not in err
    else:
        assert result.value.code == 1
        failure, next_action = err.splitlines()
        assert failure.startswith("失敗: 操作を拒否した: ")
        assert "未保存の変更がある" in failure
        assert next_action.startswith("次の操作: ")
        assert str(notes) in next_action
        assert " status`" in next_action
    assert path.read_text(encoding="utf-8") == owned
    assert not moved.exists()
    assert draft.read_text(encoding="utf-8") == "未保存の変更"
    assert git_repository.git_output(notes, "status", "--porcelain") == "?? draft.txt"
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == head
    assert git_repository.git_output(remote, "rev-parse", "main") == remote_head


def test_bulk_transition_requires_yes_in_non_interactive_environment(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    kept = _write_bulk_entry(notes, "inbox", "kept.md")
    commits: list[str] = []
    _patch_bulk_git(monkeypatch, commits)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "hold", "--all", "--target-repo=github.com/example/foo"], home=tmp_path, now=_FIXED_DT)

    assert exc_info.value.code == 2
    assert kept.is_file()
    assert not commits
    assert "非対話環境で一括保留するには--yesを指定する" in capsys.readouterr().err


def test_bulk_transition_keeps_entries_when_confirmation_is_declined(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    kept = _write_bulk_entry(notes, "inbox", "kept.md")
    commits: list[str] = []
    _patch_bulk_git(monkeypatch, commits)
    monkeypatch.setattr(sys, "stdin", _BulkTtyInput("n\n"))

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "hold", "--all", "--target-repo=github.com/example/foo"], home=tmp_path, now=_FIXED_DT)

    assert exc_info.value.code == 0
    assert kept.is_file()
    assert not commits
    captured = capsys.readouterr().out
    assert "上記1件を保留します" in captured
    assert "成功: 確認で中止したため保留しなかった（変更は無い）" in captured


def test_bulk_transition_skips_entries_changed_after_confirmation(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    changed = _write_bulk_entry(notes, "inbox", "changed.md")
    commits: list[str] = []
    _patch_bulk_git(monkeypatch, commits)

    def edit_after_confirmation(_path: pathlib.Path) -> None:
        changed.write_text(changed.read_text(encoding="utf-8") + "\n追記\n", encoding="utf-8")

    monkeypatch.setattr(_wi_sync, "pull", edit_after_confirmation)

    with pytest.raises(SystemExit) as exc_info:
        atk.main(
            ["wi", "hold", "--all", "--target-repo=github.com/example/foo", "--yes"],
            home=tmp_path,
            now=_FIXED_DT,
        )

    assert exc_info.value.code == 0
    assert changed.is_file()
    assert not commits
    captured = capsys.readouterr().out

    assert "警告: 確認後に変更されたため保留しない: changed.md\n次の操作: " in captured
    assert "`atk wi show <ファイル名>`" in captured


@pytest.mark.parametrize(
    ("argv_tail", "message"),
    [
        (["--all", "fb-001.md", "--target-repo=github.com/example/foo"], "FILENAMEと--allは同時に指定できません。"),
        (["--all"], "--allの対象リポジトリを確定できません。"),
        (["--yes", "fb-001.md"], "--yesは--allとともに指定してください。"),
        (["--skip-pull", "fb-001.md"], "--skip-pullは--allとともに指定してください。"),
        (["--status=all", "fb-001.md"], "--type・--status・--answered・--sourceは--allとともに指定してください。"),
        ([], "対象のFILENAME、または--allを指定してください。"),
    ],
)
def test_bulk_transition_rejects_invalid_combinations(
    argv_tail: list[str],
    message: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """個別指定と一括指定の併用制約を公開CLIで引数を受け取る際に拒否する。"""
    _setup_notes(tmp_path)
    _disable_transition_git(monkeypatch)

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "hold", *argv_tail], home=tmp_path, now=_FIXED_DT)

    assert exc_info.value.code == 2
    assert message in capsys.readouterr().err


def test_bulk_cooldown_rejects_non_awi_like_individual_route(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    awi_entry = _write_bulk_entry(notes, "processing", "target.md")
    uwi_entry = _write_bulk_uwi(notes, "processing", "question.md")
    commits: list[str] = []
    _patch_bulk_git(monkeypatch, commits)

    with pytest.raises(SystemExit) as individual:
        atk.main(
            ["wi", "return-to-inbox", "question.md", "--cooldown-days=3"],
            home=tmp_path,
            now=_FIXED_DT,
        )
    capsys.readouterr()

    with pytest.raises(SystemExit) as bulk_run:
        atk.main(
            [
                "wi",
                "return-to-inbox",
                "--all",
                "--target-repo=github.com/example/foo",
                "--status=all",
                "--yes",
                "--cooldown-days=3",
            ],
            home=tmp_path,
            now=_FIXED_DT,
        )

    assert bulk_run.value.code == individual.value.code
    assert "cooldown-days" in capsys.readouterr().err
    assert not commits
    assert awi_entry.is_file()
    assert uwi_entry.is_file()
    assert "cooldown_until" not in awi_entry.read_text(encoding="utf-8")
    assert "cooldown_until" not in uwi_entry.read_text(encoding="utf-8")
