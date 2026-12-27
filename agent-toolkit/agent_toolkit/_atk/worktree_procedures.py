from __future__ import annotations

import json
import pathlib
import typing
from collections.abc import Mapping

from agent_toolkit._atk import prepare_outputs, run_command
from agent_toolkit._common.rejection import Check

PROJECT_FILE = "scripts/lane-commands.json"
RECEIPT_MEASUREMENTS = ("timing", "argv_digest", "failed_tests", "running")


def command_receipt(observed: Mapping[str, object]) -> dict[str, typing.Any]:
    return {
        key: observed[key]
        for key in (
            "record_path",
            "stdout_path",
            "stderr_path",
            "child_exit_code",
            "wrapper_exit_code",
            "timed_out",
            "signal",
            "failure",
            "reused_from",
            "narrowed_from",
            "wi_transition",
            *RECEIPT_MEASUREMENTS,
        )
        if key in observed
    }


def commands(path: pathlib.Path | None) -> dict[str, list[str]]:
    if path is None:
        return {}
    return parse_commands(path.read_text(encoding="utf-8"))


def parse_commands(text: str) -> dict[str, list[str]]:
    value = json.loads(text)
    if not isinstance(value, dict) or set(value) - {"create", "prepare", "delete", "prepare_outputs"}:
        raise ValueError(
            Check.MISTAKE.explain(
                "手順ファイルはcreate・prepare・deleteのargvと任意のprepare_outputsを持つJSONオブジェクトで指定する"
            )
        )
    for key, argv in value.items():
        if key == "prepare_outputs":
            if not isinstance(argv, list) or not all(isinstance(path, str) for path in argv):
                raise ValueError(Check.MISTAKE.explain("prepare_outputsはworktree相対パスの文字列配列で指定する"))
            for raw in argv:
                prepare_outputs.relative_path(raw)
            continue
        if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
            raise ValueError(Check.MISTAKE.explain("各手順は空でない文字列のargv配列で指定する"))
    return value


def run_procedure(argv: list[str], fields: Mapping[str, str], timeout: float) -> tuple[dict[str, typing.Any], int, str | None]:
    expanded = []
    for argument in argv:
        for name, value in fields.items():
            argument = argument.replace("{" + name + "}", value)
        expanded.append(argument)
    observed, code, failure = run_command.execute(expanded, pathlib.Path(fields["repo"]), timeout, capture_inputs=False)
    return command_receipt(observed), code, failure
