from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import signal
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

lazy import psutil

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._common import host_homes as _host_homes
from agent_toolkit._common import process_identity
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.delegated_session import is_delegated
lazy from agent_toolkit._atk import lane as _lane
lazy from agent_toolkit._atk import lane_cleanup, lane_records
lazy from agent_toolkit._atk.wi.process_loop_log import pending_rotation
lazy from agent_toolkit._common import completion_exit, transcript
lazy from agent_toolkit._common.process_loop_session import identified_process_loop_session_id

_NO_VALUE = frozenset(
    {
        "--strict-config",
        "--oss",
        "--approve-for-me",
        "--dangerously-bypass-approvals-and-sandbox",
        "--dangerously-bypass-hook-trust",
        "--search",
        "--no-alt-screen",
        "--no-daemon",
    }
)
_ONE_VALUE = frozenset(
    {
        "-c",
        "--config",
        "--enable",
        "--disable",
        "-m",
        "--model",
        "--local-provider",
        "-p",
        "--profile",
        "-s",
        "--sandbox",
        "-C",
        "--cd",
        "--add-dir",
        "-a",
        "--ask-for-approval",
    }
)
_REMOTE = frozenset({"--remote", "--remote-auth-token-env"})
_NONINTERACTIVE = frozenset(
    {
        "agents",
        "exec",
        "e",
        "review",
        "login",
        "logout",
        "mcp",
        "plugin",
        "mcp-server",
        "app-server",
        "remote-control",
        "completion",
        "update",
        "doctor",
        "sandbox",
        "debug",
        "apply",
        "a",
        "queue",
        "archive",
        "delete",
        "migrate-rollouts",
        "unarchive",
        "fork",
        "cloud",
        "exec-server",
        "features",
        "help",
    }
)
_SHORT_WITH_VALUE = frozenset("cmp sCai".replace(" ", ""))


_AGY_ONE_VALUE = frozenset(
    {
        "add-dir",
        "agent",
        "conversation",
        "effort",
        "i",
        "prompt-interactive",
        "input-format",
        "json-schema",
        "log-file",
        "mode",
        "model",
        "output-format",
        "print-timeout",
        "project",
        "settings",
    }
)
_AGY_NO_VALUE = frozenset(
    {
        "c",
        "continue",
        "dangerously-skip-permissions",
        "disable-slash-commands",
        "new-project",
        "remote-agent",
        "remote-control",
        "sandbox",
    }
)
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]+\Z")
_FUNCTION_HOOK_DIR = "agent-toolkit-function-hooks"
_STATE_MAX_AGE_SECONDS = 14 * 24 * 60 * 60


@dataclass(frozen=True)
class Target:
    pid: int
    host: str
    create_time: float
    executable: pathlib.Path
    device: int
    inode: int
    start_id: str | None = None


def is_interactive_codex(argv: list[str]) -> bool:
    """Codexの通常起動またはresume起動だけを受理する。"""
    if not argv or pathlib.Path(argv[0]).name not in {"codex", "codex.exe"}:
        return False
    index = 1
    resume = False
    positional = 0
    option_mode = True
    while index < len(argv):
        value = argv[index]
        if option_mode and value == "--":
            option_mode = False
            index += 1
            continue
        if option_mode and value in {"--help", "-h", "--version", "-V"}:
            return False
        if option_mode and value in _REMOTE:
            return False
        if option_mode and any(value.startswith(f"{name}=") for name in _REMOTE):
            return False
        if option_mode and value in _NO_VALUE | ({"--last", "--all", "--include-non-interactive"} if resume else set()):
            index += 1
            continue
        if option_mode and value in _ONE_VALUE:
            if index + 1 >= len(argv):
                return False
            index += 2
            continue
        if option_mode and any(value.startswith(f"{name}=") for name in _ONE_VALUE if name.startswith("--")):
            index += 1
            continue
        if option_mode and value.startswith("-") and len(value) > 2 and value[1] in _SHORT_WITH_VALUE:
            index += 1
            continue
        if option_mode and value in {"-i", "--image"}:
            if index + 1 >= len(argv):
                return False
            index += 2
            continue
        if option_mode and value.startswith("-"):
            return False
        if not resume and positional == 0 and value == "resume":
            resume = True
            index += 1
            continue
        if not resume and positional == 0 and value in _NONINTERACTIVE:
            return False
        positional += 1
        if positional > (2 if resume else 1):
            return False
        index += 1
    return True


def is_interactive_agy(argv: list[str]) -> bool:
    if not argv or pathlib.Path(argv[0]).name not in {"agy", "agy.exe"}:
        return False
    index = 1
    while index < len(argv):
        value = argv[index]
        if not value.startswith("-") or value == "--":
            return False
        name, has_value, _ = value.lstrip("-").partition("=")
        if name in _AGY_NO_VALUE or name in _AGY_ONE_VALUE and has_value:
            index += 1
        elif name in _AGY_ONE_VALUE and index + 1 < len(argv):
            index += 2
        else:
            return False
    return True


def _target(process: psutil.Process) -> Target | None:
    try:
        argv = process.cmdline()
        executable = pathlib.Path(process.exe()).resolve()
        stat = executable.stat()
        # 実体の名前は導入形態により対話CLIの名前と一致しない。
        # Claude Codeのネイティブ導入では実体がバージョンを名前に持つファイルであり、  pyfltr: allow-comment
        # npm導入ではNode.jsの実体となるため、argv[0]の名前も判定材料へ含める。
        names = {executable.name.lower()}
        if argv:
            names.add(pathlib.Path(argv[0]).name.lower())
        if names & {"codex", "codex.exe"}:
            # pytoolsのPOSIX配布は公式実体をこの名前のシンボリックリンク経由で起動する。
            if (
                executable.name.lower() in {"codex", "codex.exe"}
                and argv
                and pathlib.Path(argv[0]).name == ".dotfiles-codex-native"
            ):
                argv = [executable.name, *argv[1:]]
            if not sys.platform.startswith("linux") or process.terminal() in {None, "", "?"} or not is_interactive_codex(argv):
                return None
            host = "codex"
        elif names & {"agy", "agy.exe"}:
            if not sys.platform.startswith("linux") or process.terminal() in {None, "", "?"} or not is_interactive_agy(argv):
                return None
            host = "agy"
        elif names & {"claude", "claude.exe", "claude-code", "claude-code.exe"}:
            host = "claude"
        else:
            return None
        return Target(
            process.pid, host, process.create_time(), executable, stat.st_dev, stat.st_ino, process_identity.start_id(process)
        )
    except OSError, psutil.Error:
        return None


def identify_current_host() -> Target | None:
    try:
        ancestors = process_identity.parents(psutil.Process(os.getpid()))
    except psutil.Error:
        return None
    for process in ancestors:
        target = _target(process)
        if target is not None:
            return target
        try:
            argv = process.cmdline()
        except psutil.Error:
            continue
        if any(value in {"app-server", "remote-control"} for value in argv[1:2]):
            return None
    return None


def _same_process(target: Target) -> bool:
    try:
        process = psutil.Process(target.pid)
        executable = pathlib.Path(process.exe()).resolve()
        stat = executable.stat()
        return (
            process_identity.matches(process, target.create_time, target.start_id)
            and executable == target.executable
            and stat.st_dev == target.device
            and stat.st_ino == target.inode
        )
    except OSError, psutil.Error:
        return False


def _function_hook_dir() -> pathlib.Path | None:
    root = _host_homes.claude_config_dir()
    return root / _FUNCTION_HOOK_DIR if root.is_absolute() else None


def function_hook_paths(session_id: str) -> tuple[pathlib.Path, pathlib.Path] | None:
    directory = _function_hook_dir()
    if directory is None or not _SESSION_ID.fullmatch(session_id):
        return None
    return directory / f"marker-{session_id}.txt", directory / f"request-{session_id}.txt"


def rotation_exit_waiting(session_id: str) -> bool:
    paths = function_hook_paths(session_id)
    if paths is None:
        return False
    try:
        return is_rotation_exit_request(paths[1].read_text(encoding="utf-8"))
    except OSError, UnicodeError:
        return False


def is_rotation_exit_request(value: str) -> bool:
    return re.fullmatch(r"rotation:[0-9a-f]{32}:waiting(?::[0-9]+)?", value) is not None


def _request_hook_exit(target: Target, session_id: str | None, *, rotating: bool = False) -> bool:
    if target.host != "claude" or not session_id:
        return False
    paths = function_hook_paths(session_id)
    if paths is None:
        return False
    marker, request = paths
    try:
        if marker.read_text(encoding="utf-8") != "ready" or marker.stat().st_mtime <= target.create_time:
            return False
        content = f"rotation:{uuid.uuid4().hex}:waiting" if rotating else "requested"
        atomic_write(request, content)
    except OSError:
        return False
    return True


def sweep_function_hook_files(*, keep_session_id: str | None = None, clear: bool = False) -> None:
    """期限切れの読込目印・終了要求・定期再確認・利用上限・従来の保存先に残る圧縮の判定記録を回収する。clearでは現行IDも削除する。"""
    directory = _function_hook_dir()
    if directory is None or not directory.is_dir():
        return
    exit_paths = function_hook_paths(keep_session_id) if keep_session_id else None
    own_kinds = ("rotation-verdict", "recheck", "rate-limit", "server-error", "compaction", "restart")
    own_paths = (
        {
            *exit_paths,
            *(directory / f"{kind}-{keep_session_id}.txt" for kind in own_kinds),
        }
        if exit_paths
        else set()
    )
    threshold = time.time() - _STATE_MAX_AGE_SECONDS
    for pattern in (
        "completion-exit-*.txt",
        "marker-*.txt",
        "request-*.txt",
        "rotation-verdict-*.txt",
        "recheck-*.txt",
        "rate-limit-*.txt",
        "server-error-*.txt",
        "compaction-*.txt",
        "restart-*.txt",
        "ui-request-*.txt",
        "ui-response-*.txt",
        "ui-requests/[0-3][0-9a-f]/ui-request-*.txt",
        "ui-requests/[0-3][0-9a-f]/ui-response-*.txt",
    ):
        for path in directory.glob(pattern):
            if pattern.startswith("ui-requests/") and (path.parent.is_symlink() or path.parent.parent.is_symlink()):
                continue
            ui_name = re.fullmatch(r"ui-(?:request|response)-(.+)-[a-f0-9]{32}\.txt", path.name)
            resume_own = pattern in ("rate-limit-*.txt", "server-error-*.txt") and path.name.startswith(
                f"{pattern.removesuffix('*.txt')}{keep_session_id}."
            )
            if own_paths and (path in own_paths or resume_own or ui_name is not None and ui_name[1] == keep_session_id):
                if clear:
                    path.unlink(missing_ok=True)
                continue
            try:
                if path.stat().st_mtime < threshold:
                    path.unlink()
            except FileNotFoundError:
                continue


def request_termination(
    *,
    session_id: str | None = None,
    before_signal: Callable[[Target], None] | None = None,
    defer_to_hook: bool = True,
    rotating: bool = False,
) -> tuple[str, Target | None]:
    """停止対象を停止直前に再識別し、一致した場合だけ単一PIDへ終了要求を送る。 pyfltr: allow-comment

    標準出力と標準エラーへは何も書かない。hookのように出力の形式が別に決まっている
    呼び出し元からの実行を可能にするためである。
    戻り値の状態は次のとおりとする。

    - `unsupported`: 現在の対話CLI本体を一意に識別できない
    - `changed`: 識別後に対象が変化したため停止しない
    - `exit_requested`: Claude Codeのターン完了時に`/exit`を実行する
    - `termination_deferred`: 交代用の安全な終了を予約できず、停止しなかった
    - `terminating`: 単一PIDへ終了要求を送った
    """
    target = identify_current_host()
    if target is None:
        return "unsupported", None
    if not _same_process(target):
        return "changed", target
    if defer_to_hook and _request_hook_exit(target, session_id or os.environ.get("CLAUDE_CODE_SESSION_ID"), rotating=rotating):
        return "exit_requested", target
    if rotating and target.host == "claude":
        return "termination_deferred", target
    if before_signal is not None:
        before_signal(target)
    if os.name == "nt":
        psutil.Process(target.pid).terminate()
    else:
        os.kill(target.pid, signal.SIGTERM)
    return "terminating", target


def _cleanup_for_exit(identifier: str | None, repo: pathlib.Path | None) -> dict:
    orphan_target = None
    orphan_error = None
    if identifier is not None and not is_delegated(os.environ):
        try:
            orphan_target = lane_cleanup.exit_orphan_target(identifier, repo)
        except lane_records.record_errors() as error:
            orphan_error = str(error)
    cleanup = _lane.cleanup_session(identifier, wait_release=False)
    if identifier is not None and orphan_target is not None:
        try:
            lane_cleanup.cleanup_exit_orphans(identifier, orphan_target, pathlib.Path.cwd(), cleanup)
        except lane_records.record_errors() as error:
            orphan_error = str(error)
    if orphan_error is not None:
        cleanup["orphan_cleanup_error"] = orphan_error
        _outcome.report_warning(
            f"終了時に登録外資源の回収を確認できない: {orphan_error}",
            next_action="`atk lane delete --list --repo <統合先worktree>`で残る資源と理由を確認してください",
        )
    if cleanup["retained"]:
        _outcome.report_warning(
            "終了時に回収できない登録済みレーン資源を保持した",
            next_action=(
                f"{cleanup.get('result_path')}の理由を解消し、`atk lane delete --session-id {identifier}`を実行してください"
            ),
        )
    if cleanup.get("orphans", {}).get("retained"):
        _outcome.report_warning(
            "終了時に回収できない登録外資源を保持した",
            next_action="`atk lane delete --list --repo <統合先worktree>`で保持理由と残る資源を確認してください",
        )
    return cleanup


def main(repo: pathlib.Path | None = None) -> int:
    identifier = _lane.current_session_id()
    coordinator = identified_process_loop_session_id(os.environ)
    rotating = coordinator is not None and pending_rotation(identifier or coordinator, os.environ) is not None
    cleanup = {"skipped": "rotation"} if rotating else _cleanup_for_exit(identifier, repo)

    def _before_signal(target: Target) -> None:
        _outcome.report_success(
            f"現在のセッションへ終了要求を送る: {target.host} pid={target.pid}",
            _outcome.ResultKind.VALUE_OUTPUT,
        )
        print(
            json.dumps(
                {
                    "exit_session_invoked": True,
                    "status": "terminating",
                    "host": target.host,
                    "pid": target.pid,
                    "lane_cleanup": cleanup,
                },
                separators=(",", ":"),
            ),
            flush=True,
        )

    status, target = request_termination(before_signal=_before_signal, rotating=rotating)
    if status == "terminating":
        return 0
    if status == "termination_deferred":
        print(json.dumps({"exit_session_invoked": True, "status": status, "lane_cleanup": cleanup}, separators=(",", ":")))
        _outcome.report_warning(
            "交代用の安全な終了要求を保存できなかったため停止しない",
            next_action="終了フックの起動を確認してから `atk agents-exit-session` を再実行してください",
        )
        return 1
    if status == "unsupported":
        print(
            json.dumps({"exit_session_invoked": True, "status": "unsupported", "lane_cleanup": cleanup}, separators=(",", ":"))
        )
        _outcome.report_warning(
            "現在の対話CLI本体を一意に識別できない",
            next_action="対話CLIで実行している場合は /exit または /quit で終了する。IDE拡張やアプリでは操作が不要な場合がある",
        )
        return 0
    if status == "changed":
        print(json.dumps({"exit_session_invoked": True, "status": "changed", "lane_cleanup": cleanup}, separators=(",", ":")))
        _outcome.report_warning(
            "終了対象が識別後に変化したため停止しない",
            next_action="`atk agents-exit-session`を再実行するか、/exitを入力して終了する",
        )
        return 0
    assert target is not None
    if rotating:
        next_action = (
            "ローカルの背景処理が無ければ、ターン終了時に/exitで交代する。"
            "これ以上ツールを呼ばず、送達済み本文を再掲せずターンを終える。"
        )
    else:
        next_action = (
            "ターンを終えると/exitでセッションを終了する。これ以上ツールを呼ばず、"
            "完了報告の手順書`agent-toolkit:report-to-user/SKILL.md`の工程7に従い、"
            "送達済み本文を再掲せずターンを終えよ。"
        )
    _outcome.report_success(
        next_action,
        _outcome.ResultKind.VALUE_OUTPUT,
    )
    print(
        json.dumps(
            {
                "exit_session_invoked": True,
                "status": "exit_requested",
                "host": target.host,
                "pid": target.pid,
                "next_action": next_action,
                "lane_cleanup": cleanup,
            },
            separators=(",", ":"),
        ),
        flush=True,
    )
    return 0


_COMPLETION_RETRY = (
    "送信の成功（ok: true）を確かめた後、別のツール呼び出しで atk agents-exit-session --after-completion を実行してください。"
)
_COMPLETION_MISSING_NEXT_ACTION: dict[completion_exit.MissingDelivery, str] = {
    "failed": "このターンの完了報告の送達に失敗しました。送達結果のエラーを解消し、" + _COMPLETION_RETRY,
    "previous-turn": (
        "前のターンの完了報告では自動終了できないため、このターンの完了報告が未送信なら送信してください。" + _COMPLETION_RETRY
    ),
    "missing-copy": (
        "完了報告の送達は成功しましたが、この会話の本文の写しを確認できません。本文は再送しないで、/exitで終了してください。"
    ),
    "unconfirmed": (
        "今の記録では送達の成功を確認できません。送信と終了要求を同じREPLスクリプトに置いた場合は、"
        "スクリプトの完了を待ってください。送達結果を確認し、未送信と分かったら完了報告を送信してください。" + _COMPLETION_RETRY
    ),
}


def request_completion_exit() -> int:
    launch = os.environ.get(completion_exit.LAUNCH_ENV, "")
    session = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    path = completion_exit.state_path(launch)
    if path is None:
        print("自動終了しない: 対象のランチャーから起動していない")
        return 0
    if completion_exit.DISABLE_ENV in os.environ or "AGENT_TOOLKIT_DELEGATED_SESSION" in os.environ:
        print("自動終了しない: 無効化設定があるか、委譲セッションである")
        return 0
    target = identify_current_host()
    paths = function_hook_paths(session)
    try:
        if target is None or target.host != "claude" or paths is None:
            print("自動終了しない: 対象のClaude Code会話を識別できない")
            return 0
        marker, _ = paths
        if marker.read_text(encoding="utf-8") != "ready" or marker.stat().st_mtime <= target.create_time:
            print("自動終了しない: 現在の会話にFunction hooksの読込目印がない")
            return 0
        record = completion_exit.record_path(session)
        entries = transcript.read_transcript_entries(str(record)) if record is not None else []
        delivered = completion_exit.current_reports(entries, session=session)
        if not delivered:
            reason = completion_exit.missing_delivery(entries)
            print(f"自動終了しない: {_COMPLETION_MISSING_NEXT_ACTION[reason]}")
            return 0
        completion_exit.write_state(path, {"status": "requested", "session": session, "call": next(reversed(delivered))})
    except OSError as error:
        print(f"自動終了しない: 読込目印または状態ファイルを処理できない: {error}")
        return 0
    print("ターンの終了時に自動終了を判定します。追加のツールを呼ばず、通常どおりターンを終えてください。")
    return 0


def build_parser(parser: argparse.ArgumentParser) -> None:
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--after-completion", action="store_true", help="送達済みの完了報告と結び付けて自動終了を求める")
    options.add_argument("--repo", type=pathlib.Path, help="登録外資源の回収基準となる、確認済みの統合先worktree")


def dispatch(args: argparse.Namespace) -> int:
    return request_completion_exit() if args.after_completion else main(args.repo)
