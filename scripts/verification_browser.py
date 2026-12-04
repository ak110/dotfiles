import argparse
import json
import os
import pathlib
import re
import shlex
import sys
from collections.abc import Sequence
from typing import Any

from agent_toolkit._atk import run_command

_SERVE = "agent-toolkit/agent_toolkit/_atk/serve/"
_ENTRY = "scripts/verification_browser.py"
_MARKER = "DOTFILES_CHROMIUM_RESULT "
_INDEX = "dotfiles-chromium-records-v1"
_BATCH_SIZE = 6
_OID = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")


def _nodes(file: str, *names: str) -> tuple[str, ...]:
    return tuple(f"{_SERVE}browser_{file}_test.py::{name}" for name in names)


_SESSIONS_NAVIGATION = _nodes(
    "session_navigation", "test_long_session_can_search_jump_and_link_without_initially_rendering_all"
)
_SESSIONS_LIST = _nodes(
    "sessions_markdown",
    "test_session_detail_title_shows_engine_and_session_name[named]",
) + _nodes(
    "sessions_updates",
    "test_session_list_updates_when_records_are_added",
    "test_session_without_user_message_appears_after_first_message",
)
_SESSIONS_DETAIL = (
    _nodes(
        "sessions_updates",
        "test_session_detail_follows_the_tail_while_reading_the_latest_events",
        "test_focused_session_control_survives_append[back]",
        "test_focused_session_control_survives_append[link]",
        "test_session_detail_follows_appended_events_and_keeps_view_state[list]",
        "test_session_detail_follows_appended_events_and_keeps_view_state[subagent]",
        "test_focused_session_control_survives_append[subagent-item]",
        "test_focused_session_control_survives_append[body-link]",
    )
    + _SESSIONS_NAVIGATION
    + _nodes("sessions_wi_reference", "test_session_reference_links_are_independent_on_touch")
    + _nodes(
        "sessions",
        "test_closed_tool_summaries_show_distinct_name_suffixes[320]",
        "test_closed_tool_summaries_show_distinct_name_suffixes[1280]",
    )
)
_WI_CREATE = _nodes(
    "wi_mutation",
    "test_saved_mutation_commit_failure_with_watcher[create-natural]",
    "test_saved_mutation_commit_failure_with_watcher[create-during]",
)
_WI_DETAIL = _nodes("wi_mutation", "test_pending_edit_and_closed_delete_route_results")
_WI_LIST = _nodes("wi_copy", "test_copy_all_work_items_preserves_filters_across_pages")
_PLANS = _nodes("plans", "test_review_table_uses_available_width_and_markdown_keeps_width_limit")
_SETTINGS = _nodes("settings_recovery", "test_settings_periodic_read_preserves_draft_and_reports_a_newer_saved_value")
_USAGE = _nodes("usage", "test_usage_distinguishes_observation_age_elapsed_and_forecast")
_PAYG = _nodes(
    "usage",
    "test_weekly_payg_budget_display_and_local_save[True]",
    "test_weekly_payg_budget_display_and_local_save[False]",
) + _nodes(
    "usage_remote_payg",
    "test_weekly_payg_remote_observation_states[1440]",
    "test_weekly_payg_remote_observation_states[320]",
    "test_weekly_payg_rereads_host_list_after_failure",
    "test_weekly_payg_remote_save_readback_failure_keeps_previous_value",
)
_AGENTS = _nodes("agents", "test_agent_progress_and_last_success_survive_a_read_failure")
_SHELL = _nodes("shell_navigation", "test_navigation_does_not_reload_document")
_STREAMS = _nodes(
    "shell",
    "test_silent_sse_is_reconnected_and_lists_are_refetched[wi]",
    "test_silent_sse_is_reconnected_and_lists_are_refetched[plans]",
    "test_silent_sse_is_reconnected_and_lists_are_refetched[sessions]",
)
_PUSH = _nodes("web_push", "test_worker_displays_notification_without_work_item_page")
_ALL = (
    _AGENTS
    + _SHELL
    + _SESSIONS_LIST
    + _SESSIONS_DETAIL
    + _WI_CREATE
    + _WI_DETAIL
    + _WI_LIST
    + _PLANS
    + _SETTINGS
    + _USAGE
    + _PAYG
)
_SCREEN_TESTS = {
    "agents.js": _AGENTS,
    "app.css": _ALL,
    "app_markdown.css": _SESSIONS_DETAIL + _PLANS + _WI_DETAIL,
    "app_monitoring.css": _AGENTS + _USAGE + _PAYG,
    "app_plans.css": _PLANS,
    "app_sessions.css": _SESSIONS_LIST + _SESSIONS_DETAIL + _AGENTS,
    "app_settings.css": _SETTINGS,
    "app_wi_dialogs.css": _WI_CREATE + _WI_DETAIL,
    "app_wi_list.css": _WI_LIST,
    "common.js": _ALL,
    "events_worker.js": _STREAMS,
    "icons.svg": _ALL,
    "index.html": _ALL,
    "plans.js": _PLANS,
    "plans_preview.js": _PLANS,
    "sessions.js": _SESSIONS_LIST + _SESSIONS_DETAIL,
    "sessions_detail.js": _SESSIONS_DETAIL + _SESSIONS_LIST[:1],
    "settings.js": _SETTINGS + _PAYG,
    "settings_view.js": _SETTINGS,
    "shell.js": _ALL,
    "usage.js": _USAGE + _PAYG,
    "usage_display.js": _USAGE,
    "usage_payg.js": _PAYG,
    "wi.js": _WI_LIST + _WI_DETAIL + _WI_CREATE,
    "wi_create.js": _WI_CREATE,
    "wi_detail.js": _WI_DETAIL,
    "wi_feedback.js": _WI_CREATE + _WI_DETAIL,
    "wi_list.js": _WI_LIST,
    "wi_list_render.js": _WI_LIST,
    "wi_mutations.js": _WI_CREATE + _WI_DETAIL,
    "wi_push.js": _PUSH,
    "wi_push_worker.js": _PUSH,
    "wi_reference.js": _WI_DETAIL + _SESSIONS_DETAIL + _PLANS,
    "wi_state.js": _WI_LIST + _WI_DETAIL + _WI_CREATE,
    "wi_waiting.js": _nodes("wi_waiting", "test_waiting_keyboard_save_skip_page_boundary_and_last_item"),
}


def ui_tests(paths: Sequence[str]) -> tuple[set[str], set[str]]:
    assets = {path.removeprefix(_SERVE + "static/") for path in paths if path.startswith(_SERVE + "static/")}
    ordinary = {_SERVE + "cli_ui_detail_test.py"} if assets & {"wi_detail.js", "wi_mutations.js"} else set()
    browser = {node for asset in assets for node in _SCREEN_TESTS.get(asset, ())}
    return ordinary, browser


def browser_argv(base: str, targets: Sequence[str]) -> list[str]:
    return ["uv", "run", "--frozen", "--no-sync", "python", "-X", "dev", _ENTRY, base, "--", *targets]


def _proof_payload(path: pathlib.Path) -> tuple[dict[str, Any], dict[str, Any]] | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            return None
        output = pathlib.Path(record["stdout_path"])
        if not output.is_absolute():
            return None
        last = None
        with output.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if line.strip():
                    last = line
        result = json.loads(last.removeprefix(_MARKER)) if last and last.startswith(_MARKER) else None
        return (record, result) if isinstance(result, dict) else None
    except KeyError, OSError, TypeError, ValueError:
        return None


def _browser_records(paths: Sequence[pathlib.Path]) -> list[pathlib.Path]:
    records = []
    for path in paths:
        if not path.is_absolute():
            continue
        try:
            index = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            continue
        if not isinstance(index, dict) or index.get("kind") != _INDEX:
            records.append(path)
        elif isinstance(items := index.get("records"), list) and all(isinstance(item, str) for item in items):
            records.extend(pathlib.Path(item) for item in items if pathlib.Path(item).is_absolute())
    return records


def prepare_browser_evidence(root: pathlib.Path, base: str, required: set[str], evidence: Sequence[pathlib.Path]) -> int:
    if not required:
        print("この候補に必須のChromium試験はない。")
        return 0
    if len(evidence) != 1 or not evidence[0].is_absolute():
        print("DOTFILES_INTEGRATION_EVIDENCEに、新しい索引の絶対パスを1つ指定する。", file=sys.stderr)
        return 2
    index = evidence[0]
    if not index.parent.is_dir() or index.exists() or index.is_symlink() or index.resolve().is_relative_to(root):
        print("証拠索引には作業ツリー外の既存ディレクトリにある未作成のパスを指定する。", file=sys.stderr)
        return 2
    nodes = sorted(required)
    records: list[pathlib.Path] = []
    for offset in range(0, len(nodes), _BATCH_SIZE):
        argv = browser_argv(base, nodes[offset : offset + _BATCH_SIZE])
        record, code, failure = run_command.execute(argv, root, None, verification=True)
        if code or not record.get("record_path"):
            print(f"Chromiumの記録を作成できない: {failure or record.get('record_path')}", file=sys.stderr)
            return code or 1
        records.append(pathlib.Path(record["record_path"]))
    if not check_browser_evidence(root, base, required, records):
        return 1
    try:
        with index.open("x", encoding="utf-8", newline="\n") as output:
            json.dump({"kind": _INDEX, "records": [str(record) for record in records]}, output, ensure_ascii=False)
            output.write("\n")
    except OSError as error:
        print(f"証拠索引を保存できない: {error}。別の未作成の絶対パスを指定する。", file=sys.stderr)
        return 2
    print(f"Chromiumの証拠索引: {index}")
    return 0


def check_browser_evidence(root: pathlib.Path, base: str, required: set[str], records: Sequence[pathlib.Path]) -> bool:
    missing = required.copy()
    if not missing:
        return True
    unclear: set[str] = set()
    for path in _browser_records(records):
        if not path.is_absolute() or (read := _proof_payload(path)) is None:
            continue
        record, result = read
        if result.get("base") != base:
            continue
        targets = result.get("targets")
        passed = result.get("passed")
        if not isinstance(targets, list) or not isinstance(passed, list):
            continue
        if not all(isinstance(item, str) for item in [*targets, *passed]):
            continue
        if not set(passed).issubset(targets):
            continue
        argv = browser_argv(base, targets)
        if run_command.reusable_success(path, argv, root) is not None:
            missing.difference_update(passed)
            print(f"Chromiumの合格記録を受理した: {path}")
        elif (
            record.get("argv_digest") == run_command.argv_digest(argv)
            and record.get("verification_inputs") is None
            and record.get("wrapper_exit_code") == 0
            and record.get("child_exit_code") == 0
        ):
            unclear.update(passed)
        if not missing:
            return True
    if unidentified := missing & unclear:
        print("Chromiumは合格したが、記録の検証入力を同定できない: " + ", ".join(sorted(unidentified)), file=sys.stderr)
    print("Chromiumの実行証拠が不足: " + ", ".join(sorted(missing)), file=sys.stderr)
    print(
        "次の操作: レーンの統合なら作業ツリー外の未作成の索引の絶対パスを DOTFILES_INTEGRATION_EVIDENCE に設定し、"
        "同じ基点・候補で atk lane verify-project --mode prepare を実行する。"
        "作成から --mode check と実統合までは同じ起動条件と索引パスを使う。",
        file=sys.stderr,
    )
    print(
        "個別に記録する場合は依存を変えず、同じ起動条件で次のコマンドを使い、"
        "記録の絶対パスを --integration-evidence または DOTFILES_INTEGRATION_EVIDENCE に渡す。",
        file=sys.stderr,
    )
    nodes = sorted(missing)
    for offset in range(0, len(nodes), _BATCH_SIZE):
        argv = browser_argv(base, nodes[offset : offset + _BATCH_SIZE])
        command = ["uv", "run", "--frozen", "--no-sync", "python", "-m", "agent_toolkit._atk.run_command", "--", *argv]
        print("  " + shlex.join(command), file=sys.stderr)
    return False


class _BrowserResults:
    def __init__(self) -> None:
        self._phases: dict[str, set[str]] = {}
        self._incomplete: set[str] = set()

    def pytest_runtest_logreport(self, report: Any) -> None:
        if report.passed and not hasattr(report, "wasxfail"):
            self._phases.setdefault(report.nodeid, set()).add(report.when)
        else:
            self._incomplete.add(report.nodeid)

    def passed(self) -> list[str]:
        return sorted(
            node
            for node, phases in self._phases.items()
            if phases == {"setup", "call", "teardown"} and node not in self._incomplete
        )


def main() -> int:
    import pytest

    parser = argparse.ArgumentParser(description="Chromium用pytestを実行し、完走した個別ノードを記録する。")
    parser.add_argument("base")
    parser.add_argument("targets", nargs="+")
    args = parser.parse_args()
    if _OID.fullmatch(args.base) is None:
        parser.error("統合先の基点には完全なcommit OIDを指定する")
    os.environ.pop("PYTEST_ADDOPTS", None)
    os.environ.pop("UV_PYTHON", None)
    os.environ["UV_NO_SYNC"] = "true"
    os.environ["PYTHONDEVMODE"] = "1"
    results = _BrowserResults()
    exit_code = pytest.main(
        [
            "-v",
            "-o",
            "addopts=",
            "-p",
            "no:cacheprovider",
            "-p",
            "agent_toolkit._testing.pytest_plugin",
            "-m",
            "browser",
            "-n",
            "2",
            "--",
            *args.targets,
        ],
        plugins=[results],
    )
    print(_MARKER + json.dumps({"base": args.base, "targets": args.targets, "passed": results.passed()}, ensure_ascii=True))
    return int(exit_code)


if __name__ == "__main__":
    raise SystemExit(main())
