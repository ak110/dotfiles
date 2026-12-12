"""`atk`のコマンド木全体のヘルプ契約を検証する。"""

from __future__ import annotations

import argparse
import ast
import pathlib
import re
import shlex
from collections.abc import Iterator

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import tool_commands
from agent_toolkit._agents_server.wait_exit import WaitExit
from agent_toolkit._atk import help_text as _atk_help
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._common import wait_schedule
from agent_toolkit._testing import cli_examples


def test_agents_help_matches_mcp_and_cli_operations(capsys: pytest.CaptureFixture[str]) -> None:
    directory = pathlib.Path(__file__).parent / "_agents_server"
    registered = {
        keyword.value.value
        for source in ("mcp_tools.py", "mcp_session_tools.py")
        for node in ast.walk(ast.parse((directory / source).read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "tool"
        for keyword in node.keywords
        if keyword.arg == "name" and isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, str)
    }
    cli = {name.removeprefix("atk agents ") for name, _, _ in _walk_commands() if name.startswith("atk agents ")}
    assert {"start", "send_message", "kill", "stop"} <= registered
    assert cli == {"wait", "notify", "list", "show", "logs", "effort", "exit-session", *tool_commands.TOOLS}
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "--help"])
    output = capsys.readouterr()
    assert not output.err
    assert "agents_server" in output.out
    assert "atk run-script cost-metrics -- --only mcp --since YYYY-MM-DD" in output.out
    assert all(name in output.out for name in registered - cli | cli)


def test_info_reports_current_environment_without_creating_config(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "config.json"
    monkeypatch.setattr(atk._config_cmd, "_config_file_path", lambda: config)  # pylint: disable=protected-access

    atk.main(["info"])

    output = capsys.readouterr().out
    assert f"作業ディレクトリ: {tmp_path}" in output
    assert "plugin version (plugin.json): " in output
    assert "設定ファイル候補:" not in output
    assert f"設定ファイル: {config}（未作成）" in output
    assert not config.exists()


def _walk_commands() -> Iterator[tuple[str, argparse.ArgumentParser, str | None]]:
    root = atk._build_parser()  # pylint: disable=protected-access
    yield "atk", root, None
    pending = [("atk", root)]
    while pending:
        parent_name, parent = pending.pop(0)
        for action in parent._actions:  # pylint: disable=protected-access
            if not isinstance(action, argparse._SubParsersAction):  # pylint: disable=protected-access
                continue
            summaries = {
                choice.dest: choice.help
                for choice in action._choices_actions  # pylint: disable=protected-access
            }
            seen: set[argparse.ArgumentParser] = set()
            for name, child in action.choices.items():
                if child in seen:
                    continue
                seen.add(child)
                command = f"{parent_name} {name}"
                yield command, child, summaries[name]
                pending.append((command, child))


def test_every_command_has_summary_and_description() -> None:
    commands = list(_walk_commands())

    assert len(commands) == len(_atk_help.HELP) + 1
    for command, parser, summary in commands:
        assert parser.description, command
        if command != "atk":
            assert summary, command


def test_every_command_has_copyable_examples() -> None:
    for command, parser, _summary in _walk_commands():
        assert parser.epilog is not None, command
        assert "実行例:" in parser.epilog, command
        assert "```" not in parser.epilog, command
        examples = parser.epilog.split("実行例:\n\n", maxsplit=1)[1].split("\n\n", maxsplit=1)[0]
        assert all(line.startswith("  ") for line in examples.splitlines()), command


def test_help_examples_match_real_command_parsers() -> None:
    parsers: dict[str, argparse.ArgumentParser] = {}
    for command, parser, _summary in _walk_commands():
        assert parser.epilog is not None
        for line, example in cli_examples.help_examples(parser.epilog):
            cli_examples.validate_example(example, source=f"{command} --help:{line}", parsers=parsers)


def test_help_examples_do_not_use_personal_paths_or_fixed_wi_names() -> None:
    fixed_wi = re.compile(r"(?<![0-9])[0-9]{8}-[0-9]{6}-[0-9]{3}(?![0-9])")
    fixed_review_value = re.compile(r"--(?:head|reviewed-head|row-id)(?:=| )(?=[0-9a-f])")
    for command, parser, _summary in _walk_commands():
        assert parser.epilog is not None, command
        for line, example in cli_examples.help_examples(parser.epilog):
            assert "/home/" not in example and fixed_wi.search(example) is None, (command, line, example)
            assert "--target-repo=github.com/ak110/" not in example, (command, line, example)
            assert fixed_review_value.search(example) is None, (command, line, example)


def test_synthetic_output_is_not_validated_as_an_example() -> None:
    epilog = (
        "実行例:\n\n  atk wi show <WIのファイル名>\n\n"
        "合成の出力例（現在の値ではない）:\n\n  atk unrelated output\n\n"
        "実値の取得:\n\n  atk wi list --state=all --summary-only\n"
    )
    assert [command for _, command in cli_examples.help_examples(epilog)] == [
        "atk wi show <WIのファイル名>",
        "atk wi list --state=all --summary-only",
    ]


def test_help_example_invalid_inputs_are_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    for epilog in (
        "実行例:\n\n  atk wi list --type unsupported-choice",
        "実行例:\n\n  atk agents show session-1 --unknown-option 16000",
        "実行例:\n\n  atk plans checkout",
    ):
        with monkeypatch.context() as patch:
            patch.setitem(_atk_help.HELP["atk wi list"], "epilog", epilog)
            with pytest.raises(AssertionError, match="--help"):
                test_help_examples_match_real_command_parsers()


@pytest.mark.parametrize(
    "argv, expected",
    [
        (["agents", "show", "session-a", "session-b"], "session_id"),
        (["wi", "list", "extra-positional"], "なし"),
    ],
)
def test_extra_positionals_report_the_accepted_positionals(
    argv: list[str], expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as rejected:
        atk._build_parser().parse_args(argv)  # pylint: disable=protected-access
    assert rejected.value.code == 2
    diagnostic = capsys.readouterr().err
    assert "余った位置引数:" in diagnostic
    assert f"が受け取る位置引数は{expected}" in diagnostic
    assert "区切り記号" not in diagnostic


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["review-table"],
        ["review-audit"],
        ["lane"],
        ["worktree-stash"],
        ["trial-worktree"],
        ["config", "temporary"],
        ["wi", "process-loop"],
    ],
)
def test_command_without_subcommand_prints_help(
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    try:
        atk.main(argv)
    except SystemExit as exited:
        assert exited.code == 0

    captured = capsys.readouterr()
    assert "位置引数:" in captured.out
    assert captured.err == ""


def test_wi_grep_rejects_conflicting_search_modes(capsys: pytest.CaptureFixture[str]) -> None:
    """Python正規表現の明示と固定文字列の同時指定を検索前に拒否する。"""
    with pytest.raises(SystemExit) as rejected:
        atk.main(["wi", "grep", "-E", "-F", "alpha|beta"])
    assert rejected.value.code == 2
    diagnostic = capsys.readouterr().err
    assert "-E" in diagnostic
    assert "-F" in diagnostic


def test_every_argument_has_help() -> None:
    for command, parser, _summary in _walk_commands():
        for action in parser._actions:  # pylint: disable=protected-access
            if isinstance(action, argparse._SubParsersAction):  # pylint: disable=protected-access
                continue
            assert action.help is not None, (command, action.dest)


# test-copy-contract: 全コマンドの実formatter出力で英語usageの日本語化と、引数・子コマンドの有無に応じた節の表示を検査する。
def test_help_sections_and_builtin_help_are_japanese() -> None:
    for command, parser, _summary in _walk_commands():
        help_text = parser.format_help()
        assert "使い方: " in help_text, command
        assert "オプション:" in help_text, command
        assert "このヘルプを表示して終了する" in help_text, command
        assert "usage: " not in help_text, command
        assert "options:" not in help_text, command
        assert "positional arguments:" not in help_text, command
        if any(
            isinstance(action, argparse._SubParsersAction)  # pylint: disable=protected-access
            or (not action.option_strings and action.dest != argparse.SUPPRESS)
            for action in parser._actions  # pylint: disable=protected-access
        ):
            assert "位置引数:" in help_text, command
        if any(isinstance(action, argparse._SubParsersAction) for action in parser._actions):  # pylint: disable=protected-access
            assert "実行するサブコマンド" in help_text, command


def _sample_value(action: argparse.Action) -> str:
    if action.choices:
        return str(next(iter(action.choices)))
    returns_int = getattr(action.type, "__annotations__", {}).get("return") in (int, "int")
    return "1" if action.type in (int, float) or returns_int else "value"


def _required_arguments(parser: argparse.ArgumentParser) -> tuple[list[str], argparse.ArgumentParser]:
    arguments: list[str] = []
    for action in parser._actions:  # pylint: disable=protected-access
        if isinstance(action, argparse._SubParsersAction):  # pylint: disable=protected-access
            if action.required:
                name, child = next(iter(action.choices.items()))
                child_arguments, target = _required_arguments(child)
                arguments.extend((name, *child_arguments))
                return arguments, target
            continue
        value = _sample_value(action)
        if action.option_strings:
            if action.required:
                option = next(option for option in action.option_strings if option.startswith("--"))
                arguments.extend((option, value))
            continue
        if action.nargs not in ("?", "*"):
            arguments.append(value)
    for group in parser._mutually_exclusive_groups:  # pylint: disable=protected-access
        if not group.required:
            continue
        action = group._group_actions[0]  # pylint: disable=protected-access
        value = _sample_value(action)
        option = next(option for option in action.option_strings if option.startswith("--"))
        arguments.extend((option, value))
    return arguments, parser


def test_every_subcommand_rejects_unsupported_argument_with_accepted_options(
    capsys: pytest.CaptureFixture[str],
) -> None:
    for command, parser, _summary in _walk_commands():
        if command == "atk":
            continue
        arguments, target = _required_arguments(parser)
        if any(
            action.nargs == argparse.REMAINDER
            for action in target._actions  # pylint: disable=protected-access
        ):
            continue
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args([*arguments, "--unsupported"])

        assert exc_info.value.code == 2, command
        error = capsys.readouterr().err
        assert error.startswith(f"使い方: {target.prog}"), command
        options = sorted(
            option
            for action in target._actions  # pylint: disable=protected-access
            if action.help != argparse.SUPPRESS
            for option in action.option_strings
            if option.startswith("--") and option != "--help"
        )
        accepted = "・".join(options) if options else "なし"
        assert f"解釈できない引数: --unsupported。{target.prog}が受理するオプションは{accepted}" in error, command


def test_subcommand_trailing_options_use_registered_actions(capsys: pytest.CaptureFixture[str]) -> None:
    checked = 0
    for command, parser, _summary in _walk_commands():
        if command == "atk":
            continue
        arguments, target = _required_arguments(parser)
        if any(isinstance(action, argparse._SubParsersAction) for action in target._actions):  # pylint: disable=protected-access
            continue
        required_exclusive_choices = {
            id(action)
            for group in target._mutually_exclusive_groups  # pylint: disable=protected-access
            if group.required
            for action in group._group_actions  # pylint: disable=protected-access
        }
        flags = [
            name
            for action in target._actions  # pylint: disable=protected-access
            if action.nargs == 0 and id(action) not in required_exclusive_choices
            for name in action.option_strings
            if name.startswith("--") and name != "--help"
        ]
        if not flags:
            continue
        for action in target._actions:  # pylint: disable=protected-access
            if not action.option_strings and action.nargs == "?":
                arguments.append(_sample_value(action))
        parsed = parser.parse_args([*arguments, "--", flags[0]])
        assert not capsys.readouterr().err

        if not any(action.nargs in ("*", "+", argparse.REMAINDER) for action in target._actions):  # pylint: disable=protected-access
            expected = parser.parse_args([*arguments, flags[0]])
            assert vars(parsed) == vars(expected), command
            checked += 1
    assert checked > 5
    for argv in (["agents", "logs", "--", "sample", "--follow"],):
        parsed = atk._build_parser().parse_args(argv)  # pylint: disable=protected-access
        assert parsed.follow is True
        assert not capsys.readouterr().err


def test_consumed_and_forwarded_options_keep_their_meaning(capsys: pytest.CaptureFixture[str]) -> None:
    parser = atk._build_parser()  # pylint: disable=protected-access
    assert parser.parse_args(["agents", "show", "--", "--max-bytes"]).session_id == "--max-bytes"
    parsed = parser.parse_args(["run-script", "writing-check-dash", "--", "--max-bytes", "100"])
    assert "--max-bytes" in parsed.script_args
    assert not capsys.readouterr().err
    with pytest.raises(SystemExit):
        parser.parse_args(["agents", "show", "--", "session-1", "--unknown"])
    assert "位置が誤っています" not in capsys.readouterr().err
    with pytest.raises(SystemExit) as extra:
        parser.parse_args(["agents", "show", "--", "session-1", "extra-positional"])
    assert extra.value.code == 2
    capsys.readouterr()


# test-copy-contract: 実argvのinfo -- --helpをparserへ渡し、後置helpの受理・終了0・stdout表示・stderrなしを検査する。
def test_separator_before_help_displays_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as accepted:
        atk._build_parser().parse_args(["info", "--", "--help"])  # pylint: disable=protected-access
    assert accepted.value.code == 0
    output = capsys.readouterr()
    assert "使い方: atk info" in output.out
    assert not output.err


def test_trailing_options_preserve_repeatable_arguments_and_supplied_namespace() -> None:
    parser = _atk_help.GuidedSubcommandParser()
    parser.add_argument("path")
    parser.add_argument("--tag", action="append")
    namespace = argparse.Namespace(existing="keep")
    result = parser.parse_args(["--tag", "first", "--", "path", "--tag", "second"], namespace)
    assert result is namespace
    assert result.tag == ["first", "second"]
    assert result.existing == "keep"


# test-copy-contract: COLUMNS=60で実formatterを動かし、オプション名とref識別子が途中で分割されない折返し結果を検査する。
def test_wrapped_help_keeps_identifiers_intact(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COLUMNS", "60")
    commands = {command: parser for command, parser, _summary in _walk_commands()}

    mq_add_help = commands["atk wi add"].format_help()
    assert "--question-type" in mq_add_help
    assert "--target-repo" in mq_add_help
    assert "--dry-run" in mq_add_help
    worktree_stash_help = commands["atk worktree-stash"].format_help()
    assert "refs/worktree/<ラベル>" in worktree_stash_help


@pytest.mark.parametrize(
    "environment",
    [
        {"CLAUDECODE": "1", "CLAUDE_CODE_PROMPT_CACHE_TTL": "1h"},
        {"CLAUDECODE": "1", "CLAUDE_CODE_PROMPT_CACHE_TTL": "5m"},
        {"CLAUDE_CODE_PROMPT_CACHE_TTL": "1h"},
        {"CLAUDECODE": "1", "CLAUDE_CODE_PROMPT_CACHE_TTL": "1h", "AGENT_TOOLKIT_DELEGATED_SESSION": "1"},
        {"CLAUDECODE": "1", "CLAUDE_CODE_PROMPT_CACHE_TTL": "1h", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"},
    ],
    ids=["ttl-1h", "ttl-5m", "unknown-host", "delegated-session", "foreground-only"],
)
def test_agents_wait_help_states_own_limit_and_standalone_invocation(
    monkeypatch: pytest.MonkeyPatch, environment: dict[str, str]
) -> None:
    """`atk agents wait`の公開説明が、各条件で実装が導く待機上限の秒数を示す。

    説明の上限が実装と異なると、待機する主体が上限の無い待機と判断して外側の`timeout`とパイプで包み、
    自前の上限より先に待機を打ち切るうえ、続行の判定に使う終了コードを覆い隠す。
    """
    for name in (
        "CLAUDECODE",
        "CLAUDE_CODE_PROMPT_CACHE_TTL",
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS",
        "FORCE_PROMPT_CACHING_5M",
        "AGENT_TOOLKIT_DELEGATED_SESSION",
        "AGENT_TOOLKIT_OWNER_SESSION",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    limit = wait_schedule.get_cli_wait_timeout("main")
    commands = {name: parser for name, parser, _summary in _walk_commands()}
    description = commands["atk agents wait"].description

    assert description is not None
    assert limit.is_integer()
    assert f"{int(limit)}秒" in description
    # 委譲先の短縮はMCPの待機だけに適用するため、CLIの説明は240秒を示さない。
    assert "240秒" not in description


def test_agents_wait_help_lists_every_supported_exit_code(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        atk.main(["agents", "wait", "--help"])
    assert exited.value.code == 0
    output = capsys.readouterr()
    assert not output.err
    listed_codes = [int(code) for code in re.findall(r"^ +([0-9]+)  \S", output.out, flags=re.MULTILINE)]
    assert listed_codes == [code.value for code in WaitExit]


@pytest.mark.parametrize(
    ("command", "result"),
    [
        (["agents", "wait"], "終了コード3（待機上限）は失敗ではない"),
        (["wi", "grep"], "終了コード1（該当0件）は失敗ではない"),
        (["wait-background"], "非0で終了する実行は標準エラーへ"),
    ],
)
def test_read_only_help_distinguishes_non_failure_exit_codes(
    command: list[str], result: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit, match="0"):
        atk.main([*command, "--help"])
    help_text = capsys.readouterr().out
    assert result in " ".join(help_text.split())
    if command[0] != "wait-background":
        assert "非0で終了する実行は標準エラーへ" not in help_text
    if command[0] == "agents":
        assert re.search(r"^ +3 +.*同じコマンドを再発行する", help_text, re.MULTILINE)
        assert "2以外の失敗" not in help_text
        assert "running行のnext_actionに従い" in help_text
        assert "利用上限で保留中の担当は同じセッションの解除を待つ" in " ".join(help_text.split())
        assert "保留中でない担当は開始からの経過を見込みと比べ" in " ".join(help_text.split())


@pytest.mark.parametrize(
    ("filenames", "saved"),
    [(["fb-001.md"], False), (["fb-001.md", "fb-002.md"], True), (["--all"], True)],
)
def test_output_saving_preserves_cli_body(tmp_path, monkeypatch, capsys, filenames, saved) -> None:
    output_directory = tmp_path / "output"
    output_directory.mkdir()
    body = "取得した本文\n日本語の次行\n"

    def dispatch(_invocation, **_kwargs):
        print(body, end="")
        return 0

    monkeypatch.setattr(atk, "is_agent_environment", lambda: True)
    monkeypatch.setattr(atk._managed_temp, "create_output_temp", lambda _prefix: output_directory)  # pylint: disable=protected-access
    monkeypatch.setitem(atk._COMMANDS, "wi", dispatch)  # pylint: disable=protected-access
    with pytest.raises(SystemExit) as exited:
        atk.main(["wi", "show", *filenames])
    assert exited.value.code == 0
    output = capsys.readouterr()
    assert not output.err
    if saved:
        lines = output.out.splitlines()
        assert lines[0].startswith("保存先: ")
        path = pathlib.Path(lines[0].removeprefix("保存先: "))
        assert path.is_absolute()
        assert path.parent == output_directory
        assert lines[1] == "行数: 2"
        assert path.read_text(encoding="utf-8") == body
        assert body not in output.out
    else:
        assert output.out == body
        assert not list(output_directory.iterdir())


def _leaf_commands() -> set[str]:
    leaves: set[str] = set()
    for command, parser, _summary in _walk_commands():
        subparsers = [
            action
            for action in parser._actions  # pylint: disable=protected-access
            if isinstance(action, argparse._SubParsersAction)  # pylint: disable=protected-access
        ]

        shows_help_when_missing = parser.get_default("_help_parser") is not None
        requires_subcommand = any(action.required for action in subparsers)
        if subparsers and (requires_subcommand or shows_help_when_missing):
            continue
        leaves.add(command)
    return leaves


def test_every_leaf_command_belongs_to_one_result_kind() -> None:
    classified = (
        _outcome.STATE_CHANGE_COMMANDS
        | _outcome.VALUE_OUTPUT_COMMANDS
        | _outcome.READ_ONLY_COMMANDS
        | _outcome.OUT_OF_SCOPE_COMMANDS
    )
    leaves = _leaf_commands()
    groups = (
        _outcome.STATE_CHANGE_COMMANDS,
        _outcome.VALUE_OUTPUT_COMMANDS,
        _outcome.READ_ONLY_COMMANDS,
        _outcome.OUT_OF_SCOPE_COMMANDS,
    )

    assert sum(len(group) for group in groups) == len(classified), "区分が重なっている"
    assert leaves - classified == set(), "区分の対応が無いリーフサブコマンドがある"
    assert classified - leaves == set(), "実在しないコマンドを区分表が持つ"


def test_lane_integrate_help_passes_complete_writer_set_initially_and_on_resume(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit, match="0"):
        atk.main(["lane", "integrate", "--help"])
    output = capsys.readouterr()
    assert not output.err
    text = "".join(output.out.split())
    assert "初回と再開の両方" in text and "実sessionID全要素" in text
    assert "追加・交代後" in text and "更新後の全要素" in text
    examples = [
        example
        for _, example in cli_examples.help_examples(_atk_help.HELP["atk lane integrate"]["epilog"])
        if example.startswith("atk lane integrate ")
    ]
    assert examples
    for example in examples:
        parsed = atk._build_parser().parse_args(shlex.split(example)[1:])  # pylint: disable=protected-access
        assert parsed.session_id is None
        assert parsed.writer_session == ["<合意済み書込担当のセッションID>", "<別の合意済み書込担当のセッションID>"]


def test_bulk_transition_commands_accept_the_same_filter_options() -> None:
    commands = {name: parser for name, parser, _summary in _walk_commands()}
    # `--state`は`return-to-inbox`が差し戻し元の指定に使う綴りと重なるため、このテストの期待集合から除く。
    # フィルターの綴りの別名は`listing_test.py`が検証する。
    expected = {"--all", "--type", "--status", "--answered", "--source", "--yes", "--skip-pull", "--target-repo"}

    for command in (*_atk_help.BULK_TRANSITION_COMMANDS, "atk wi rm"):
        option_strings = {
            option
            for action in commands[command]._actions  # pylint: disable=protected-access
            for option in action.option_strings
        }
        assert expected <= option_strings, command


def test_check_alerts_help_exposes_finite_operation_without_saving(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    before = set(tmp_path.rglob("*"))
    with pytest.raises(SystemExit) as parent_exit:
        atk.main(["wi", "--help"])
    assert parent_exit.value.code == 0
    assert "check-alerts" in capsys.readouterr().out
    with pytest.raises(SystemExit) as command_exit:
        atk.main(["wi", "check-alerts", "--help"])
    assert command_exit.value.code == 0
    output = capsys.readouterr()
    assert "--target-repo LOCAL_WORKTREE" in output.out
    assert "--forge {auto,github,gitlab}" in output.out
    assert output.err == ""
    assert set(tmp_path.rglob("*")) == before


def test_lane_integrate_help_runs_repository_verification_only_on_request() -> None:
    """毎回実行すると案内すると、担当が統合前の検証を省いて未検証のまま統合先が進む。  pyfltr: allow-comment"""
    commands = {name: parser for name, parser, _summary in _walk_commands()}
    description = commands["atk lane integrate"].description
    assert description is not None
    assert "毎回実行" not in description
    assert "--run-verificationを付けたGit統合を伴う統合でCLIが" in description
    assert "--run-verificationを付けない統合（既定）では実行せず" in description


@pytest.mark.parametrize(
    ("command", "details"),
    [
        ("lane delete", ("retained", "未回収のレーン資源を保持した", "errors")),
        ("lane recover", ("retained", "中断できない登録を保持した")),
        ("lane suspend", ("retained", "中断できない登録を保持した")),
        ("lane integrate", ("target_advanced", "merge_verification_required")),
        ("run-skill", ("振り返りの子", "回収", "batch", "接頭辞のない本文", "標準エラーをcronのメール通知へ渡す")),
        ("trial-worktree create", ("標準出力なし", "接頭辞のない本文")),
        ("trial-worktree finish", ("path", "removed", "reason", "標準エラーなし", "標準出力なし", "接頭辞のない本文")),
    ],
)
def test_help_distinguishes_incomplete_results(command, details, capsys):
    with pytest.raises(SystemExit, match="0"):
        atk.main([*command.split(), "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "非0で終了する実行は標準エラーへ" not in text
    assert "それ以外は標準エラーへ失敗行" not in text
    for fragment in (*details, "終了1", "標準出力", "標準エラー", "終了2", "使い方", "error:"):
        assert fragment in text
    if not command.startswith("trial-worktree"):
        for prefix in ("警告: ", "失敗: ", "次の操作: "):
            assert prefix in text


# test-copy-contract: 対象外の全リーフで実際のヘルプを表示し、結果区分ごとの従来の出力先と接頭辞の案内を保つ。
def test_other_result_lines_are_unchanged():
    special = {
        "atk lane delete",
        "atk lane recover",
        "atk lane suspend",
        "atk lane integrate",
        "atk run-skill",
        "atk trial-worktree create",
        "atk trial-worktree finish",
    }
    failure = "非0で終了する実行は標準エラーへ`失敗: `で始まる行を書く。"
    parsers = {command: parser for command, parser, _ in _walk_commands()}
    for command in _outcome.VALUE_OUTPUT_COMMANDS - special:
        text = " ".join(parsers[command].format_help().split())
        assert "成功結果は標準出力の値と構造化データで返す。" + failure in text, command
    for command in _outcome.STATE_CHANGE_COMMANDS - special:
        text = " ".join(parsers[command].format_help().split())
        assert "状態変更が成立した実行は標準出力の1行目へ`成功: `で始まる行を書く。" + failure in text, command


@pytest.mark.parametrize(
    "arguments",
    [
        ["lane", "delete", "--discard"],
        ["lane", "recover", "--lane", "lane-99"],
        ["lane", "suspend", "--lane", "lane-99"],
        ["lane", "integrate", "--record", "absent", "--reviewed-head", "0" * 40, "--manifest", "absent", "--reason", "確認"],
        ["run-skill", "--timeout", "0", "--args", "batch", "agent-toolkit:review-session"],
    ],
)
def test_processing_failure_differs_from_argument_error(arguments, capsys):
    with pytest.raises(SystemExit, match="2"):
        atk.main(arguments)
    error = capsys.readouterr().err
    assert error.startswith("失敗: ") and "\n次の操作: " in error
    with pytest.raises(SystemExit, match="2"):
        atk.main([*arguments, "--unknown-option"])
    error = capsys.readouterr().err
    assert "使い方:" in error and "error:" in error and "失敗: " not in error
