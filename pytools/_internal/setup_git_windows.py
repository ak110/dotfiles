"""WinGetで導入したGit for Windowsを更新する。  pyfltr: allow-comment

`C:\\Program Files\\Git`への導入の更新には管理者の確認（UAC）が要る。
自動の更新が確認の画面で止まらないよう、対話の端末から実行した時だけ更新し、それ以外では更新があることを伝える。
"""

import ntpath
import os
import re
import shutil
import sys
from pathlib import Path, PureWindowsPath

import psutil

from pytools._internal import common, log_format, post_apply_outcome, setup_cli_common, winget, winutils

_PACKAGE = "Git.Git"
_QUERY_TIMEOUT = 120

# `winget list`の行（例: `Git  Git.Git 2.56.1.2 2.57.0 winget`）。見出しは表示言語で変わる。  pyfltr: allow-comment
# 更新できる版の列は、更新がある時だけ現れる。  pyfltr: allow-comment
_LISTED = re.compile(r"\sGit\.Git\s+(?:[<>]\s*)?(\d\S*)\s+(\d\S*)\s")

# 権限がなく実行ファイルの場所を読めないプロセスのうち、Git for Windowsが持つ実行名。  pyfltr: allow-comment
_PROCESS_NAMES = frozenset({"git.exe", "bash.exe", "sh.exe", "mintty.exe", "git-bash.exe", "git-cmd.exe"})


def run() -> post_apply_outcome.PostApplyOutcome:
    """更新があれば、端末から実行した時は更新し、それ以外では知らせる。  pyfltr: allow-comment"""
    available = _available_version()
    if available is None:
        return post_apply_outcome.PostApplyOutcome()
    command = winget.upgrade_command(_PACKAGE)
    if not _is_interactive():
        return _notice(f"Git {available}へ更新できる。管理者の確認が要るため、端末で次のコマンドを実行する。", command)
    if _is_in_use():
        return _notice(
            f"Git {available}への更新を、gitかGit Bashを使用中のため見送った。"
            "閉じてから、PowerShellかコマンドプロンプトで`update-dotfiles`を再実行する。"
        )
    # 工程のログは終わった後にまとめて出るため、確認の画面より前に読めるよう直接表示する。  pyfltr: allow-comment
    print(log_format.format_status("git", f"{available}へ更新する。管理者の確認の画面が出たら許可する"), flush=True)
    return post_apply_outcome.PostApplyOutcome(changed=winget.upgrade(_PACKAGE, tag="git", label="Git"))


def is_installed() -> bool:
    """この工程が更新しうる導入かを返す。端末から実行した時以外は更新しない。  pyfltr: allow-comment"""
    return _is_interactive() and shutil.which("winget") is not None and winutils.read_git_install_path() is not None


def is_usable() -> bool:
    git = shutil.which("git")
    return setup_cli_common.is_usable(Path(git) if git else None, tag="git")


def _notice(message: str, command: str | None = None) -> post_apply_outcome.PostApplyOutcome:
    return post_apply_outcome.PostApplyOutcome(
        notices=(post_apply_outcome.PostApplyNotice(message, command=command, warning=False),)
    )


def _available_version() -> str | None:
    """WinGetで導入したGitに更新がある時だけ、更新できる版を返す。照会の失敗は更新なしとして扱う。  pyfltr: allow-comment"""
    if shutil.which("winget") is None:
        return None
    result = common.run_subprocess(
        ["winget", "list", "--id", _PACKAGE, "--exact", "--accept-source-agreements", "--disable-interactivity"],
        timeout=_QUERY_TIMEOUT,
        tag="git",
    )
    if result is None or result.returncode != 0:
        return None
    match = _LISTED.search(common.strip_ansi(result.stdout))
    return match[2] if match else None


def _is_interactive() -> bool:
    return sys.stdin is not None and sys.stdin.isatty() and os.environ.get("AGENT_TOOLKIT_PROCESS_LOOP_SESSION") != "1"


def _is_in_use() -> bool:
    install = winutils.read_git_install_path()
    root = PureWindowsPath(ntpath.normpath(install)) if install else None
    for process in psutil.process_iter():
        try:
            try:
                if root is not None and PureWindowsPath(process.exe()).is_relative_to(root):
                    return True
            except psutil.AccessDenied:
                if process.name().lower() in _PROCESS_NAMES:
                    return True
        except psutil.Error:
            continue
    return False
