"""コミットの書式と、公開前に検査するコミットの範囲を共有する。pyfltr: allow-comment"""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
from collections.abc import Callable, Iterable
from typing import NamedTuple

from agent_toolkit._git import command as git_command


class Diagnostic(NamedTuple):
    body: str
    fix: str


GIT_COMMIT_SEPARATOR_MISSING = Diagnostic(
    "`commit`の件名と本文の間の空行が欠けている。",
    "件名の次に空行を1行入れてください。",
)
GIT_COMMIT_WI_NOT_TRAILER = Diagnostic(
    "`WI:`行がGitの`trailer`として読まれない（末尾の段落の外にあるか、`trailer`でない行と同じ段落にある）。"
    "統合の事前検査は`trailer`でWIと`commit`の対応を読むため、統合の時点で止まる。",
    "`WI:`行を末尾の`Co-Authored-By:`行と同じ段落へ、空行を入れずに置いてください。"
    "`commit`済みなら`git commit --amend`で本文を直してください。",
)
_ZERO_OID = re.compile(r"0+")
_AGENT_TRAILER = re.compile(r"^Co-Authored-By:.*<noreply@[^>]*>\s*$", re.IGNORECASE | re.MULTILINE)


_WORK_ITEM_FILENAME_PATTERN = re.compile(r"(?<![0-9A-Za-z_-])\d{8}-\d{6}-\d{3}\.md(?![0-9A-Za-z_.-])")
_WI_TRAILER_PATTERN = re.compile(r"(?m)^WI: \d{8}-\d{6}-\d{3}\.md[ \t]*$")


_WI_LINE_PATTERN = re.compile(r"(?m)^WI: *(\S.*?)[ \t]*$")


def _wi_lines_outside_trailers(message: str, cwd: pathlib.Path | None, env: dict[str, str] | None) -> bool:
    """Gitの`interpret-trailers`が読まない`WI:`行があるかを返す。pyfltr: allow-comment"""
    lines = {match.group(1) for match in _WI_LINE_PATTERN.finditer(message)}
    if not lines:
        return False
    parsed = git_command.run(
        ["interpret-trailers", "--parse"],
        cwd,
        env=env,
        input=message,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout
    trailers = {match.group(1) for match in _WI_LINE_PATTERN.finditer(parsed)}
    return not lines <= trailers


def message_violations(
    messages: Iterable[str],
    *,
    cwd: pathlib.Path | None = None,
    env: dict[str, str] | None = None,
    report_error: Callable[[Exception], None] | None = None,
) -> list[Diagnostic]:
    violations: list[Diagnostic] = []
    for message in messages:
        if match := _WORK_ITEM_FILENAME_PATTERN.search(_WI_TRAILER_PATTERN.sub("", message)):
            violations.append(
                Diagnostic(
                    f"コミットメッセージに作業項目のファイル名（`{match.group()}`）が含まれている。",
                    "公開するコミットへ作業項目のファイル名を書かないでください。メッセージから作業項目"
                    "のファイル名を含む行を除いてください。",
                )
            )
        lines = message.splitlines()
        if len(lines) > 1 and lines[1].strip():
            violations.append(GIT_COMMIT_SEPARATOR_MISSING)
        try:
            if _wi_lines_outside_trailers(message, cwd, env):
                violations.append(GIT_COMMIT_WI_NOT_TRAILER)
        except (OSError, subprocess.SubprocessError) as error:
            if report_error is not None:
                report_error(error)
    return violations


class PublicationScan(NamedTuple):
    violations: list[tuple[str, str, list[str]]]
    errors: list[str]


def scan_publication(
    updates: Iterable[tuple[str, str]],
    git: Callable[..., str],
    *,
    cwd: pathlib.Path | None = None,
    env: dict[str, str] | None = None,
) -> PublicationScan:
    if not git("for-each-ref", "--format=%(refname)", "refs/remotes").strip():
        return PublicationScan([], [])
    commits: dict[str, None] = {}
    for local_oid, remote_oid in updates:
        excluded = [] if _ZERO_OID.fullmatch(remote_oid) else [remote_oid]
        listed = git("rev-list", "--reverse", local_oid, "--not", *excluded, "--remotes")
        commits.update(dict.fromkeys(listed.split()))
    found = []
    errors: list[str] = []
    for oid in commits:
        try:
            message = git("log", "-1", "--format=%B", oid).rstrip("\n")
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            errors.append(f"{oid[:12]}: {error}")
            continue
        if not _AGENT_TRAILER.search(message):
            continue
        commit_errors: list[Exception] = []
        violations = message_violations((message,), cwd=cwd, env=env, report_error=commit_errors.append)
        errors.extend(f"{oid[:12]}: {error}" for error in commit_errors)
        if violations:
            found.append((oid, message.partition("\n")[0], [violation.body for violation in violations]))
    return PublicationScan(found, errors)


def verify_publication_candidate(worktree: pathlib.Path, candidate: str, destination_branch: str) -> dict[str, str]:
    """取得済みの公開基点と候補を、pre-pushと同じ書式で検査する。pyfltr: allow-comment"""
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}

    def git(*args: str) -> str:
        return git_command.run(
            list(args), worktree, env=env, capture_output=True, check=True, text=True, recover_stale_lock=False
        ).stdout

    try:
        if check_disabled(env, worktree=worktree):
            return {"status": "unverified", "reason": f"{_PUSH_CHECK_KEY}がfalse"}
        destination = f"refs/heads/{destination_branch}"
        tracking = git("for-each-ref", "--format=%(upstream)", destination).strip()
        if not tracking.startswith("refs/remotes/"):
            return {"status": "unverified", "reason": "公開先のリモート追跡refを確定できない"}
        base = git("rev-parse", "--verify", f"{tracking}^{{commit}}").strip()
        scan = scan_publication([(candidate, base)], git, cwd=worktree, env=env)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError(f"公開候補のcommit書式を検査できない: {error}。公開先の取得済みの基点を確かめる") from error
    if scan.violations or scan.errors:
        lines = diagnostic_lines(scan.violations)
        if scan.errors:
            lines.append("検査できないcommitがある: " + "。".join(scan.errors))
        reason = "書式に誤りがある" if scan.violations else "書式を検査できない"
        raise ValueError(f"公開候補の未公開commitの{reason}（基点: {tracking} {base}）:\n" + "\n".join(lines))
    return {"status": "passed", "tracking_ref": tracking, "base": base, "candidate": candidate}


def diagnostic_lines(found: Iterable[tuple[str, str, list[str]]]) -> list[str]:
    return [f"- {oid[:12]} {subject}: {' '.join(violations)}" for oid, subject, violations in found]


_PUSH_CHECK_KEY = "agent-toolkit.pushFormatCheck"


def check_disabled(original: dict[str, str], *, worktree: pathlib.Path | None = None) -> bool:
    result = git_command.run(
        ["config", "--type=bool", "--get", _PUSH_CHECK_KEY],
        worktree,
        env=original,
        capture_output=True,
        check=False,
        text=True,
        recover_stale_lock=False,
    )
    return result.returncode == 0 and result.stdout.strip() == "false"
