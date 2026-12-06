import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config, config_repositories
from agent_toolkit._atk.wi import listing, snapshot
from agent_toolkit._common import session_state
from agent_toolkit._testing import git_repository
from agent_toolkit.atk_test import _make_subprocess_fake, _setup_notes, _write_awi_file


def _register_circuit(tmp_path, monkeypatch, owner):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", owner)
    assert session_state.update_state(owner, session_state.set_process_wi_invoked)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    with pytest.raises(SystemExit) as result:
        atk.main(
            [
                "wi",
                "list",
                "--skip-pull",
                "--count",
                "--configured-repos",
                "--snapshot-output",
                str(tmp_path / "baseline.json"),
            ],
            home=tmp_path,
        )
    assert result.value.code == 0


@pytest.mark.parametrize(
    ("first_configured", "handoff"),
    [(False, None), (True, None), (False, "target"), (True, "target"), (True, "configured")],
)
@pytest.mark.parametrize("failure", [None, "snapshot", "source", "directory"])
def test_single_lane_list_preserves_start_of_circuit(tmp_path, monkeypatch, capsys, first_configured, handoff, failure):
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, commit_message="WIの隔離保存先")
    repo = "github.com/example/foo"
    repository = config.ConfiguredRepository(repo, tmp_path, tmp_path / ".git")
    monkeypatch.setattr(config, "resolve_configured_repositories", lambda **_kwargs: (repository,))
    session = "single-lane-start"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    assert session_state.update_state(session, session_state.set_process_wi_invoked)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    held = _write_awi_file(notes, "20261124-085010-001.md")
    original = held.read_text(encoding="utf-8")
    held.write_text(original.replace("state: inbox", "state: hold"), encoding="utf-8")

    outside = _write_awi_file(notes, "20261124-085010-003.md", target_repo="github.com/example/outside")

    def list_candidates(configured, output=None, *, success=True):
        target = "--configured-repos" if configured else f"--target-repo={repo}"
        options = ["--snapshot-output", str(output)] if output is not None else []
        with pytest.raises(SystemExit) as result:
            atk.main(["wi", "list", "--skip-pull", "--count", "--status=processable", target, *options], home=tmp_path)
        assert (result.value.code == 0) is success

    with monkeypatch.context() as first_list:

        def fail_write(*_args):
            raise OSError("テスト用の保存失敗")

        if failure == "directory":
            first_list.setattr(snapshot, "_claim_start", fail_write)
        elif failure == "snapshot":
            first_list.setattr(snapshot, "atomic_write", fail_write)
        elif failure == "source":
            write = snapshot.atomic_write

            def fail_source(path, data):
                if path.name == "source.json":
                    fail_write()
                write(path, data)

            first_list.setattr(snapshot, "atomic_write", fail_source)
        list_candidates(first_configured)

    sources = snapshot.progress_sources(session)
    if failure not in {"directory", "snapshot", "source"}:
        (row,) = sources.values()
        assert snapshot.read(pathlib.Path(row["path"])) == {(repo, held.name), ("github.com/example/outside", outside.name)}
    else:
        assert "保存できない" in capsys.readouterr().err
    held.write_text(original, encoding="utf-8")
    new_name = "20261124-085010-002.md"
    new = _write_awi_file(notes, new_name)
    new.write_text(
        new.read_text(encoding="utf-8").replace("state: inbox", "state: inbox\nmerge_branch: test"),
        encoding="utf-8",
    )
    listing_copy = tmp_path / "for-delegate.json"
    list_candidates(not first_configured)
    if handoff is not None:
        broken = failure in {"directory", "snapshot", "source"}
        if broken:
            listing_copy.write_text("以前の出力", encoding="utf-8")
        list_candidates(handoff == "configured", listing_copy, success=not broken)
        if broken:
            assert listing_copy.read_text(encoding="utf-8") == "以前の出力"
        else:
            expected = {(repo, held.name)}
            if handoff == "target":
                expected.add(("github.com/example/outside", outside.name))
            assert snapshot.read(listing_copy) == expected
    assert snapshot.progress_sources(session) == sources
    git_repository.commit_all(notes, "WIを確定")
    {"session_id": session, "cwd": str(tmp_path)}
    if failure in {"directory", "snapshot", "source"}:
        assert listing.progress_new_wis(session) is None
        return
    rows = listing.progress_new_wis(session)
    assert rows is not None and {row.filename for row in rows} == {new_name}


@pytest.mark.parametrize("destination", ["develop", "maintenance", "feature/work"])
def test_new_wis_survive_branch_registration_during_the_same_conversation(tmp_path, monkeypatch, destination):
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, commit_message="WIの隔離保存先")
    repo = "github.com/example/foo"
    configured = (config.ConfiguredRepository(repo, tmp_path, tmp_path / ".git"),)
    monkeypatch.setattr(config, "resolve_configured_repositories", lambda **_kwargs: configured)
    old = _write_awi_file(notes, "20261124-085010-001.md")
    session = "register-while-resident"
    _register_circuit(tmp_path, monkeypatch, session)
    saved = snapshot.progress_sources(session)
    originals = {row["path"]: pathlib.Path(row["path"]).read_bytes() for row in saved.values()}
    configured = tuple(
        config.ConfiguredRepository(repo, tmp_path, tmp_path / ".git", branch=branch, default_branch="develop")
        for branch in ("develop", "maintenance")
    )
    settings = config_repositories.BranchSettings(("develop", "maintenance"), "develop", {})
    monkeypatch.setattr(config, "repository_branch_settings", lambda **_kwargs: {repo: settings})
    names = {"develop": "20261124-085011-001.md", "maintenance": "20261124-085011-002.md"}
    for branch, name in names.items():
        item = _write_awi_file(notes, name)
        item.write_text(
            item.read_text(encoding="utf-8").replace("state: inbox", f"state: inbox\ntarget_branch: {branch}"),
            encoding="utf-8",
        )
    outside = _write_awi_file(notes, "20261124-085011-003.md", target_repo="github.com/example/outside")
    git_repository.commit_all(notes, "WIを確定")
    rows = listing.progress_new_wis(session)
    assert rows is not None and {row.filename for row in rows} == set(names.values())
    assert old.name not in {row.filename for row in rows} and outside.name not in {row.filename for row in rows}
    rows = listing.progress_new_wis(session, targets=frozenset({(repo, destination)}))
    assert rows is not None
    expected = {names[destination]} if destination in names else set(names.values())
    assert {row.filename for row in rows} == expected
    assert snapshot.progress_sources(session) == saved
    assert {path: pathlib.Path(path).read_bytes() for path in originals} == originals


def test_removed_branch_is_unobservable_and_cannot_be_acknowledged_as_no_new_wis(tmp_path, monkeypatch):
    _setup_notes(tmp_path)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    repo = "github.com/example/foo"
    configured = (config.ConfiguredRepository(repo, tmp_path, tmp_path / ".git", branch="develop"),)
    monkeypatch.setattr(config, "resolve_configured_repositories", lambda **_kwargs: configured)
    settings = config_repositories.BranchSettings(("develop",), "develop", {})
    monkeypatch.setattr(config, "repository_branch_settings", lambda **_kwargs: {repo: settings})
    session = "removed-baseline-branch"
    _register_circuit(tmp_path, monkeypatch, session)
    configured = (config.ConfiguredRepository(repo, tmp_path, tmp_path / ".git", branch="maintenance"),)
    assert listing.progress_new_wis(session) is None
    progress = listing.progress_wi_snapshot(session, track_merges=True, include_current=True)
    assert progress is not None and progress.new_wis is None
    assert all(value in (progress.baseline_error or "") for value in (repo, "develop", "maintenance", "手動照合"))


def test_own_processing_wis_are_not_new_wis(tmp_path, monkeypatch):
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, commit_message="WIの隔離保存先")
    repo = "github.com/example/foo"
    repository = config.ConfiguredRepository(repo, tmp_path, tmp_path / ".git")
    monkeypatch.setattr(config, "resolve_configured_repositories", lambda **_kwargs: (repository,))
    session = "processing-new-wis"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    assert session_state.update_state(session, session_state.set_process_wi_invoked)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)

    def run(*args: str) -> None:
        with pytest.raises(SystemExit) as result:
            atk.main(["wi", *args], home=tmp_path)
        assert result.value.code == 0

    run("list", "--skip-pull", "--count", "--configured-repos", "--snapshot-output", str(tmp_path / "baseline.json"))
    names = tuple(f"20261124-085010-00{number}.md" for number in range(1, 4))
    for name in names:
        _write_awi_file(notes, name)
    git_repository.commit_all(notes, "着手前のWIを確定")
    run("start-processing", *names[:2], f"--target-repo={repo}")
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", session)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "direct-delegate")
    run("start-processing", names[2], f"--target-repo={repo}")
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)

    assert listing.progress_new_wis(session) == ()

    outside = "20261124-085011-001.md"
    _write_awi_file(notes, outside)
    git_repository.commit_all(notes, "別のWIを確定")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "other-session")
    run("start-processing", outside, f"--target-repo={repo}")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    run("return-to-inbox", names[2], f"--target-repo={repo}")

    progress = listing.progress_wi_snapshot(session)
    assert progress is not None and progress.new_wis is not None
    assert {row.filename for row in progress.new_wis} == {names[2]}
    (reason,) = progress.unconfirmed["new_wi"]
    assert outside in reason and "着手記録を照合できない" in reason


@pytest.mark.parametrize("source", ["implement", "process-wi"])
def test_new_merge_stays_pending_until_adoption(tmp_path, monkeypatch, source):
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, commit_message="WIの隔離保存先")
    repo = "github.com/example/foo"
    repository = config.ConfiguredRepository(repo, tmp_path, tmp_path / ".git")
    monkeypatch.setattr(config, "resolve_configured_repositories", lambda **_kwargs: (repository,))
    session = "pending-merge"
    _register_circuit(tmp_path, monkeypatch, session)
    item = _write_awi_file(notes, "20261124-085011-004.md", source=source)
    raw = item.read_text(encoding="utf-8").replace(f"source: {source}\n", f"source: {source}\nmerge_branch: feature/test\n")
    item.write_text(raw, encoding="utf-8")
    git_repository.commit_all(notes, "着手前のWIを確定")
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "start-processing", item.name, f"--target-repo={repo}"], home=tmp_path)
    assert listing.progress_new_wis(session) == ()
    tracked = listing.progress_new_wis(session, track_merges=True)
    assert tracked is not None and [row.filename for row in tracked] == [item.name] and tracked[0].merge_pending == "processing"

    adopted = item.read_text(encoding="utf-8").replace("state: processing", "state: adopted")
    item.write_text(adopted, encoding="utf-8")
    git_repository.commit_all(notes, "採用を確定")
    assert listing.progress_new_wis(session, track_merges=True) == ()
