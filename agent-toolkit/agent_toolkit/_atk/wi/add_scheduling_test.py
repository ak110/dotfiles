# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

# pylint: disable=protected-access,subprocess-run-check

import datetime
import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import add as add_module
from agent_toolkit._atk.wi import frontmatter, lease, readiness
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._testing.wi_add_support import _cmd_add_args, _patch_cmd_add_operations, _run_public_add
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_sync_stub import disable_git_sync
from agent_toolkit.atk_test import _FIXED_DT, _setup_notes


def test_add_operation_does_not_infer_plan_file_from_body(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = tmp_path / "private-notes"
    (notes / "2024" / "01").mkdir(parents=True)
    plan = tmp_path / "plan.md"
    plan.write_text("# plan\n", encoding="utf-8")
    disable_git_sync(monkeypatch)

    generated = add_module.add_entries(
        notes,
        messages=[f"対象計画ファイル: `{plan}`"],
        target_repo="github.com/example/repo",
        source=None,
        now=_FIXED_DT,
    )

    content = (notes / "2024" / "01" / generated[0]).read_text(encoding="utf-8")
    parsed = frontmatter.parse_frontmatter(content)
    assert parsed is not None
    assert "queue_schedule" not in parsed[0]
    assert "plan_file" not in parsed[0]


def test_add_operation_records_top_level_dependencies(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = tmp_path / "private-notes"
    (notes / "2024" / "01").mkdir(parents=True)
    disable_git_sync(monkeypatch)

    generated = add_module.add_entries(
        notes,
        messages=["本文"],
        target_repo="github.com/example/repo",
        source=None,
        now=_FIXED_DT,
        depends_on=("first.md", "second.md"),
    )

    parsed = frontmatter.parse_frontmatter((notes / "2024" / "01" / generated[0]).read_text(encoding="utf-8"))
    assert parsed is not None
    assert parsed[0]["depends_on"] == ["first.md", "second.md"]


def test_add_warns_for_missing_dependency_and_keeps_registering(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    monkeypatch.setattr(add_module, "resolve_add_target", lambda _value: ("github.com/example/repo", None))
    disable_git_sync(monkeypatch)

    _run_public_add(
        _cmd_add_args(tmp_path, "---\nkind: feature\n---\n本文", depends_on=["absent.md"]), notes, _FIXED_DT, tmp_path
    )

    captured = capsys.readouterr()
    generated = sorted(path.name for path in notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md") if path.suffix == ".md")
    assert len(generated) == 1
    marker, warning, next_action, end_marker = captured.err.splitlines()
    assert marker == '<atk-auto source="wi-missing-dependency" kind="warn">'
    assert warning == f"警告: {generated[0]}のdepends_onが参照するabsent.mdは取り込み先に実在しません"
    assert next_action.startswith("次の操作: 登録は完了した。")
    assert "atk wi set-dependencies" in next_action
    assert end_marker == "</atk-auto>"
    assert "成功: 1件をinboxへ投入した" in captured.out


def test_add_does_not_warn_for_existing_dependency(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = _setup_notes(tmp_path)
    (notes / "2024" / "01").mkdir(parents=True, exist_ok=True)
    (notes / "2024" / "01" / "present.md").write_text("---\nstate: inbox\ntype: awi\n---\n\n本文\n", encoding="utf-8")
    monkeypatch.setattr(add_module, "resolve_add_target", lambda _value: ("github.com/example/repo", None))
    disable_git_sync(monkeypatch)

    _run_public_add(
        _cmd_add_args(tmp_path, "---\nkind: feature\n---\n本文", depends_on=["present.md"]), notes, _FIXED_DT, tmp_path
    )

    assert capsys.readouterr().err == ""


def test_add_cli_dependencies_are_validated_and_normalized(tmp_path: pathlib.Path) -> None:
    inbox = tmp_path / "2024" / "01"
    inbox.mkdir(parents=True)

    assert add_module.normalize_dependencies(["first", "first.md", "second.md"], inbox) == (  # pylint: disable=protected-access  # noqa: SLF001
        "first.md",
        "second.md",
    )
    with pytest.raises(SystemExit) as exc_info:
        add_module.normalize_dependencies(["../outside"], inbox)  # pylint: disable=protected-access  # noqa: SLF001
    assert exc_info.value.code == 2


def test_add_rejects_dependencies_for_uwi(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    _setup_notes(tmp_path)
    body_path = tmp_path / "body.md"
    body_path.write_text("確認しますか？", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        atk.main(
            [
                "wi",
                "add",
                "--target-repo",
                "github.com/example/repo",
                "--type=uwi",
                "--question-type=yes-no",
                "--depends-on",
                "awi.md",
                "--body-file",
                str(body_path),
            ],
            home=tmp_path,
            now=_FIXED_DT,
        )

    assert exc_info.value.code == 1
    assert "--type=awiでのみ" in capsys.readouterr().err


@pytest.mark.parametrize("deadline", [None, "2026-01-02T03:04:05Z", "2026-01-02T12:04:05+09:00"])
def test_public_add_cooldown_first_save_and_readiness(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], deadline: str | None
) -> None:
    """公開CLIの複数本文が初回から同じ期限を持ち、期限ちょうどに着手可能となる。"""
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    args = _cmd_add_args(tmp_path, "1件目")
    second = tmp_path / "second.md"
    second.write_text("2件目", encoding="utf-8")
    argv = ["wi", "add", "--target-repo", args.target_repo, "--body-file", args.body_file[0], "--body-file", str(second)]
    if deadline is not None:
        argv.extend(("--cooldown-until", deadline, "--cooldown-reason", "上流の公開待ち"))
    with pytest.raises(SystemExit) as finished:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)
    assert finished.value.code == 0
    paths = sorted(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
    assert len(paths) == 2
    expected = datetime.datetime.fromisoformat(deadline).isoformat() if deadline else None
    for path in paths:
        parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
        assert parsed is not None
        assert parsed[0].get("cooldown_until") == expected
        assert parsed[0].get("cooldown_reason") == ("上流の公開待ち" if deadline else None)
    output = capsys.readouterr().out
    shown = datetime.datetime.fromisoformat(deadline).astimezone().isoformat() if deadline else "なし"
    assert f"cooldown_until: {shown}" in output
    assert ("cooldown_reason: 上流の公開待ち" in output) == bool(deadline)
    boundary = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC)
    names = tuple(path.name for path in paths)
    for delta in (-1, 0, 1):
        result = readiness.calculate_readiness(notes, args.target_repo, now=boundary + datetime.timedelta(seconds=delta))
        assert result.ready == (() if deadline and delta < 0 else names)
        assert result.cooldown_pending == (names if deadline and delta < 0 else ())


def test_public_add_legacy_confirmation_is_saved_without_blocking_readiness(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    args = _cmd_add_args(tmp_path, "---\nconfirmation: required\n---\n\n本文\n")
    with pytest.raises(SystemExit) as finished:
        atk.main(
            ["wi", "add", "--target-repo", args.target_repo, "--body-file", args.body_file[0]], home=tmp_path, now=_FIXED_DT
        )
    assert finished.value.code == 0
    (path,) = notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
    parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    assert "confirmation" not in parsed[0]
    result = readiness.calculate_readiness(notes, args.target_repo)
    assert result.ready == (path.name,)


@pytest.mark.parametrize("deadline", ["", "not-a-date", "2026-01-02", "2026-01-02T03:04:05"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_public_add_rejects_invalid_cooldown_without_saving(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], deadline: str, dry_run: bool
) -> None:
    """期限の空・構文不正・timezone欠落は通常投入とdry-runの双方で拒否する。"""
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    args = _cmd_add_args(tmp_path, "本文")
    argv = ["wi", "add", "--target-repo", args.target_repo, "--body-file", args.body_file[0], "--cooldown-until", deadline]
    argv.extend(("--cooldown-reason", "上流の公開待ち"))
    if dry_run:
        argv.append("--dry-run")
    with pytest.raises(SystemExit) as failed:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)
    assert failed.value.code != 0
    assert "cooldown" in capsys.readouterr().err
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize("reserved_key", ["type", "target_commit", "queue_schedule"])
@pytest.mark.parametrize("entrypoint", ["cli", "dry-run", "web"])
def test_registration_rejects_reserved_metadata_before_any_save(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reserved_key: str,
    entrypoint: str,
) -> None:
    from agent_toolkit._atk.serve import wi_operations  # pylint: disable=import-outside-toplevel

    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    args = _cmd_add_args(tmp_path, "正常本文")
    invalid = f"---\n{reserved_key}: forged\n---\n\n拒否対象本文\n"
    if entrypoint == "web":
        with pytest.raises(WebInputError, match=reserved_key) as rejected:
            wi_operations.Operations(notes).add(["正常本文", invalid], entry_type="awi", target_repo=args.target_repo)
        assert rejected.value.next_action
    else:
        second = tmp_path / "reserved.md"
        second.write_text(invalid, encoding="utf-8")
        argv = [
            "wi",
            "add",
            "--target-repo",
            args.target_repo,
            "--body-file",
            args.body_file[0],
            "--body-file",
            str(second),
        ]
        if entrypoint == "dry-run":
            argv.append("--dry-run")
        with pytest.raises(SystemExit) as rejected_cli:
            atk.main(argv, home=tmp_path, now=_FIXED_DT)
        assert rejected_cli.value.code != 0
        assert reserved_key in capsys.readouterr().err
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize("mode", ["uwi", "batch"])
def test_public_add_rejects_cooldown_for_unsupported_mode(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    """UWIとbatchには期限オプションを適用しない。"""
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    args = _cmd_add_args(tmp_path, "本文")
    argv = ["wi", "add", "--body-file", args.body_file[0], "--cooldown-until", "2026-01-02T03:04:05Z"]
    argv.extend(("--cooldown-reason", "上流の公開待ち"))
    argv.extend(["--batch"] if mode == "batch" else ["--type=uwi", "--question-type=yes-no", "--target-repo", args.target_repo])
    with pytest.raises(SystemExit) as failed:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)
    assert failed.value.code != 0
    assert "cooldown" in capsys.readouterr().err
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("reason_args", [[], ["--cooldown-reason", " "]])
def test_public_add_rejects_cooldown_without_reason(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dry_run: bool,
    reason_args: list[str],
) -> None:
    """解除の契機の無い期限は保存せず、作業で解ける条件の代わりの操作を示す。  pyfltr: allow-comment"""
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    args = _cmd_add_args(tmp_path, "本文")
    argv = ["wi", "add", "--target-repo", args.target_repo, "--body-file", args.body_file[0]]
    argv += ["--cooldown-until", "2026-01-02T03:04:05Z", *reason_args, *(["--dry-run"] if dry_run else [])]
    with pytest.raises(SystemExit) as failed:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)
    assert failed.value.code != 0
    err = capsys.readouterr().err
    assert "--cooldown-reason" in err
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


def test_public_add_rejects_reason_without_deadline(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    args = _cmd_add_args(tmp_path, "本文")
    argv = ["wi", "add", "--target-repo", args.target_repo, "--body-file", args.body_file[0], "--cooldown-reason", "理由"]
    with pytest.raises(SystemExit) as failed:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)
    assert failed.value.code != 0
    assert "--cooldown-reason" in capsys.readouterr().err
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


def test_public_add_hold_saves_awi_outside_readiness(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    args = _cmd_add_args(tmp_path, "本文")
    with pytest.raises(SystemExit) as finished:
        atk.main(
            ["wi", "add", "--target-repo", args.target_repo, "--body-file", args.body_file[0], "--hold"],
            home=tmp_path,
            now=_FIXED_DT,
        )
    assert finished.value.code == 0
    (path,) = notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
    parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    assert parsed[0]["state"] == "hold"
    assert "hold_record" not in parsed[0] and lease.KEY not in parsed[0]
    assert "成功: 1件をholdへ保存した" in capsys.readouterr().out
    assert path.name not in readiness.calculate_readiness(notes, args.target_repo).ready


@pytest.mark.parametrize("agent", [False, True], ids=["human", "agent"])
def test_public_add_start_processing_saves_awi_already_owned_by_the_caller(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], agent: bool
) -> None:
    """保存と同時に着手した項目はprocessingで所有を持ち、着手した会話が所有を控える。  pyfltr: allow-comment"""
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    if agent:
        monkeypatch.setenv("CLAUDECODE", "1")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-start")
        monkeypatch.setattr(lease, "_supervisor_id", lambda: None)
    args = _cmd_add_args(tmp_path, "# 既存の処理結果を確認する\n\n## 反映内容と反映先\n\n今の条件で照合する。\n")
    argv = ["wi", "add", "--target-repo", args.target_repo, "--body-file", args.body_file[0], "--start-processing"]
    with pytest.raises(SystemExit) as finished:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)
    assert finished.value.code == 0
    (path,) = notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
    parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    assert parsed[0]["state"] == "processing"
    owner = lease.Owner.parse(parsed[0][lease.KEY])
    assert owner is not None
    assert owner.acquired == _FIXED_DT.astimezone(datetime.UTC).replace(microsecond=0)
    assert owner.host == lease.host_name()
    if agent:
        assert (owner.kind, owner.session) == (lease.Kind.CONVERSATION, "session-start")
        assert lease.held("session-start", notes) == {path.name: owner.id}
    else:
        assert owner.kind is lease.Kind.USER
    assert "成功: 1件を保存して着手（processing）した" in capsys.readouterr().out


@pytest.mark.parametrize(
    "extra",
    [["--hold"], ["--type=uwi", "--question-type=yes-no"], ["--batch"]],
    ids=["with-hold", "uwi", "batch"],
)
def test_public_add_start_processing_rejects_other_initial_states_and_kinds(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    args = _cmd_add_args(tmp_path, "確認しますか？")
    argv = ["wi", "add", "--target-repo", args.target_repo, "--body-file", args.body_file[0], "--start-processing", *extra]
    with pytest.raises(SystemExit) as finished:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)
    assert finished.value.code != 0
    assert "--start-processing" in capsys.readouterr().err
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--type=uwi", "--question-type=yes-no"], "--holdは--type=awiでのみ"),
        (["--process-wi-timing", "this-run"], "--holdは--process-wi-timingと併用できません"),
        (["--batch"], "通常の投入へ--holdを付けて"),
    ],
)
def test_public_add_hold_rejects_unsupported_combinations(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], extra: list[str], message: str
) -> None:
    _setup_notes(tmp_path)
    args = _cmd_add_args(tmp_path, "確認しますか？")
    with pytest.raises(SystemExit) as finished:
        atk.main(
            ["wi", "add", "--target-repo", args.target_repo, "--body-file", args.body_file[0], "--hold", *extra],
            home=tmp_path,
            now=_FIXED_DT,
        )
    assert finished.value.code == 2
    assert message in capsys.readouterr().err


def test_public_add_hold_in_process_wi_warns_and_keeps_hold(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    args = _cmd_add_args(tmp_path, "# 既存の処理結果を確認する\n\n## 反映内容と反映先\n\n今の条件で照合する。\n")
    with pytest.raises(SystemExit) as finished:
        atk.main(
            ["wi", "add", "--target-repo", args.target_repo, "--body-file", args.body_file[0], "--hold", "--source=process-wi"],
            home=tmp_path,
            now=_FIXED_DT,
        )
    assert finished.value.code == 0
    err = capsys.readouterr().err
    assert "保留として保存する" in err
    assert "この実行の対象には加えない" in err
    (saved,) = notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
    assert "state: hold" in saved.read_text(encoding="utf-8")
