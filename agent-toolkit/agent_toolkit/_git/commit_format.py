from __future__ import annotations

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
    "コミットの件名と本文の間の空行が欠けている。",
    "件名の次に空行を1行入れてください。",
)
GIT_COMMIT_WI_NOT_TRAILER = Diagnostic(
    "`WI:`行がGitのトレーラーとして読まれない（末尾の段落の外にあるか、トレーラーでない行と同じ段落にある）。"
    "統合の事前検査はトレーラーでWIとコミットの対応を読むため、統合の時点で止まる。",
    "`WI:`行を末尾の`Co-Authored-By:`行と同じ段落へ、空行を入れずに置いてください。"
    "コミット済みなら`git commit --amend`で本文を直してください。",
)
_ZERO_OID = re.compile(r"0+")
_AGENT_TRAILER = re.compile(r"^Co-Authored-By:.*<noreply@[^>]*>\s*$", re.IGNORECASE | re.MULTILINE)


_WORK_ITEM_FILENAME_PATTERN = re.compile(r"(?<![0-9A-Za-z_-])\d{8}-\d{6}-\d{3}\.md(?![0-9A-Za-z_.-])")
_WI_TRAILER_PATTERN = re.compile(r"(?m)^WI: \d{8}-\d{6}-\d{3}\.md[ \t]*$")


_WI_LINE_PATTERN = re.compile(r"(?m)^WI: *(\S.*?)[ \t]*$")


def _wi_lines_outside_trailers(message: str, cwd: pathlib.Path | None, env: dict[str, str] | None, *, strict: bool) -> bool:
    lines = {match.group(1) for match in _WI_LINE_PATTERN.finditer(message)}
    if not lines:
        return False
    try:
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
    except OSError, subprocess.SubprocessError:
        if strict:
            raise
        return False
    trailers = {match.group(1) for match in _WI_LINE_PATTERN.finditer(parsed)}
    return not lines <= trailers


def message_violations(
    messages: Iterable[str], *, cwd: pathlib.Path | None = None, env: dict[str, str] | None = None, strict: bool = False
) -> list[Diagnostic]:
    violations: list[Diagnostic] = []
    for message in messages:
        if match := _WORK_ITEM_FILENAME_PATTERN.search(_WI_TRAILER_PATTERN.sub("", message)):
            violations.append(
                Diagnostic(
                    f"コミットメッセージにWIのファイル名（`{match.group()}`）が含まれている。",
                    "公開するコミットへWIのファイル名を書かないでください。メッセージからWI"
                    "のファイル名を含む行を除いてください。",
                )
            )
        lines = message.splitlines()
        if len(lines) > 1 and lines[1].strip():
            violations.append(GIT_COMMIT_SEPARATOR_MISSING)
        if _wi_lines_outside_trailers(message, cwd, env, strict=strict):
            violations.append(GIT_COMMIT_WI_NOT_TRAILER)
    return violations


def publication_violations(
    updates: Iterable[tuple[str, str]],
    git: Callable[..., str],
    *,
    cwd: pathlib.Path | None = None,
    env: dict[str, str] | None = None,
) -> list[tuple[str, str, list[str]]]:
    if not git("for-each-ref", "--format=%(refname)", "refs/remotes").strip():
        return []
    commits: dict[str, None] = {}
    for local_oid, remote_oid in updates:
        excluded = [] if _ZERO_OID.fullmatch(remote_oid) else [remote_oid]
        listed = git("rev-list", "--reverse", local_oid, "--not", *excluded, "--remotes")
        commits.update(dict.fromkeys(listed.split()))
    return _format_violations(commits, git, cwd=cwd, env=env)


def _format_violations(
    commits: Iterable[str], git: Callable[..., str], *, cwd: pathlib.Path | None, env: dict[str, str] | None
) -> list[tuple[str, str, list[str]]]:
    found = []
    for oid in commits:
        message = git("log", "-1", "--format=%B", oid).rstrip("\n")
        if not _AGENT_TRAILER.search(message):
            continue
        violations = message_violations((message,), cwd=cwd, env=env, strict=True)
        if violations:
            found.append((oid, message.partition("\n")[0], [violation.body for violation in violations]))
    return found


def _candidate_git(worktree: pathlib.Path) -> tuple[dict[str, str], Callable[..., str]]:
    env = git_command.repository_environment(GIT_NO_LAZY_FETCH="1")

    def git(*args: str) -> str:
        return git_command.run(
            list(args), worktree, env=env, capture_output=True, check=True, text=True, recover_stale_lock=False
        ).stdout

    return env, git


def candidate_violations(worktree: pathlib.Path, candidate: str, *published: str, remote: str = "origin") -> list[str]:
    """同じリモートの別のブランチは、候補のCIや受け渡しで送っただけのものがあるため、公開済みとみなさない。
    別のリモートから届くコミットは、取り込んだ他リポジトリの公開済みの履歴である。
    pyfltr: allow-comment(判断の理由)
    """
    env, git = _candidate_git(worktree)
    if check_disabled(env, worktree=worktree):
        return []
    listed = git("rev-list", "--reverse", candidate, "--not", *published, f"--exclude={remote}/*", "--remotes")
    return diagnostic_lines(_format_violations(listed.split(), git, cwd=worktree, env=env))


def require_candidate_format(
    worktree: pathlib.Path, candidate: str, base_name: str, *published: str, remote: str = "origin"
) -> None:
    try:
        found = candidate_violations(worktree, candidate, *published, remote=remote)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError(f"渡すコミットの書式を検査できない: {error}。公開先の取得済みの基点を確かめる") from error
    if found:
        raise ValueError(
            f"渡すコミットの本文の書式に誤りがある（基点: {base_name}）:\n"
            + "\n".join(found)
            + "\n対処: 先端なら`git commit --amend`、ほかは`git rebase -i <最も古い該当コミット>^`の`reword`で本文を直す"
        )


def verify_publication_candidate(worktree: pathlib.Path, candidate: str, destination_branch: str) -> dict[str, str]:
    env, git = _candidate_git(worktree)
    try:
        if check_disabled(env, worktree=worktree):
            return {"status": "unverified", "reason": f"{_PUSH_CHECK_KEY}がfalse"}
        destination = f"refs/heads/{destination_branch}"
        upstream = git("for-each-ref", "--format=%(upstream:remotename) %(upstream)", destination)
        remote, _, tracking = upstream.strip().partition(" ")
        if not tracking.startswith("refs/remotes/"):
            return {"status": "unverified", "reason": "公開先のリモート追跡refを確定できない"}
        base = git("rev-parse", "--verify", f"{tracking}^{{commit}}").strip()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError(f"渡すコミットの書式を検査できない: {error}。公開先の取得済みの基点を確かめる") from error
    base_name = f"{tracking.removeprefix('refs/remotes/')}の{base[:10]}"
    require_candidate_format(worktree, candidate, base_name, base, remote=remote)
    return {"status": "passed", "tracking_ref": tracking, "base": base, "candidate": candidate}


def diagnostic_lines(found: Iterable[tuple[str, str, list[str]]]) -> list[str]:
    return [f"- {oid[:12]} {subject}: {' '.join(violations)}" for oid, subject, violations in found]


# 未公開の判定は押し先の追跡参照からの到達で行うため、
# 他リポジトリの公開済み履歴を取り込んだリポジトリでは誤って対象に入る。
# 取り込み元はフックから判定できず、committerの日時で推定すると古い日時のコミットを漏らすため、
# 取り込み側がこの設定で検査を外す。 pyfltr: allow-comment(判断の理由)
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
