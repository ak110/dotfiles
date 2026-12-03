import datetime
import pathlib
import typing

from pytools._internal import pytest_verification_area

_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)
_REUSABLE_SUBCOMMANDS = frozenset({"run", "ci", "fast"})


class _StructuredVerificationInput(typing.NamedTuple):
    mode: str
    targets: list[str]
    selected: set[str] | None
    pytest_options: tuple[str | None, int | str | None, int | None]


def structured_verification_input(value: object, *, pytest_external: bool) -> _StructuredVerificationInput | str:
    if not isinstance(value, dict):
        return "指定runの構造化された検証入力が無い"
    mode = value.get("mode")
    if not isinstance(mode, str) or mode not in _REUSABLE_SUBCOMMANDS:
        return "指定runの検証モードを確認できない"
    if (
        value.get("additional_options_known") is not True
        or value.get("non_pytest_tool_options_supplied") is not False
        or value.get("no_fix") is not True
        or type(value.get("always_targets")) is not bool
        or any(value.get(field) is not False for field in ("changed_since", "only_failed", "from_run"))
    ):
        return "指定runの絞り込みと追加設定が検証に適合しない"
    if (
        not {"commands", "enable", "disable"} <= value.keys()
        or value["enable"] is not None
        or (value["disable"] is not None and not (pytest_external and value["disable"] == ["pytest"]))
    ):
        return "指定runの検査の有効・無効の指定が検証に適合しない"
    commands = value["commands"]
    targets = value.get("targets")
    if (
        (commands is not None and not _string_arguments(commands))
        or not _string_arguments(targets)
        or (options := recorded_pytest_options(value.get("pytest_options"))) is None
    ):
        return "指定runの検査対象かpytestの設定が確認できない"
    return _StructuredVerificationInput(mode, targets, None if commands is None else set(commands), options)


def _string_arguments(value: object) -> typing.TypeIs[list[str]]:
    return isinstance(value, list) and all(
        isinstance(item, str) and item and not item.startswith("-") and "\0" not in item for item in value
    )


def _recorded_paths(root: pathlib.Path, files: object) -> set[pathlib.Path] | None:
    if not isinstance(files, list) or not files:
        return None
    try:
        paths = set()
        for file in files:
            if not isinstance(file, str) or not file or file.startswith("-") or "\0" in file:
                return None
            path = (root / file).resolve()
            if not path.is_relative_to(root):
                return None
            paths.add(path)
        return paths
    except OSError, ValueError, RuntimeError:
        return None


def recorded_pytest_options(value: object) -> tuple[str | None, int | str | None, int | None] | None:
    if not isinstance(value, dict) or value.get("known") is not True or not {"basetemp", "workers", "maxfail"} <= value.keys():
        return None
    basetemp, workers, maxfail = (value[key] for key in ("basetemp", "workers", "maxfail"))
    if basetemp is not None and (not isinstance(basetemp, str) or "\0" in basetemp or not pathlib.Path(basetemp).is_absolute()):
        return None
    if workers is not None and workers not in ("auto", "logical") and not (type(workers) is int and workers >= 0):
        return None
    if maxfail is not None and not (type(maxfail) is int and maxfail >= 0):
        return None
    return basetemp, workers, maxfail


def recorded_pytest_paths(
    root: pathlib.Path,
    record: dict[str, typing.Any],
    latest: int,
    basetemp: pathlib.Path | None,
    *,
    allow_basetemp: bool,
) -> set[pathlib.Path] | None:
    executions = record.get("pytest_executions")
    if not isinstance(executions, list) or not executions:
        return None
    actual: set[pathlib.Path] = set()
    for execution in executions:
        if (
            not isinstance(execution, dict)
            or execution.get("file_scope_confirmed") is not True
            or type(execution.get("returncode")) is not int
            or execution["returncode"] != 0
            or execution.get("timed_out") is not False
            or (started := to_ns(execution.get("started_at"))) <= latest
            or (finished := to_ns(execution.get("finished_at"))) < started
            or not recorded_cwd_within(root, execution.get("cwd"))
            or not (paths := _recorded_paths(root, execution.get("files")))
            or (options := recorded_pytest_options(execution.get("options"))) is None
        ):
            return None
        observed, _, _ = options
        if not _verified_pytest_area(observed, basetemp, started, finished, allowed=allow_basetemp):
            return None
        actual.update(paths)
    return actual


def _verified_pytest_area(
    observed: str | None, expected: pathlib.Path | None, started: int, finished: int, *, allowed: bool
) -> bool:
    if observed is None:
        return expected is None
    if not allowed:
        return False
    try:
        area = pytest_verification_area.fixtures(observed)
    except ValueError:
        return False
    return (expected is None or area == expected) and pytest_verification_area.used_during(
        area, started_ns=started, finished_ns=finished
    )


def recorded_cwd_within(root: pathlib.Path, value: object) -> bool:
    if not isinstance(value, str) or not pathlib.Path(value).is_absolute():
        return False
    try:
        return pathlib.Path(value).resolve().is_relative_to(root)
    except OSError, ValueError, RuntimeError:
        return False


def recorded_static_paths(root: pathlib.Path, tool: object, *, builtin_ty: bool) -> set[pathlib.Path] | None:
    if not isinstance(tool, dict) or tool.get("status") != "recorded" or not isinstance(units := tool.get("units"), list):
        return None
    actual: set[pathlib.Path] = set()
    for unit in units:
        if (
            not isinstance(unit, dict)
            or unit.get("outcome") != "executed"
            or unit.get("file_scope_confirmed") is not True
            or not isinstance(settings := unit.get("settings"), dict)
            or not recorded_cwd_within(root, settings.get("cwd"))
            or not (paths := _recorded_paths(root, unit.get("file_arguments")))
        ):
            return None
        if builtin_ty and (
            not isinstance(ty := settings.get("ty"), dict)
            or ty.get("standard_invocation") is not True
            or ty.get("options_known") is not True
        ):
            return None
        actual.update(paths)
    return actual or None


def to_ns(value: typing.Any) -> int:
    if not isinstance(value, str):
        return -1
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return -1
    if parsed.tzinfo is None:
        return -1
    return (parsed - _EPOCH) // datetime.timedelta(microseconds=1) * 1_000
