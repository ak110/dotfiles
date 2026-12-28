import ast
import os
import pathlib
import shlex
from collections.abc import Callable, Generator
from typing import Any

import pytest
from _pytest.mark import KeywordMatcher
from _pytest.mark.expression import Expression

from agent_toolkit._common import delegated_session, short_pytest
from agent_toolkit._git import command as _git_command
from agent_toolkit._testing import screen_order

SLOT_AFTER_COUNT = pytest.StashKey[Callable[[], object]]()
_NAMED_EXCLUDED = pytest.StashKey[dict[str, dict[str, int]]]()


def configured_markexpr(config: pytest.Config) -> str:
    addopts = config.getini("addopts")
    for index, token in enumerate(addopts):
        if token == "-m" and index + 1 < len(addopts):
            return addopts[index + 1]
    return ""


def _screen_module(path: pathlib.Path) -> bool:
    if not path.is_file() or path.suffix != ".py":
        return False
    try:
        tree = ast.parse(path.read_bytes())
    except SyntaxError, ValueError:
        return False
    return any(
        "pytest.mark.browser" in ast.unparse(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "pytestmark"
    )


def _applies_default_marks(config: pytest.Config) -> bool:
    """`--collect-only`とpyfltrの起動は、既定の`-m`で外れる試験を結果から読み取るため、選び方も出力も変えない。
    pyfltr: allow-comment(判断の理由)
    """
    default = configured_markexpr(config)
    return (
        bool(default)
        and config.option.markexpr == default
        and not config.option.collectonly
        and "_PYFLTR_PYTEST_MARK_REPORT" not in os.environ
    )


def select_named_screen_tests(config: pytest.Config) -> None:
    if (
        _applies_default_marks(config)
        and config.args_source is pytest.Config.ArgsSource.ARGS
        and config.args
        and all(_screen_module(config.invocation_params.dir / arg.partition("::")[0]) for arg in config.args)
    ):
        config.option.markexpr = "browser"


def pytest_collection(session: pytest.Session) -> None:
    config = session.config
    if config.option.screen_orders != screen_order.ALL_ORDERS:
        return
    # pytestは角括弧付きの指定を完全一致で探すため、件数制限の判定後に順序ごとの名前を渡す。 pyfltr: allow-comment(外部制約)
    targets = []
    for arg in config.args:
        if arg.endswith("]") and _screen_module(config.invocation_params.dir / arg.partition("::")[0]):
            targets.extend(screen_order.case_targets(arg))
        else:
            targets.append(arg)
    config.args[:] = targets


def pytest_deselected(items: list[pytest.Item]) -> None:
    if not items or not _applies_default_marks(config := items[0].config):
        return
    default = Expression.compile(config.option.markexpr)
    keyword = Expression.compile(config.option.keyword) if config.option.keyword else None
    named = {(config.invocation_params.dir / arg.partition("::")[0]).resolve(): arg for arg in reversed(config.args)}
    excluded = config.stash.setdefault(_NAMED_EXCLUDED, {})
    for item in items:
        if (arg := named.get(item.path.resolve())) is None:
            continue
        if keyword is not None and not keyword.evaluate(KeywordMatcher.from_item(item)):
            continue
        for mark in {marker.name for marker in item.iter_markers()}:
            if not default.evaluate(lambda name, /, *, mark=mark, **_kwargs: name == mark):
                counts = excluded.setdefault(mark, {})
                counts[arg] = counts.get(arg, 0) + 1
    if hasattr(config, "workeroutput"):
        config.workeroutput["named_excluded"] = excluded  # type: ignore[attr-defined]


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any, error: object) -> None:
    del error  # noqa
    node.config.stash.setdefault(_NAMED_EXCLUDED, {}).update(getattr(node, "workeroutput", {}).get("named_excluded", {}))


@pytest.hookimpl(wrapper=True, tryfirst=True, specname="pytest_sessionfinish")
def pytest_report_named_excluded(session: pytest.Session) -> Generator[None, object, object]:
    result = yield
    reporter = session.config.pluginmanager.getplugin("terminalreporter")
    if reporter is not None and not hasattr(session.config, "workerinput"):
        keyword = ["-k", session.config.option.keyword] if session.config.option.keyword else []
        for mark, counts in sorted(session.config.stash.get(_NAMED_EXCLUDED, {}).items()):
            command = shlex.join(["uv", "run", "--frozen", "pytest", "-m", mark, *keyword, *counts])
            reporter.write_line(
                f"指定した試験のうち、印{mark}の付いた{sum(counts.values())}件は動いていません。動かすコマンド: {command}"
            )
    return result


_LANE_DIRECTORY_LIMIT = 1000
_CI_BROWSER_TESTS = "agent-toolkit/agent_toolkit/_atk/serve"
"""CIの`browser-e2e`が画面の試験を動かすディレクトリ。ほかの場所の画面の試験は手元でしか動かない。
pyfltr: allow-comment(判断の理由)
"""


def _targets_ci_browser_tests(config: pytest.Config) -> bool:
    marks = config.option.markexpr
    if "browser" not in marks or "not browser" in marks or config.option.collectonly:
        return False
    ci_tests = config.rootpath / _CI_BROWSER_TESTS
    paths = [(config.invocation_params.dir / arg.partition("::")[0]).resolve() for arg in config.args]
    return any(path.is_relative_to(ci_tests) or ci_tests.is_relative_to(path) for path in paths)


def _is_lane_run(config: pytest.Config) -> bool:
    if os.environ.get("CI") or not delegated_session.is_delegated(os.environ) or hasattr(config, "workerinput"):
        return False
    branch = _git_command.query(["branch", "--show-current"], config.rootpath, absent=(128,))
    return bool(branch) and branch.strip() not in {"develop", "master", "main"}


def choose_orders(config: pytest.Config) -> None:
    if isinstance(worker := getattr(config, "workerinput", None), dict):
        config.option.screen_orders = worker[screen_order.WORKER_INPUT]
    elif config.option.screen_orders is None:
        chosen = _targets_ci_browser_tests(config) and _is_lane_run(config)
        config.option.screen_orders = screen_order.ALL_ORDERS if chosen else screen_order.AS_IS


def counts_lane_tests(config: pytest.Config) -> bool:
    """ファイルかディレクトリの指定は、試験を集めた後の件数で断るかを決める。
    pyfltr: allow-comment(判断の理由)
    """
    return (
        config.args_source is pytest.Config.ArgsSource.ARGS
        and not config.option.keyword
        and not all("::" in arg for arg in config.args)
        and not config.option.collectonly
        and (
            _targets_ci_browser_tests(config)
            or any((config.invocation_params.dir / arg).is_dir() for arg in config.args if "::" not in arg)
        )
        and _is_lane_run(config)
    )


def _whole_browser_refusal(detail: str) -> pytest.UsageError:
    return pytest.UsageError(
        "画面の試験は、並んだ担当がまとめて動かすとホストのCPUを使い切るため、"
        f"手元では直している試験だけを{short_pytest.MAX_TARGETS}件まで動かします（{detail}）。"
        "試験の名前（<ファイル>::<試験>）を指定するか、-kで絞ってください。"
        "まとめて動かす場合は、実行レビューの後に`atk lane submit`がCIで確かめます。"
        "CIだけで起きる失敗を直していて、結果を見ないと次の直し方を決められない時だけ、レビューへ渡す前にコミットして次を実行します: "
        "uv run --frozen python scripts/ci_candidate.py"
    )


def check_lane_targets(config: pytest.Config) -> None:
    root = config.rootpath
    if config.args_source is pytest.Config.ArgsSource.ARGS:
        broad = {root, root / "agent-toolkit", root / "pytools", root / "scripts"}
        named = bool(config.option.keyword) or all("::" in arg for arg in config.args)
        too_many_names = named and len(config.args) > short_pytest.MAX_TARGETS and _targets_ci_browser_tests(config)
        if not too_many_names and not any(
            (config.invocation_params.dir / arg.partition("::")[0]).resolve() in broad for arg in config.args
        ):
            return
    else:
        too_many_names = False
    if not _is_lane_run(config):
        return
    if too_many_names:
        raise _whole_browser_refusal(f"指定は{len(config.args)}件")
    raise _wide_run_refusal("")


def _wide_run_refusal(detail: str) -> pytest.UsageError:
    return pytest.UsageError(
        f"{detail}レーンで広い範囲の試験を実行すると、ほかの検査が共有枠を待ち続けます。"
        "変更した試験ファイルを指定してください。"
        "候補全体は実行レビュー後の`atk lane submit`でCIが確かめます。CIだけで起きる失敗の調査には次を使います: uv run --frozen python scripts/ci_candidate.py"
    )


def take_slot_after_count(session: pytest.Session) -> None:
    if (take_slot := session.config.stash.get(SLOT_AFTER_COUNT, None)) is None:
        return
    if _targets_ci_browser_tests(session.config):
        count = sum(screen_order.of(item) is None for item in session.items)
        if count > short_pytest.MAX_TARGETS:
            raise _whole_browser_refusal(f"選ばれた試験は{count}件")
    elif len(session.items) > _LANE_DIRECTORY_LIMIT:
        raise _wide_run_refusal(f"選ばれた試験は{len(session.items)}件で、上限の{_LANE_DIRECTORY_LIMIT}件を超えます。")
    take_slot()
