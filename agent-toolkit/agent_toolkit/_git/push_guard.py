import re
import subprocess
from collections.abc import Iterable
from pathlib import Path

from agent_toolkit._common.public_terms import find_matches
from agent_toolkit._git import command
from agent_toolkit._git.push_content import push_content

UNCHECKED = "非公開の語の一覧が空か読めないため、照合せずに送信します。"


def remote_tips(repo: Path, url: str) -> set[str]:
    if not url:
        raise ValueError("送信先が指定されていません")
    output = command.run(
        ["ls-remote", "--refs", "--", url],
        repo,
        text=True,
        check=True,
        capture_output=True,
    ).stdout
    tips = set()
    for line in output.splitlines():
        oid, sep, ref = line.partition("\t")
        if not sep or not ref.startswith("refs/") or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", oid):
            raise ValueError("送信先のref一覧の形式が不正です")
        tips.add(oid)
    return tips


def check_updates(
    repo: Path, url: str, updates: Iterable[str], terms: tuple[str, ...], *, private: bool
) -> tuple[list[str], str]:
    if private:
        return [], ""
    if not terms:
        return [], UNCHECKED
    try:
        contents = push_content(repo, updates, remote_tips=remote_tips(repo, url))
        matches = find_matches(contents, terms)
    except OSError, ValueError, subprocess.SubprocessError:
        return ["送信範囲を確認できません。接続と手元の履歴を確認し、再度送信してください。"], ""
    return [f"{match.location}: 非公開の語 {match.term!r} を取り除いてください。" for match in matches], ""
