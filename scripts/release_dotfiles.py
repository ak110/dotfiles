#!/usr/bin/env -S uv run --frozen python
"""dotfilesのリリースbranchを、CIが成功したdevelopの候補から作る。  pyfltr: allow-comment

`candidate`は便の締切までにpush CIが成功したdevelopの最新のcommitを選び、採番が要るプラグインを示す。
`prepare`は候補をcheckoutしたworktreeで、公開済みmasterの取り込み・採番・生成物の同期・commitを行い、
release branchへpushする。手順は`.claude/skills/release-dotfiles/SKILL.md`にある。
"""

from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import subprocess
import sys

import check_plugin_version

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_BUMP_KINDS = ("patch", "minor", "major")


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


def select_candidate(repo: pathlib.Path, cutoff: datetime.datetime, runs: list[dict[str, str]]) -> dict[str, object]:
    develop, master = _oid(repo, "origin/develop"), _oid(repo, "origin/master")
    best: dict[str, str] | None = None
    for run in runs:
        finished = datetime.datetime.fromisoformat(run["updatedAt"])
        sha = run["headSha"]
        if finished > cutoff or not _is_ancestor(repo, sha, develop):
            continue
        if best is None or (best["headSha"] != sha and _is_ancestor(repo, best["headSha"], sha)):
            best = run
    result: dict[str, object] = {"develop": develop, "master": master, "cutoff": cutoff.isoformat()}
    if best is None:
        return {**result, "candidate": None, "reason": "締切までにCIが成功したdevelopのcommitが無い"}
    candidate = best["headSha"]
    unreleased = _git(repo, "rev-list", "--count", "--no-merges", f"{master}..{candidate}").stdout.strip()
    if unreleased == "0":
        return {**result, "candidate": None, "reason": "候補にmasterへ未反映の変更が無い"}
    bumps = check_plugin_version.check(repo, base=master, current=candidate)
    statusline = bool(_git(repo, "diff", "--name-only", master, candidate, "--", "rust/claude-statusline").stdout.strip())
    return {
        **result,
        "candidate": candidate,
        "ci_run": best["url"],
        "unreleased_commits": int(unreleased),
        "plugins_to_bump": bumps,
        "statusline_changed": statusline,
    }


def prepare(repo: pathlib.Path, candidate: str, branch: str, bumps: list[str]) -> dict[str, object]:
    if not branch.startswith("release/"):
        raise ValueError("release branchの名前はrelease/で始める")
    if _oid(repo, "HEAD") != candidate:
        raise ValueError(f"作業ツリーのHEADが候補{candidate}と異なる")
    if _git(repo, "status", "--porcelain").stdout.strip():
        raise ValueError("作業ツリーに未commitの変更がある")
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
        subprocess.run(
            [sys.executable, str(repo / "scripts/agent_toolkit_bump.py"), "--plugin", plugin, kind], cwd=repo, check=True
        )
    subprocess.run([sys.executable, str(repo / "scripts/sync_generated_files.py")], cwd=repo, check=True)
    _git(repo, "add", "-A")
    if _git(repo, "diff", "--cached", "--quiet", check=False).returncode:
        _git(repo, "commit", "--quiet", "-m", f"chore(release): {branch.removeprefix('release/')}の便を採番する")
    if failures := check_plugin_version.check(repo, base=master, current="HEAD"):
        raise ValueError("採番が足りない: " + " ".join(failures))
    head = _oid(repo, "HEAD")
    _git(repo, "push", "--quiet", "origin", f"{head}:refs/heads/{branch}")
    return {"branch": branch, "head": head, "candidate": candidate, "master": master}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    select = commands.add_parser("candidate", help="締切までにCIが成功したdevelopの最新のcommitを選ぶ。")
    select.add_argument("--cutoff", type=datetime.datetime.fromisoformat, required=True, help="締切（時差付きISO 8601）。")
    build = commands.add_parser("prepare", help="候補をcheckoutした作業ツリーで採番し、release branchへpushする。")
    build.add_argument("--candidate", required=True, help="candidateが選んだ完全OID。")
    build.add_argument(
        "--branch", required=True, help="release/<YYYY-MM-DD>-<HH>（緊急便はrelease/<YYYY-MM-DD>-urgent-<HHMM>）。"
    )
    build.add_argument("--bump", action="append", default=[], help="<プラグイン名>=<patch|minor|major>。複数指定可能。")
    args = parser.parse_args(argv)
    repo = pathlib.Path(_git(pathlib.Path.cwd(), "rev-parse", "--show-toplevel").stdout.strip())
    try:
        _git(repo, "fetch", "--quiet", "origin", "develop", "master")
        if args.command == "candidate":
            if args.cutoff.tzinfo is None:
                raise ValueError("--cutoffは時差付きで指定する")
            result = select_candidate(repo, args.cutoff, successful_develop_runs())
        else:
            result = prepare(repo, args.candidate, args.branch, args.bump)
    except (ValueError, subprocess.CalledProcessError, check_plugin_version.CheckError) as error:
        detail = error.stderr if isinstance(error, subprocess.CalledProcessError) and error.stderr else ""
        print(f"{error} {detail}".strip(), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("candidate", True) else 1


if __name__ == "__main__":
    sys.exit(main())
