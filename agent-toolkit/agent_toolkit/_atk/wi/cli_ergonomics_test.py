import json
import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import filters, frontmatter
from agent_toolkit._atk.wi.mutations import dependencies
from agent_toolkit._testing import git_repository, wi_entry_files


def test_parse_and_resolve_comma_separated_states() -> None:
    assert filters.parse_state_filter("inbox,hold") == "inbox,hold"
    assert filters.resolve_states(["inbox,hold"]) == ("inbox", "hold")
    assert filters.resolve_states("processable,hold") == ("inbox", "processing", "hold")


def test_list_accepts_comma_separated_state_filter(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="init")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    wi_entry_files.write_awi(notes, "20261201-000000-001.md", state="inbox", target_repo="github.com/example/repo")
    wi_entry_files.write_awi(notes, "20261201-000000-002.md", state="hold", target_repo="github.com/example/repo")
    wi_entry_files.write_awi(notes, "20261201-000000-003.md", state="adopted", target_repo="github.com/example/repo")
    with pytest.raises(SystemExit) as result:
        atk.main(
            ["wi", "list", "--state=inbox,hold", "--target-repo=github.com/example/repo", "--summary-only", "--skip-pull"],
            home=tmp_path,
        )
    assert result.value.code == 0
    lines = [json.loads(line)["filename"] for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert lines == ["20261201-000000-001.md", "20261201-000000-002.md"]


def test_bulk_rm_accepts_state_alias_with_all(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="init")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    p_inbox = wi_entry_files.write_awi(notes, "20261201-000000-001.md", state="inbox", target_repo="github.com/example/repo")
    p_hold = wi_entry_files.write_awi(notes, "20261201-000000-002.md", state="hold", target_repo="github.com/example/repo")
    git_repository.commit_all(notes, "seed")
    with pytest.raises(SystemExit) as result:
        atk.main(
            ["wi", "rm", "--all", "--state=inbox", "--target-repo=github.com/example/repo", "--yes", "--skip-pull"],
            home=tmp_path,
        )
    assert result.value.code == 0
    assert not p_inbox.exists()
    assert p_hold.exists()


def test_set_dependencies_add_and_remove_preserve_existing(tmp_path: pathlib.Path) -> None:
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="init")
    wi_entry_files.write_awi(notes, "20261201-000000-001.md", target_repo="github.com/example/repo")
    wi_entry_files.write_awi(notes, "20261201-000000-002.md", target_repo="github.com/example/repo")
    target = wi_entry_files.write_awi(
        notes,
        "20261201-000000-003.md",
        target_repo="github.com/example/repo",
        depends_on=("20261201-000000-001.md",),
    )
    git_repository.commit_all(notes, "seed")
    dependencies.set_entry_dependencies(
        notes,
        filename="20261201-000000-003.md",
        add_depends_on=("20261201-000000-002.md",),
        target_repo="github.com/example/repo",
    )
    parsed = frontmatter.parse_frontmatter(target.read_text(encoding="utf-8"))
    assert parsed is not None
    assert parsed[0]["depends_on"] == ["20261201-000000-001.md", "20261201-000000-002.md"]
    dependencies.set_entry_dependencies(
        notes,
        filename="20261201-000000-003.md",
        remove_depends_on=("20261201-000000-001.md",),
        target_repo="github.com/example/repo",
    )
    parsed = frontmatter.parse_frontmatter(target.read_text(encoding="utf-8"))
    assert parsed is not None
    assert parsed[0]["depends_on"] == ["20261201-000000-002.md"]


def test_detail_aliases_and_new_subcommands_parse() -> None:
    parser = atk._build_parser()
    add_args = parser.parse_args(["wi", "add", "--detail", "--body-file", "a.md"])
    assert add_args.detailed is True
    edit_args = parser.parse_args(["wi", "edit", "20261201-000000-001.md", "--detailed", "--body-file", "a.md"])
    assert edit_args.detail is True
    lane_args = parser.parse_args(["lane", "list"])
    assert lane_args.lane_subcommand == "list"


def test_state_and_status_unification_edge_cases(tmp_path: pathlib.Path) -> None:
    from agent_toolkit._atk.wi import cli as wi_cli

    notes = git_repository.init_repository(tmp_path / "notes", commit_message="init")
    parser = atk._build_parser()
    bulk_args = parser.parse_args(["wi", "hold", "--all", "--status=active", "--state=adopted", "--target-repo=github.com/a/b"])
    wi_cli.prepare_args(bulk_args, parser)
    assert bulk_args.status == ["active", "adopted"]
    single_args = parser.parse_args(["wi", "hold", "20261201-000000-001.md", "--status=processing"])
    wi_cli.prepare_args(single_args, parser)
    wi_cli.validate_args(single_args)
    assert single_args.state == "processing"
    bad_single = parser.parse_args(["wi", "hold", "20261201-000000-001.md", "--status=active"])
    wi_cli.prepare_args(bad_single, parser)
    with pytest.raises(SystemExit) as bad_exit:
        wi_cli.validate_args(bad_single)
    assert bad_exit.value.code == 2
    assert notes.is_dir()


def test_lane_list_returns_json(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as result:
        atk.main(["lane", "list"], home=tmp_path)
    assert result.value.code == 0
    payload = json.loads(capsys.readouterr().out)
    assert "records" in payload and "errors" in payload


def test_open_state_and_metadata_only_are_read_only_spellings(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="init")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    repo = "github.com/example/repo"
    path = wi_entry_files.write_awi(notes, "20261201-000000-001.md", state="hold", target_repo=repo)
    wi_entry_files.write_awi(notes, "20261201-000000-002.md", state="adopted", target_repo=repo)

    def run(*arguments: str) -> tuple[int | str | None, str]:
        with pytest.raises(SystemExit) as result:
            atk.main(["wi", *arguments], home=tmp_path)
        return result.value.code, capsys.readouterr().out

    options = (f"--target-repo={repo}", "--skip-pull")
    active = run("list", "--state=active", *options)
    assert run("list", "--state=open", *options) == active
    assert "20261201-000000-001.md" in active[1] and "20261201-000000-002.md" not in active[1]
    assert run("rm", "--all", "--yes", "--state=open", *options)[0] == 2
    assert path.exists()

    code, shown = run("show", path.name, "--meta", *options)
    parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert code == 0 and parsed is not None
    assert "state: hold" in shown and f"target_repo: {repo}" in shown
    assert parsed[1].strip() not in shown


def test_read_commands_accept_guessed_repository_and_all_states(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="init")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    repo, other = "github.com/example/repo", "github.com/example/other"
    wi_entry_files.write_awi(notes, "20261201-000000-001.md", state="inbox", target_repo=repo)
    wi_entry_files.write_awi(notes, "20261201-000000-002.md", state="adopted", target_repo=repo)
    wi_entry_files.write_awi(notes, "20261201-000000-003.md", state="inbox", target_repo=other)
    git_repository.commit_all(notes, "seed")
    baseline = tmp_path / "baseline.json"
    baseline.write_text("[]", encoding="utf-8")

    def run(*arguments: str) -> tuple[int | str | None, str]:
        with pytest.raises(SystemExit) as result:
            atk.main([*arguments], home=tmp_path)
        return result.value.code, capsys.readouterr().out

    for command in (
        ("wi", "list", "--jsonl", "--skip-pull"),
        ("wi", "show", "--all", "--skip-pull"),
        ("wi", "grep", ".", "--summary-only", "--skip-pull"),
        ("wi", "wait", f"--new-since={baseline}", "--timeout=0"),
    ):
        expected = run(*command, "--target-repo", repo)
        assert expected[0] == 0 and "20261201-000000-003.md" not in expected[1], command
        for guessed in (("--repo", repo), (f"--repo={repo}",), ("--repository", repo), (f"--repository={repo}",)):
            assert run(*command, *guessed) == expected, (command, guessed)
    both = run("wi", "list", "--jsonl", "--skip-pull", f"--repo={repo}", f"--repository={other}")
    assert both[0] == 0 and "20261201-000000-001.md" in both[1] and "20261201-000000-003.md" in both[1]

    listed = ("wi", "list", "--jsonl", "--skip-pull", f"--repo={repo}")
    assert "20261201-000000-002.md" in run(*listed, "--all")[1]
    assert run(*listed, "--all") == run(*listed, "--state=all")
    for option in ("--state=inbox", "--status=inbox"):
        assert run(*listed, "--all", option) == run(*listed, "--state=inbox")


@pytest.mark.parametrize("option", ["--repo", "--repository"])
def test_guessed_repository_is_accepted_only_by_read_commands(option: str) -> None:
    parser = atk._build_parser()
    name, repo = "20261201-000000-001.md", "github.com/example/repo"
    assert parser.parse_args(["status", option, repo]).target_repo == repo
    for command in (
        ("add", "--body-file=x.md"),
        ("edit", name),
        ("rm", name, "--yes"),
        ("adopt", name),
        ("reject", name),
        ("hold", name),
        ("start-processing", name),
        ("return-to-inbox", name),
        ("set-dependencies", name),
    ):
        parser.parse_args(["wi", *command, "--target-repo", repo])
        with pytest.raises(SystemExit) as rejected:
            parser.parse_args(["wi", *command, option, repo])
        assert rejected.value.code == 2, command
