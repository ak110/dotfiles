import datetime
import json
import os
import pathlib
import re
import types
import typing

import create_plan_files
import pytest
from agent_toolkit import atk
from agent_toolkit._atk import plans as _atk_plans
from agent_toolkit._plan import locations as _locations
from agent_toolkit._testing import git_repository
from agent_toolkit._testing import plan_fixture as _plan_fixture


def _fix_creation_clock(monkeypatch: pytest.MonkeyPatch, clock: str) -> None:
    instant = datetime.datetime.fromisoformat(clock)
    jst = datetime.timezone(datetime.timedelta(hours=9))

    class FixedDatetime(datetime.datetime):
        @classmethod
        def now(cls, tz: datetime.tzinfo | None = None) -> typing.Self:
            return cls.fromtimestamp(instant.timestamp(), tz or jst)

        def astimezone(self, tz: datetime.tzinfo | None = None) -> typing.Self:
            return super().astimezone(tz or jst)

    monkeypatch.setattr(create_plan_files, "datetime", types.SimpleNamespace(datetime=FixedDatetime, UTC=datetime.UTC))


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(
    1.0,
    reason=("実Gitの状態・履歴を使う結合境界。修正前Linux4並列全件計測の所有CPU最大0.400秒。"),
)
@pytest.mark.parametrize(
    ("clock", "option", "value", "stem", "saved_month", "recorded_date"),
    [
        ("2026-10-31T14:59:00+00:00", "--lane", "lane-02", "31-2359_process-wi_レーン02", "2026/10", "2026-10-31"),
        ("2026-12-31T14:59:00+00:00", "--lane", "lane-02", "31-2359_process-wi_レーン02", "2026/12", "2026-12-31"),
        ("2026-10-31T15:01:00+00:00", "--name", "計画", "01-0001_計画", "2026/11", "2026-11-01"),
    ],
)
def test_created_date_survives_edit_save_checkout_and_resave(
    repo: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: str,
    option: str,
    value: str,
    stem: str,
    saved_month: str,
    recorded_date: str,
) -> None:
    """命名と同時に確定した日付を、月年跨ぎの編集と取得後にも保持する。"""
    _fix_creation_clock(monkeypatch, clock)
    source = _source(repo, tmp_path)
    home = tmp_path / "home"
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="初期状態")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    assert (
        create_plan_files.main(
            [
                "--main-source",
                str(source),
                option,
                value,
                "--home",
                str(home),
                "--work-dir",
                str(repo),
            ]
        )
        == 0
    )
    main = _locations.working_plans_root(home) / f"{stem}.md"
    assert not (main.parent.parent / "wi-processing-lists").exists()
    record = main.with_suffix(".created.json")
    assert json.loads(record.read_text(encoding="utf-8")) == {"date": recorded_date}
    main.write_bytes(main.read_bytes() + "\n追記\n".encode())
    contents = {main.name: main.read_bytes()}

    def unavailable_creation(_path: pathlib.Path, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(_locations, "_creation_epoch", unavailable_creation)

    edited = datetime.datetime(2027, 2, 28, 12).timestamp()
    os.utime(main, (edited, edited))
    portable = f"$(atk config get private_notes)/plans/{saved_month}/{main.name}"
    assert _locations.to_portable_plan_file(main, private_notes=notes, home=home) == portable
    assert [entry["path"] for entry in _atk_plans.list_working_plans(home)] == [str(main)]
    with pytest.raises(SystemExit) as saved:
        atk.main(["plans", "commit", main.name, "--skip-push"], home=home)
    assert saved.value.code == 0
    assert not record.exists()
    saved_main = notes / "plans" / saved_month / main.name
    assert not (notes / "wi-processing-lists").exists()
    assert {path.name: path.read_bytes() for path in saved_main.parent.iterdir()} == contents
    assert _locations.resolve_plan_file(portable, private_notes=notes, home=home) == saved_main
    with pytest.raises(SystemExit) as checked_out:
        atk.main(["plans", "checkout", f"{saved_month}/{main.name}"], home=home)
    assert checked_out.value.code == 0
    assert json.loads(record.read_text(encoding="utf-8")) == {"date": recorded_date}
    os.utime(main, (edited, edited))
    assert _locations.to_portable_plan_file(main, private_notes=notes, home=home) == portable
    assert {name: (main.parent / name).read_bytes() for name in contents} == contents
    with pytest.raises(SystemExit) as resaved:
        atk.main(["plans", "commit", main.name, "--skip-push"], home=home)
    assert resaved.value.code == 0
    assert not record.exists()
    assert {path.name: path.read_bytes() for path in saved_main.parent.iterdir()} == contents


@pytest.mark.parametrize("section", ["実施内容", "検証", "進捗ログ"])
def test_document_template_accepts_freeform_sections(
    repo: pathlib.Path,
    tmp_path: pathlib.Path,
    section: str,
) -> None:
    source = _source(repo, tmp_path)
    content = source.read_text(encoding="utf-8")
    content += f"\n## {section}\n\n自由構成の内容\n"
    source.write_text(content, encoding="utf-8")
    home = tmp_path / "home"
    assert (
        create_plan_files.main(
            ["--main-source", str(source), "--name", "13-0217_自由構成", "--work-dir", str(repo), "--home", str(home)]
        )
        == 0
    )
    assert (home / ".claude" / "plans" / "13-0217_自由構成.md").is_file()
    assert not list((home / ".claude" / "wi-processing-lists").glob("*.md"))


def _make_repo(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo = tmp_path / "repo"
    repo.mkdir()
    git_repository.init_repository(repo)
    return repo


@pytest.fixture(name="repo")
def fixture_repo(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    return _make_repo(tmp_path, monkeypatch)


def _notes_with_wis(directory: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    notes = directory / "notes"
    (notes / "processing").mkdir(parents=True, exist_ok=True)
    for name in names:
        (notes / "processing" / name).write_text("---\ntype: awi\nsource: add-awi-by-user\n---\n# 要求\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))


def _source(repo: pathlib.Path, directory: pathlib.Path) -> pathlib.Path:
    main_source = directory / "main.md"
    main_source.write_text(_plan_fixture.wi_list_plan(repo=repo.resolve()), encoding="utf-8")
    return main_source


def test_creates_single_file_with_supplied_stem(repo: pathlib.Path, tmp_path: pathlib.Path) -> None:
    source = _source(repo, tmp_path)

    (path,) = create_plan_files.create_plan_files(source, "13-0217_計画保存先移行", home=tmp_path / "home", work_dir=repo)

    assert path == tmp_path / "home/.claude/plans/13-0217_計画保存先移行.md"
    assert path.is_file()
    assert not path.with_suffix(".created.json").exists()


def test_empty_plan_source_is_rejected_without_leaving_files(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "empty.md"
    source.write_text("   \n\t\n", encoding="utf-8")
    home = tmp_path / "home"
    args = ["--main-source", str(source), "--name", "13-0217_空原稿", "--home", str(home)]
    assert create_plan_files.main(args) == 1
    assert "計画メタ情報を解析できません" in capsys.readouterr().err or not list(home.rglob("*.md"))
    assert not list(home.rglob("*.md"))


@pytest.mark.parametrize("bom", [False, True])
def test_cli_accepts_bom_source_and_preserves_bytes(
    repo: pathlib.Path,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    bom: bool,
) -> None:
    """BOMの有無によらず計画を作成・構造チェックでき、原稿と本文中の文字を保持する。"""
    source = _source(repo, tmp_path)
    content = source.read_text(encoding="utf-8").replace("対象の公開契約を更新する。", "対象の公開\ufeff契約を更新する。", 1)
    original = (("\ufeff" if bom else "") + content).encode("utf-8")
    source.write_bytes(original)
    assert (
        create_plan_files.main(
            [
                "--source",
                str(source),
                "--name",
                "13-0217_BOM受理",
                "--home",
                str(tmp_path / "home"),
                "--work-dir",
                str(repo),
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    path = pathlib.Path(captured.out.strip())
    assert path.read_bytes() == original


def test_named_plan_name_rejects_naive_clock() -> None:
    with pytest.raises(ValueError, match="タイムゾーン"):
        create_plan_files.named_plan_name("計画", now=datetime.datetime(2026, 9, 18, 3, 34))


@pytest.mark.parametrize("lane", ["lane-2", "lane-002", "02", "lane-aa"])
def test_process_lane_plan_name_rejects_noncanonical_identifier(lane: str) -> None:
    with pytest.raises(ValueError, match="lane-NN"):
        create_plan_files.process_lane_plan_name(lane)


@pytest.mark.parametrize(("name", "stem"), [("計画", "18-2334_計画"), ("18-0334_計画", "18-0334_計画")])
def test_cli_name_gets_local_timestamp_only_when_bare(
    repo: pathlib.Path,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    stem: str,
) -> None:
    source = _source(repo, tmp_path)
    _fix_creation_clock(monkeypatch, "2026-09-18T23:34:00+09:00")
    args = ["--main-source", str(source), "--name", name, "--home", str(tmp_path / "home"), "--work-dir", str(repo)]
    assert create_plan_files.main(args) == 0
    assert pathlib.Path(capsys.readouterr().out.strip()).name == f"{stem}.md"


def test_adds_hex_suffix_only_after_collision(repo: pathlib.Path, tmp_path: pathlib.Path) -> None:
    plans = tmp_path / "home/.claude/plans"
    plans.mkdir(parents=True)
    (plans / "13-0217_計画.md").write_text("既存\n", encoding="utf-8")
    source = _source(repo, tmp_path)

    (path,) = create_plan_files.create_plan_files(source, "13-0217_計画", home=tmp_path / "home", work_dir=repo)

    assert re.fullmatch(r"13-0217_計画-[0-9a-f]+\.md", path.name)
    assert (plans / "13-0217_計画.md").read_text(encoding="utf-8") == "既存\n"


@pytest.mark.parametrize("saved_format", ["awi", "eight-section", "legacy"])
def test_cli_accepts_saved_plan_formats(repo: pathlib.Path, tmp_path: pathlib.Path, saved_format: str) -> None:
    source = tmp_path / "saved-format.md"
    content = {
        "awi": lambda: _plan_fixture.awi_plan(repo=repo.resolve()),
        "eight-section": lambda: _plan_fixture.eight_section_plan(repo=repo.resolve()),
        "legacy": lambda: _plan_fixture.single_file_plan(repo=repo.resolve()),
    }[saved_format]()
    source.write_text(content, encoding="utf-8")
    home = tmp_path / "home"

    result = create_plan_files.main(
        ["--main-source", str(source), "--name", "13-0217_自由形式", "--home", str(home), "--work-dir", str(repo)]
    )

    assert result == 0
    assert (home / ".claude" / "plans" / "13-0217_自由形式.md").is_file()


_CONVERSATION_ENVS = ("AGENT_TOOLKIT_OWNER_SESSION", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")


@pytest.mark.parametrize(
    ("environment", "owner"),
    [
        ({"CODEX_THREAD_ID": "codex-thread"}, "codex-thread"),
        ({"CLAUDE_CODE_SESSION_ID": "claude-session"}, "claude-session"),
        ({"AGENT_TOOLKIT_OWNER_SESSION": "owner-session", "CODEX_THREAD_ID": "delegate-thread"}, "owner-session"),
        ({"AGENT_TOOLKIT_OWNER_SESSION": "mcp-0123456789abcdef0123456789abcdef", "CODEX_THREAD_ID": "delegate-thread"}, None),
    ],
    ids=["codex-top-level", "claude-top-level", "delegate-with-owner", "process-root"],
)
def test_public_plan_create_owner_reaches_listing(
    repo: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    environment: dict[str, str],
    owner: str | None,
) -> None:
    for name in _CONVERSATION_ENVS:
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    home = tmp_path / "home"
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="初期状態")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    source = _source(repo, tmp_path)
    arguments = ["--main-source", str(source), "--name", "所有会話", "--home", str(home), "--work-dir", str(repo)]
    with pytest.raises(SystemExit) as created:
        atk.main(["run-script", "wi-processing-list-create", "--", *arguments], home=home)
    assert created.value.code == 0
    (main,) = _locations.working_lists_root(home, _locations.CREATION_DIRECTORY).glob("*_所有会話.md")

    capsys.readouterr()
    with pytest.raises(SystemExit) as listed:
        atk.main(["plans", "list"], home=home)
    assert listed.value.code == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert line.split("\t")[:2] == [str(main), owner or "なし"]


def test_write_temporary_closes_fd_and_unlinks_temp_on_fdopen_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[int] = []
    real_close = create_plan_files.os.close

    def _track_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    def _fail_fdopen(_fd: int, *_args: object, **_kwargs: object) -> object:
        raise OSError("fdopen failed")

    monkeypatch.setattr(create_plan_files.os, "close", _track_close)
    monkeypatch.setattr(create_plan_files.os, "fdopen", _fail_fdopen)

    with pytest.raises(OSError, match="fdopen failed"):
        create_plan_files._write_temporary(tmp_path, "14-0100_plan", ".md", b"# test\n")

    assert len(closed) == 1
    assert list(tmp_path.iterdir()) == []
