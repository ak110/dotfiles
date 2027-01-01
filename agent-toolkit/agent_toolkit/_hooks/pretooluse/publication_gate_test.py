import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config, config_repositories
from agent_toolkit._atk.wi import listing, snapshot
from agent_toolkit._common import session_state
from agent_toolkit._testing import git_repository
from agent_toolkit.atk_test import _setup_notes, _write_awi_file, _write_uwi_file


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
    _write_uwi_file(notes, new_name, answer="案Aを採用する。")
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
    expected_names = () if failure in {"directory", "snapshot", "source"} else (new_name,)
    assert listing.newly_answered_uwis(session) == expected_names


def test_answered_uwis_survive_branch_registration_during_the_same_conversation(tmp_path, monkeypatch):
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, commit_message="WIの隔離保存先")
    repo = "github.com/example/foo"
    configured = (config.ConfiguredRepository(repo, tmp_path, tmp_path / ".git"),)
    monkeypatch.setattr(config, "resolve_configured_repositories", lambda **_kwargs: configured)
    _write_uwi_file(notes, "20261124-085010-001.md", answer="開始前の回答。")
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
        item = _write_uwi_file(notes, name, answer="案Aを採用する。")
        item.write_text(
            item.read_text(encoding="utf-8").replace("state: inbox", f"state: inbox\ntarget_branch: {branch}"),
            encoding="utf-8",
        )
    _write_uwi_file(notes, "20261124-085011-003.md", target_repo="github.com/example/outside", answer="対象外の回答。")
    git_repository.commit_all(notes, "WIを確定")
    assert listing.newly_answered_uwis(session) == tuple(sorted(names.values()))
    assert snapshot.progress_sources(session) == saved
    assert {path: pathlib.Path(path).read_bytes() for path in originals} == originals


def test_answered_uwis_are_not_reported_after_the_initial_branch_is_removed(tmp_path, monkeypatch):
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, commit_message="WIの隔離保存先")
    repo = "github.com/example/foo"
    configured = (config.ConfiguredRepository(repo, tmp_path, tmp_path / ".git", branch="develop"),)
    monkeypatch.setattr(config, "resolve_configured_repositories", lambda **_kwargs: configured)
    settings = config_repositories.BranchSettings(("develop",), "develop", {})
    monkeypatch.setattr(config, "repository_branch_settings", lambda **_kwargs: {repo: settings})
    session = "removed-baseline-branch"
    _register_circuit(tmp_path, monkeypatch, session)
    name = "20261124-085010-001.md"
    _write_uwi_file(notes, name, answer="案Aを採用する。")
    git_repository.commit_all(notes, "回答を保存")
    assert listing.newly_answered_uwis(session) == (name,)
    configured = (config.ConfiguredRepository(repo, tmp_path, tmp_path / ".git", branch="maintenance"),)
    assert listing.newly_answered_uwis(session) == ()


def test_processing_uwis_are_not_reported_until_returned(tmp_path, monkeypatch):
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, commit_message="WIの隔離保存先")
    repo = "github.com/example/foo"
    repository = config.ConfiguredRepository(repo, tmp_path, tmp_path / ".git")
    monkeypatch.setattr(config, "resolve_configured_repositories", lambda **_kwargs: (repository,))
    session = "processing-answered-uwis"
    _register_circuit(tmp_path, monkeypatch, session)

    def run(*args: str) -> None:
        with pytest.raises(SystemExit) as result:
            atk.main(["wi", *args, f"--target-repo={repo}"], home=tmp_path)
        assert result.value.code == 0

    own, other = (f"20261124-085010-00{number}.md" for number in (1, 2))
    for name in (own, other):
        _write_uwi_file(notes, name, answer="案Aを採用する。")
    git_repository.commit_all(notes, "回答を保存")
    run("start-processing", own)
    assert listing.newly_answered_uwis(session) == (other,)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "other-session")
    run("start-processing", other)
    assert listing.newly_answered_uwis(session) == ()
    run("return-to-inbox", other)
    assert listing.newly_answered_uwis(session) == (other,)
