"""atk commandsの契約を検証する。"""

from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import short_operations
from agent_toolkit._atk.loop import message_box
from agent_toolkit._common.private_notes import PRIVATE_NOTES_ENV
from agent_toolkit._testing.atk_support import _assert_review_table_recovery_error, _isolate_agent_and_managed_temp_environment
from agent_toolkit._testing.message_box_support import clone

__all__ = ["_isolate_agent_and_managed_temp_environment"]


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ("wi show 20260101-000000-001.md", True),
        ("agents list", True),
        ("wi process-loop status", True),
        ("agents list --watch", False),
        ("agents logs --follow", False),
        ("agents wait", False),
        ("wi wait --timeout 60", False),
        ("wi process-loop run", False),
        ("wi process-loop dotfiles-candidate --json", False),
        ("wi process-loop tell --status msg-1 --wait 5", False),
        ("wi process-loop tell --status msg-1 --wait=5", False),
        ("agents start --arguments {}", False),
        ("agents send-message --arguments {}", False),
        ("agents kill --arguments {}", False),
        ("agents stop --arguments {}", False),
        ("agents transfer-ownership --arguments {}", False),
        ("agents effort up", False),
        ("agents list --wat", False),
        ("agents start-submit --arguments {}", True),
        ("agents start-status --arguments {}", True),
        ("config set process_loop_service true", False),
        ("config update", False),
        ("config get process_loop_service", True),
        ("wi answer", False),
        ("wi add --target-repo .", False),
        ("wi add --body-file=body.md", True),
        ("wi add --type=uwi --question-file question.md", True),
        ("wi edit 20260101-000000-001.md", False),
        ("wi edit 20260101-000000-001.md --body-file body.md", True),
        ("wi edit 20260101-000000-001.md --cooldown-until=", True),
        ("wi adopt --all --target-repo .", False),
        ("wi adopt --al --target-repo .", False),
        ("wi adopt --all --yes --target-repo .", True),
        ("wi adopt 20260101-000000-001.md", True),
        ("wi show --all", True),
        ("wi process-loop candidates --all", True),
        ("wi", True),
        ("wi add --help", True),
        ("wi unknown-operation", False),
        ("wi glatasks check", False),
        ("wi process-loop glatasks", False),
        ("serve", False),
        ("run-skill process-wi", False),
        ("", False),
    ],
)
def test_only_short_operations_defer_all_imports(arguments: str, expected: bool) -> None:
    assert short_operations.defers_all_imports(arguments.split()) is expected


def test_process_loop_commands_only_accept_the_current_orchestrator(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """オーケストレーターの会話でない呼出元からのhandoffは拒む。  pyfltr: allow-comment

    停止中のスーパーバイザーへのstopは何もしない。
    """
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "not-the-orchestrator")
    note = tmp_path / "handoff.md"
    note.write_text("引き継ぎ", encoding="utf-8")
    for argv, code, expected in (
        (["status"], 0, "では停止"),
        (["handoff", "--file", str(note)], 2, "今のオーケストレーターのセッションだけ"),
        (["stop"], 0, "このホストのスーパーバイザーは止まっている"),
    ):
        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "process-loop", *argv], home=tmp_path)
        assert exc_info.value.code == code
        captured = capsys.readouterr()
        assert expected in captured.out + captured.err

    supervisor = tmp_path / "state" / "agent-toolkit" / "process-loop" / "supervisor"
    assert not (supervisor / "handoff.json").exists()
    assert not (tmp_path / "private-notes").exists()


def test_tell_reaches_the_shared_box_only_from_a_user_conversation(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """ユーザーの会話からのtellはprivate-notesの共有の受付へ届き、委譲先（オーケストレーター・担当）からのtellは拒む。

    pyfltr: allow-comment
    """
    notes = clone(tmp_path, "host")
    monkeypatch.setenv(PRIVATE_NOTES_ENV, str(notes))
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "process-loop", "tell", "lane-01を打ち切る"], home=tmp_path)
    assert exc_info.value.code == 0
    assert "private-notesへpushした" in capsys.readouterr().out
    assert [raw["text"] for raw in message_box.read_messages(notes).values()] == ["lane-01を打ち切る"]

    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "supervisor")
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wi", "process-loop", "tell", "委譲先からの伝言"], home=tmp_path)
    assert exc_info.value.code == 2
    assert "ユーザーが起動したセッションだけ" in capsys.readouterr().err
    assert len(message_box.read_messages(notes)) == 1


def test_review_table_subcommands_are_public() -> None:
    parser = atk._build_parser()  # noqa: SLF001
    for subcommand in ("init", "add", "respond", "show", "validate"):
        argv = ["review-table", subcommand, "review.tsv"]
        if subcommand == "add":
            argv.extend(
                [
                    "--round=1",
                    "--track=exec-review",
                    "--level=詳細",
                    "--location-file=location.txt",
                    "--issue-file=issue.txt",
                ]
            )
        elif subcommand == "respond":
            argv.extend(
                [
                    "--track=exec-review",
                    "--location-file=location.txt",
                    "--issue-file=issue.txt",
                    "--response-file=response.txt",
                ]
            )
        args = parser.parse_args(argv)
        assert args.command == "review-table"
        assert args.review_table_subcommand == subcommand


def test_public_review_table_validate_rejects_unanswered_rows(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "review.tsv"
    path.write_text(
        "\t".join(
            json.dumps(value, ensure_ascii=False)
            for value in ("1", "implementation-review", "位置", "指摘", "詳細", "", "", "")
        )
        + "\n",
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as structural_exc_info:
        atk.main(["review-table", "validate", "--allow-unanswered", str(path)])
    assert structural_exc_info.value.code == 0
    assert "成功: 構造を検証した" in capsys.readouterr().out

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["review-table", "validate", str(path)])

    assert exc_info.value.code == 1
    assert "未応答" in capsys.readouterr().err


def test_public_review_table_show_accepts_compat_track(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "review.tsv"
    raw = (
        "\t".join(
            json.dumps(value, ensure_ascii=False)
            for value in ("1", "implementation-review", "位置", "指摘", "詳細", "", "", "")
        )
        + "\n"
    )
    path.write_text(raw, encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["review-table", "show", str(path), "--track=implementation-review"])

    assert exc_info.value.code == 0
    assert capsys.readouterr().out == f"1\t{raw}"


def test_public_review_table_validate_rejects_whitespace_around_stored_track(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "review.tsv"
    path.write_text(
        "\t".join(
            json.dumps(value, ensure_ascii=False) for value in ("1", " independent ", "位置", "指摘", "詳細", "yes", "修正", "")
        )
        + "\n",
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc_info:
        atk.main(["review-table", "validate", "--allow-unanswered", str(path)])

    assert exc_info.value.code == 1
    assert "trackが正規値ではない" in capsys.readouterr().err


def test_public_review_table_add_requires_track_and_shows_choices(
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = atk._build_parser()  # noqa: SLF001
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["review-table", "add", "review.tsv", "--round=1", "--level=詳細", "位置", "指摘"])
    assert exc_info.value.code == 2
    error = capsys.readouterr().err
    assert "--track" in error
    assert "exec-review" in error
    assert "plan-review" not in error
    assert "implementation-review" not in error
    assert "plan-conformance" not in error
    assert "independent" not in error


def test_public_review_table_invalid_column_count_error_explains_recovery(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "review.tsv"
    path.write_text(
        "\t".join(
            json.dumps(value, ensure_ascii=False)
            for value in ("1", "plan-conformance", "旧重大度", "位置", "指摘", "詳細", "", "", "")
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["review-table", "validate", "--allow-unanswered", str(path)])
    assert exc_info.value.code == 1
    _assert_review_table_recovery_error(capsys.readouterr().err)


@pytest.mark.parametrize("subcommand", ["respond", "add"])
def test_public_review_table_mutations_reject_old_column_count_with_recovery(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    subcommand: str,
) -> None:
    """公開CLIの応答と追加も旧列数を拒否し、移行に必要な情報を示す。"""
    path = tmp_path / "review.tsv"
    path.write_text(
        "\t".join(
            json.dumps(value, ensure_ascii=False)
            for value in ("1", "plan-conformance", "旧重大度", "位置", "指摘", "詳細", "", "", "")
        )
        + "\n",
        encoding="utf-8",
    )
    location_file = tmp_path / "location.txt"
    issue_file = tmp_path / "issue.md"
    response_file = tmp_path / "response.md"
    location_file.write_text("位置", encoding="utf-8")
    issue_file.write_text("指摘", encoding="utf-8")
    response_file.write_text("修正", encoding="utf-8")
    argv = ["review-table", subcommand, str(path)]
    if subcommand == "respond":
        argv.extend(
            [
                "--track=exec-review",
                f"--location-file={location_file}",
                f"--issue-file={issue_file}",
                f"--response-file={response_file}",
            ]
        )
    else:
        argv.extend(
            [
                "--round=2",
                "--track=exec-review",
                "--level=詳細",
                f"--location-file={location_file}",
                f"--issue-file={issue_file}",
            ]
        )

    with pytest.raises(SystemExit) as exc_info:
        atk.main(argv)

    assert exc_info.value.code == 1
    _assert_review_table_recovery_error(capsys.readouterr().err)
