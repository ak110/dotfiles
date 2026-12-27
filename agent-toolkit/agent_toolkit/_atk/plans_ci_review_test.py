from __future__ import annotations

import os
import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import git_sync
from agent_toolkit._atk import plans_checkout as _plans_checkout
from agent_toolkit._atk import plans_commit as _plans_commit
from agent_toolkit._atk import review_table as _review_table
from agent_toolkit._atk.wi import background_sync
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import web_input as _wi_web_input
from agent_toolkit._plan import locations as _plan_file
from agent_toolkit._testing import git_repository, review_bodies
from agent_toolkit._testing.plans_support import (
    _SERIES_HEAD,
    _assert_guides_series_head_name,
    _clone_notes,
    _init_local_notes,
    _init_remote_notes,
    _isolate_state_directory,
)
from agent_toolkit._testing.review_table_support import repair_decision

__all__ = ["_isolate_state_directory"]


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(
    1.25,
    reason=("実Gitの状態・履歴を使う結合境界。修正前Linux4並列全件計測の所有CPU最大0.607秒。"),
)
@pytest.mark.parametrize("directory", ["plans", "wi-processing-lists"])
def test_ci_review_table_round_trip_commits_pushes_and_cleans(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, directory: _plan_file.PlanDirectory
) -> None:
    home = tmp_path / "home"
    notes = tmp_path / "private-notes"
    remote = tmp_path / "private-notes.git"
    clone = tmp_path / "private-notes-clone"
    _init_remote_notes(notes, remote)
    first_cause_oid = "0123456"
    second_cause_oid = "89abcde"
    name = f"ci-{first_cause_oid}.exec-review.tsv"
    working = home / ".claude" / directory / name
    working.parent.mkdir(parents=True)
    _review_table.init(working)
    _review_table.add(working, "1", "exec-review", "sample.py:1", "初回指摘", "仕様")

    monkeypatch.setattr(background_sync, "schedule", lambda _notes: None)
    first = _plans_commit.commit_plan(notes, str(working), home=home)
    assert background_sync.run(notes) is True

    saved_relative = pathlib.Path("ci") / name
    saved = notes / directory / saved_relative
    other_directory = "plans" if directory == "wi-processing-lists" else "wi-processing-lists"
    assert first["plan_file"] == saved_relative.as_posix()
    assert first.get("kind") == "ci-review"
    assert saved.is_file()
    assert not working.exists()
    assert git_repository.run_git(notes, "status", "--short").stdout == ""
    _clone_notes(remote, clone)
    assert (clone / directory / saved_relative).read_bytes() == saved.read_bytes()
    assert not (notes / other_directory / saved_relative).exists()

    assert _plans_checkout.checkout_plan(notes, str(saved), home=home) == (working,)
    assert _review_table.validate(working, require_responses=False) == 0
    record = review_bodies.similar_review_record(working, 1, 2)
    _review_table.record_decision(working, 1, repair_decision())
    _review_table.respond(
        working,
        "1",
        "exec-review",
        "sample.py:1",
        "初回指摘",
        review_bodies.response_body("修正済み"),
        "",
    )
    _review_table.add(
        working,
        "2",
        "exec-review",
        "sample.py:2",
        f"再帰失敗の指摘（原因コミット: {second_cause_oid}）",
        "仕様",
    )
    _review_table.record_decision(working, 2, repair_decision())
    _review_table.respond(
        working,
        "2",
        "exec-review",
        "sample.py:2",
        f"再帰失敗の指摘（原因コミット: {second_cause_oid}）",
        review_bodies.response_body("2回目の修正済み"),
        "",
    )
    assert _review_table.validate(working) == 0

    second = _plans_commit.commit_plan(notes, name, home=home)
    assert background_sync.run(notes) is True

    assert second["plan_file"] == saved_relative.as_posix()
    assert not working.exists()
    assert _plans_checkout.read_checkout_record(pathlib.Path(name), directory=directory, home=home) is None
    assert git_repository.run_git(notes, "status", "--short").stdout == ""
    git_repository.run_git(clone, "pull", "--ff-only")
    assert (clone / directory / saved_relative).read_bytes() == saved.read_bytes()
    assert not (notes / other_directory / saved_relative).exists()
    assert saved.read_text().count("exec-review") == 2
    assert saved.name == f"ci-{first_cause_oid}.exec-review.tsv"
    saved_record = saved.with_name(record.name)
    assert not record.exists()
    assert (clone / directory / saved_relative.with_name(record.name)).read_bytes() == saved_record.read_bytes()
    committed = git_repository.run_git(notes, "show", "--name-only", "--format=", "HEAD").stdout.split()
    assert committed == sorted(
        f"{directory}/{path.as_posix()}" for path in (saved_relative, saved_relative.with_name(record.name))
    )
    record_text = saved_record.read_text(encoding="utf-8")
    assert _plans_checkout.checkout_plan(notes, str(saved), home=home) == (working, record)
    assert record.read_text(encoding="utf-8") == record_text


@pytest.mark.parametrize(
    "name",
    [
        "ci-0123456789abcdef.exec-review.tsv",
        "ci-0123456789ABCDEF0123456789ABCDEF01234567.exec-review.tsv",
        "ci-0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef0.exec-review.tsv",
        "other-0123456789abcdef0123456789abcdef01234567.exec-review.tsv",
        "nested/ci-0123456789abcdef0123456789abcdef01234567.exec-review.tsv",
    ],
)
def test_commit_ci_review_rejects_noncanonical_working_name(tmp_path: pathlib.Path, name: str) -> None:
    notes = tmp_path / "private-notes"
    _init_local_notes(notes)

    with pytest.raises(_wi_web_input.WebInputError):
        _plans_commit.commit_plan(notes, name, home=tmp_path / "home")


def test_ci_review_name_errors_guide_series_head_format(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = tmp_path / "private-notes"
    _init_local_notes(notes)
    monkeypatch.setattr(_wi_sync, "ensure_environment", lambda _home: notes)

    for argv, prefix in (
        (["review-records", "commit", "ci-zz.exec-review.tsv", "--skip-push"], "ci-<"),
        (["review-records", "checkout", "ci/ci-zz.exec-review.tsv"], "ci/ci-<"),
    ):
        with pytest.raises(SystemExit) as exc_info:
            atk.main(argv, home=tmp_path / "home")
        assert exc_info.value.code != 0
        error = capsys.readouterr().err
        failure = next(line for line in error.splitlines() if line.startswith("失敗: "))
        next_step = next(line for line in error.splitlines() if line.startswith("次の操作: "))
        for text in (failure, next_step):
            _assert_guides_series_head_name(text)
            assert f"{prefix}{_SERIES_HEAD}" in text


def test_commit_ci_review_rejects_saved_change_after_checkout(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    notes = tmp_path / "private-notes"
    _init_local_notes(notes)
    name = "ci-fedcba9876543210fedcba9876543210fedcba98.exec-review.tsv"
    saved_relative = pathlib.Path("ci") / name
    saved = notes / _plan_file.NEW_PLANS_DIRECTORY / saved_relative
    saved.parent.mkdir(parents=True)
    _review_table.init(saved)
    git_repository.run_git(notes, "add", saved.relative_to(notes).as_posix())
    git_repository.run_git(notes, "commit", "-m", "add review")
    (working,) = _plans_checkout.checkout_plan(notes, saved_relative.as_posix(), home=home)
    _review_table.add(working, "1", "exec-review", "sample.py:1", "作業側", "詳細")
    _review_table.add(saved, "1", "exec-review", "sample.py:2", "保存側", "詳細")

    with pytest.raises(_wi_web_input.WebInputError, match="取得後に保存元") as exc_info:
        _plans_commit.commit_plan(notes, name, home=home)

    _assert_guides_series_head_name(exc_info.value.next_action)
    assert working.is_file()
    assert _plans_checkout.read_checkout_record(pathlib.Path(name)) is not None


def test_commit_ci_review_accepts_checked_out_saved_forty_character_name(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    notes = tmp_path / "private-notes"
    _init_local_notes(notes)
    name = "ci-fedcba9876543210fedcba9876543210fedcba98.exec-review.tsv"
    saved_relative = pathlib.Path("ci") / name
    saved = notes / _plan_file.NEW_PLANS_DIRECTORY / saved_relative
    saved.parent.mkdir(parents=True)
    _review_table.init(saved)
    git_repository.run_git(notes, "add", saved.relative_to(notes).as_posix())
    git_repository.run_git(notes, "commit", "-m", "add legacy review")
    (working,) = _plans_checkout.checkout_plan(notes, saved_relative.as_posix(), home=home)
    _review_table.add(working, "1", "exec-review", "sample.py:1", "保存済み表の更新", "詳細")

    result = _plans_commit.commit_plan(notes, name, home=home, skip_push=True)

    assert result["plan_file"] == saved_relative.as_posix()
    assert saved.read_bytes() != b""
    assert not working.exists()
    assert _plans_checkout.read_checkout_record(pathlib.Path(name)) is None


@pytest.mark.usefixtures("leaf_git_commands")
def test_ci_review_edit_returns_to_explicit_new_root(tmp_path: pathlib.Path) -> None:
    notes = tmp_path / "notes"
    home = tmp_path / "home"
    _init_local_notes(notes)
    relative = pathlib.Path("ci/ci-0123456.exec-review.tsv")
    old = notes / "plans" / relative
    saved = notes / "wi-processing-lists" / relative
    for path in (old, saved):
        path.parent.mkdir(parents=True)
        _review_table.init(path)
    before = old.read_bytes()
    with pytest.raises(_wi_web_input.WebInputError, match="同名の保存済み"):
        _plans_checkout.checkout_plan(notes, relative.as_posix(), home=home)

    (working,) = _plans_checkout.checkout_plan(notes, str(saved), home=home)
    assert working == _plan_file.working_plans_root(home).with_name("wi-processing-lists") / saved.name
    _review_table.add(working, "1", "exec-review", "sample.py:1", "指摘", "仕様")
    expected = working.read_bytes()
    saved.write_bytes(before + b"concurrent")
    with pytest.raises(_wi_web_input.WebInputError, match="取得後に保存元") as conflict:
        _plans_commit.commit_plan(notes, str(working), home=home, skip_push=True)
    assert str(working) in conflict.value.next_action
    assert str(_plan_file.working_plans_root(home) / working.name) not in conflict.value.next_action
    assert old.read_bytes() == before
    assert working.read_bytes() == expected
    saved.write_bytes(before)
    result = _plans_commit.commit_plan(notes, working.name, home=home, skip_push=True)

    assert result.get("kind") == "ci-review"
    assert result["paths"] == (f"wi-processing-lists/{relative.as_posix()}",)
    assert saved.read_bytes() == expected
    assert old.read_bytes() == before
    assert not working.exists()


@pytest.mark.skipif(os.name == "nt", reason="Windowsでのシンボリックリンク作成には追加権限が要る")
def test_ci_checkout_does_not_remove_dangling_working_link(tmp_path: pathlib.Path) -> None:
    notes = tmp_path / "notes"
    home = tmp_path / "home"
    _init_local_notes(notes)
    saved = notes / "wi-processing-lists/ci/ci-0123456.exec-review.tsv"
    saved.parent.mkdir(parents=True)
    _review_table.init(saved)
    working = _plan_file.working_plans_root(home).with_name("wi-processing-lists") / saved.name
    working.parent.mkdir(parents=True)
    target = working.with_name("missing")
    working.symlink_to(target)

    with pytest.raises(_wi_web_input.WebInputError, match="同名ファイル"):
        _plans_checkout.checkout_plan(notes, str(saved), home=home)

    assert working.readlink() == target
    assert saved.is_file()


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("directory", ["plans", "wi-processing-lists"])
def test_explicit_wi_review_save_keeps_other_work_and_retries_conflict(
    tmp_path: pathlib.Path, directory: _plan_file.PlanDirectory
) -> None:
    home = tmp_path / "home"
    notes = tmp_path / "private-notes"
    remote = tmp_path / "notes.git"
    _init_remote_notes(notes, remote)
    working = home / ".claude" / directory / "wi-b0529ce-20261207-171647-001.exec-review.tsv"
    working.parent.mkdir(parents=True)
    _review_table.init(working)
    other = working.with_name("wi-c012345-20261207-171647-001.exec-review.tsv")
    _review_table.init(other)
    record = review_bodies.similar_review_record(working, 1)
    content = record.read_bytes()
    saved = notes / directory / _plan_file.file_birth_date(working).strftime("%Y/%m") / working.name
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_bytes(b"conflict")
    with pytest.raises(_wi_web_input.WebInputError, match="異な"):
        _plans_commit.commit_plan(notes, str(working), home=home, skip_push=True)
    assert saved.read_bytes() == b"conflict"
    assert working.read_bytes() == b""
    assert record.read_bytes() == content
    saved.unlink()
    result = _plans_commit.commit_plan(notes, str(working), home=home, skip_push=True)
    assert result.get("kind") == "wi-review"
    assert not working.exists() and not record.exists()
    assert other.is_file()
    assert saved.read_bytes() == b""
    assert saved.with_name(record.name).read_bytes() == content
    assert git_repository.run_git(notes, "status", "--short").stdout == ""
    assert git_repository.run_git(notes, "rev-list", "--count", "@{u}..HEAD").stdout.strip() == "1"
    assert _plans_checkout.checkout_plan(notes, str(saved), home=home) == (working, record)
    assert working.read_bytes() == b"" and record.read_bytes() == content


def _checked_out_wi_review(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path, pathlib.Path]:
    home, notes = tmp_path / "home", tmp_path / "private-notes"
    _init_local_notes(notes)
    saved = notes / "plans/2020/01/wi-b0529ce-20200107-171647-001.exec-review.tsv"
    saved.parent.mkdir(parents=True)
    saved.write_bytes(b"saved")
    git_repository.commit_all(notes, "レビュー表を保存")
    (working,) = _plans_checkout.checkout_plan(notes, str(saved), home=home)
    return home, notes, saved, working


@pytest.mark.usefixtures("leaf_git_commands")
def test_wi_review_checkout_keeps_the_table_already_checked_out(tmp_path: pathlib.Path) -> None:
    home, notes, saved, working = _checked_out_wi_review(tmp_path)
    working.write_bytes(b"edited")
    with pytest.raises(_wi_web_input.WebInputError, match="作業先に同名ファイルがあります"):
        _plans_checkout.checkout_plan(notes, str(saved), home=home)
    assert working.read_bytes() == b"edited"


@pytest.mark.usefixtures("leaf_git_commands")
def test_wi_review_saved_in_an_earlier_month_is_updated_in_place(tmp_path: pathlib.Path) -> None:
    home, notes, saved, working = _checked_out_wi_review(tmp_path)
    working.write_bytes(b"edited")
    _plans_commit.commit_plan(notes, str(working), home=home, skip_push=True)
    assert saved.read_bytes() == b"edited"
    assert list(notes.glob(f"plans/*/*/{saved.name}")) == [saved]


def test_removed_sibling_is_committed_when_the_previous_save_stopped_before_the_commit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    notes = tmp_path / "private-notes"
    _init_local_notes(notes)
    working = home / ".claude" / "plans" / "ci-0123456.exec-review.tsv"
    sibling = working.with_name("ci-0123456.similar-review.md")
    working.parent.mkdir(parents=True)
    _review_table.init(working)
    sibling.write_text("類似", encoding="utf-8")
    _plans_commit.commit_plan(notes, str(working), home=home, skip_push=True)
    saved = notes / "plans" / "ci" / working.name
    assert set(_plans_checkout.checkout_plan(notes, str(saved), home=home)) == {working, sibling}
    sibling.unlink()

    def stop(*_args: object, **_options: object) -> None:
        raise RuntimeError("止まった")

    with monkeypatch.context() as patched:
        patched.setattr(git_sync, "commit_and_push", stop)
        with pytest.raises(RuntimeError, match="止まった"):
            _plans_commit.commit_plan(notes, str(working), home=home, skip_push=True)
    _plans_commit.commit_plan(notes, str(working), home=home, skip_push=True)

    assert not git_repository.git_output(notes, "status", "--porcelain")
    assert git_repository.git_output(notes, "ls-files", "plans/ci").splitlines() == [f"plans/ci/{working.name}"]
