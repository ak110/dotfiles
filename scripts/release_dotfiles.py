#!/usr/bin/env -S uv run --frozen python
"""dotfilesのリリースbranchを、CIが成功したdevelopの候補から作る。  pyfltr: allow-comment

`candidate`は便の締切までにpush CIが成功したdevelopの最新のcommitを選び、採番が要るプラグインを示す。
`prepare`は候補をcheckoutした別のworktreeで、公開済みmasterの取り込み・採番・生成物の同期・commitを行い、
originに無いrelease branchを作ってpushする。同名のbranchがoriginにあればpushせずに失敗する。
採番と生成物の同期には候補自身のscriptsを使うため、本スクリプトを持たない世代の候補も扱える。
手順は`.claude/skills/release-dotfiles/SKILL.md`にある。
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys

import check_plugin_version
from agent_toolkit._git import release_content

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_BUMP_KINDS = ("patch", "minor", "major")
_WI_LINE = re.compile(r"^WI:\s*(\S+)", re.MULTILINE)


def _git(repo: pathlib.Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8", check=check)


def _oid(repo: pathlib.Path, revision: str) -> str:
    return _git(repo, "rev-parse", "--verify", f"{revision}^{{commit}}").stdout.strip()


def _is_ancestor(repo: pathlib.Path, ancestor: str, descendant: str) -> bool:
    return _git(repo, "merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode == 0


def successful_develop_runs() -> list[dict[str, str]]:
    fields = "headSha,updatedAt,url"
    argv = ["gh", "run", "list", "--workflow", "ci.yaml", "--branch", "develop", "--event", "push"]
    argv += ["--status", "success", "--limit", "100", "--json", fields]
    return json.loads(subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", check=True).stdout)


def _wi_commits(repo: pathlib.Path, master: str, develop: str, names: tuple[str, ...]) -> list[str]:
    log = _git(repo, "log", "--format=%H%x00%B%x1e", f"{master}..{develop}").stdout
    records = [record.strip("\n").split("\x00", 1) for record in log.split("\x1e")]
    commits = []
    for name in names:
        found = [fields[0] for fields in records if len(fields) == 2 and name in _WI_LINE.findall(fields[1])]
        if not found:
            raise ValueError(f"WI {name} を記すcommitがmasterへ未反映のdevelopに無い")
        commits += found
    return commits


def select_candidate(
    repo: pathlib.Path, cutoff: datetime.datetime, runs: list[dict[str, str]], required_wis: tuple[str, ...] = ()
) -> dict[str, object]:
    develop, master = _oid(repo, "origin/develop"), _oid(repo, "origin/master")
    required = _wi_commits(repo, master, develop, required_wis)
    best: dict[str, str] | None = None
    for run in runs:
        finished = datetime.datetime.fromisoformat(run["updatedAt"])
        sha = run["headSha"]
        if finished > cutoff or not _is_ancestor(repo, sha, develop):
            continue
        if not all(_is_ancestor(repo, commit, sha) for commit in required):
            continue
        if best is None or (best["headSha"] != sha and _is_ancestor(repo, best["headSha"], sha)):
            best = run
    result: dict[str, object] = {"develop": develop, "master": master, "cutoff": cutoff.isoformat()}
    if best is None:
        if required:
            reason = f"締切までに{'、'.join(required_wis)}の修正を含むdevelopのcommitのCIが成功していない"
            return {**result, "candidate": None, "reason": reason}
        return {**result, "candidate": None, "reason": "締切までにCIが成功したdevelopのcommitが無い"}
    candidate = best["headSha"]
    unreleased = release_content.unreleased(repo, master, candidate)
    if unreleased is None:
        raise ValueError(f"候補{candidate}とmaster{master}の内容を比べられない")
    if not unreleased:
        return {**result, "candidate": None, "reason": "候補にmasterへ未反映の変更が無い"}
    commits = _git(repo, "rev-list", "--count", f"{master}..{candidate}").stdout.strip()
    bumps = check_plugin_version.check(repo, base=master, current=candidate)
    statusline = bool(_git(repo, "diff", "--name-only", master, candidate, "--", "rust/claude-statusline").stdout.strip())
    return {
        **result,
        "candidate": candidate,
        "ci_run": best["url"],
        "unreleased_commits": int(commits),
        "plugins_to_bump": bumps,
        "statusline_changed": statusline,
    }


def _run_candidate_script(repo: pathlib.Path, script: str, *args: str) -> None:
    # 候補の世代の実装と依存で動かすため、候補のworktreeの仮想環境で起動する。  pyfltr: allow-comment
    environment = {name: value for name, value in os.environ.items() if name != "VIRTUAL_ENV"}
    argv = ["uv", "run", "--frozen", "python", f"scripts/{script}", *args]
    subprocess.run(argv, cwd=repo, env=environment, check=True)


def prepare(repo: pathlib.Path, candidate: str, branch: str, bumps: list[str]) -> dict[str, object]:
    if not branch.startswith("release/"):
        raise ValueError("release branchの名前はrelease/で始める")
    if _oid(repo, "HEAD") != candidate:
        raise ValueError(f"作業ツリーのHEADが候補{candidate}と異なる")
    if _git(repo, "status", "--porcelain").stdout.strip():
        raise ValueError("作業ツリーに未commitの変更がある")
    ref = f"refs/heads/{branch}"
    listed = _git(repo, "ls-remote", "--exit-code", "origin", ref, check=False)
    if listed.returncode == 0:
        raise ValueError(f"originに{branch}が既にある。release branchは新しく作る")
    if listed.returncode != 2:
        raise ValueError(f"originの{branch}の有無を確かめられない: {listed.stderr.strip()}")
    master = _oid(repo, "origin/master")
    if not _is_ancestor(repo, master, "HEAD"):
        merged = _git(repo, "merge", "--no-ff", "--no-edit", "-m", f"Merge {master[:12]} into release", master, check=False)
        if merged.returncode:
            _git(repo, "merge", "--abort", check=False)
            raise ValueError(f"公開済みmasterの取り込みが競合した: {merged.stdout.strip()}")
    for bump in bumps:
        plugin, _, kind = bump.partition("=")
        if kind not in _BUMP_KINDS:
            raise ValueError(f"--bumpは<プラグイン名>=<{'|'.join(_BUMP_KINDS)}>で指定する: {bump}")
        _run_candidate_script(repo, "agent_toolkit_bump.py", "--plugin", plugin, kind)
    _run_candidate_script(repo, "sync_generated_files.py")
    _git(repo, "add", "-A")
    if _git(repo, "diff", "--cached", "--quiet", check=False).returncode:
        _git(repo, "commit", "--quiet", "-m", f"chore(release): {branch.removeprefix('release/')}の便を採番する")
    if failures := check_plugin_version.check(repo, base=master, current="HEAD"):
        raise ValueError("採番が足りない: " + " ".join(failures))
    head = _oid(repo, "HEAD")
    # 確認からpushまでの間に作られたbranchへも積まないよう、宛先が無いことをpushの条件にする。  pyfltr: allow-comment
    pushed = _git(repo, "push", "--porcelain", f"--force-with-lease={ref}:", "origin", f"{head}:{ref}", check=False)
    # 同じOIDのbranchが先に作られるとpushは「up to date」で成功するため、新規作成だけを成功とする。  pyfltr: allow-comment
    if not any(line.split("\t")[:2] == ["*", f"{head}:{ref}"] for line in pushed.stdout.splitlines()):
        raise ValueError(f"{branch}を新しく作れなかった: {(pushed.stdout + pushed.stderr).strip()}")
    return {"branch": branch, "head": head, "candidate": candidate, "master": master}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    select = commands.add_parser("candidate", help="締切までにCIが成功したdevelopの最新のcommitを選ぶ。")
    select.add_argument("--cutoff", type=datetime.datetime.fromisoformat, required=True, help="締切（時差付きISO 8601）。")
    select.add_argument(
        "--require-wi", action="append", default=[], help="緊急便で候補に含める修正のWI名（commitのWI:行）。複数指定可能。"
    )
    prepare_help = "候補をcheckoutした作業ツリーで採番し、originに無いrelease branchを作ってpushする。"
    build = commands.add_parser(
        "prepare",
        help=prepare_help,
        description=prepare_help
        + "同名のbranchがoriginに既にあれば、pushせずに失敗する。"
        + "pushは作ったcommitの完全OIDからrefs/heads/<--branch>への新規作成に限る。",
    )
    build.add_argument("--worktree", type=pathlib.Path, required=True, help="候補のOIDをcheckoutしたworktreeの絶対パス。")
    build.add_argument("--candidate", required=True, help="candidateが選んだ完全OID。")
    build.add_argument(
        "--branch", required=True, help="release/<YYYY-MM-DD>-<HH>（緊急便はrelease/<YYYY-MM-DD>-urgent-<HHMM>）。"
    )
    build.add_argument("--bump", action="append", default=[], help="<プラグイン名>=<patch|minor|major>。複数指定可能。")
    args = parser.parse_args(argv)
    try:
        repo = args.worktree if args.command == "prepare" else pathlib.Path.cwd()
        if not repo.is_absolute():
            raise ValueError("--worktreeは絶対パスで指定する")
        repo = pathlib.Path(_git(repo, "rev-parse", "--show-toplevel").stdout.strip())
        _git(repo, "fetch", "--quiet", "origin", "develop", "master")
        if args.command == "candidate":
            if args.cutoff.tzinfo is None:
                raise ValueError("--cutoffは時差付きで指定する")
            result = select_candidate(repo, args.cutoff, successful_develop_runs(), tuple(args.require_wi))
        else:
            result = prepare(repo, args.candidate, args.branch, args.bump)
    except (OSError, ValueError, subprocess.CalledProcessError, check_plugin_version.CheckError) as error:
        detail = error.stderr if isinstance(error, subprocess.CalledProcessError) and error.stderr else ""
        print(f"{error} {detail}".strip(), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("candidate", True) else 1


if __name__ == "__main__":
    sys.exit(main())
