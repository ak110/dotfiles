#!/usr/bin/env -S uv run --frozen python
"""dotfilesのリリースブランチを、CIが成功したdevelopの候補から作る。

`candidate`は便の締切までにプッシュ時のCIが成功したdevelopの最新のコミットを選び、採番が要るプラグインと、採番の種別・既知の退行を判定する材料を示す。
`prepare`は候補をチェックアウトした別のworktreeで、公開済みmasterの取り込み・採番・生成物の同期・コミットを行い、
originにないリリースブランチを作ってプッシュする。名前にかかわらずリリースブランチがoriginにあればプッシュせずに失敗する。
`release-assets`はリリースブランチの先端に対応するatk-launcherとstatusLineのGitHub Releaseが公開済みかを確かめる。
masterを追跡するホストは取り込んだソースのReleaseを名指しで取得するため、マージ前にこの確認を通す。
`notices`は便の範囲のコミットが`リリース案内:`で頼んだ案内が、PRの本文の冒頭に全部載っているかを確かめる。
採番と生成物の同期には候補自身のスクリプトを使うため、本スクリプトを持たない世代の候補も扱える。
手順は`.claude/skills/release-dotfiles/SKILL.md`にある。
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys

import check_plugin_version
import release_verification
import rust_releases
from agent_toolkit._atk import commit_ci, publication_mark
from agent_toolkit._atk.loop import scheduled_release
from agent_toolkit._common import process_tree
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import release_content, remote

_BUMP_KINDS = ("patch", "minor", "major")
_SECTION_LINE = re.compile(r"[+-]#{2,} .*")
_DESCRIPTION = re.compile(r"^description:.*(?:\n[ \t].*)*", re.MULTILINE)
_WI_LINE = re.compile(r"^WI:\s*(\S+)", re.MULTILINE)
_NOTICE = re.compile(r"^リリース案内[:：]\s*(.+(?:\n(?!リリース案内[:：]|[A-Za-z][A-Za-z-]*: ).+)*)", re.MULTILINE)
_REVERTED = re.compile(r"^This reverts commit ([0-9a-f]{7,40})", re.MULTILINE)


def _git(repo: pathlib.Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8", check=check)


def _oid(repo: pathlib.Path, revision: str) -> str:
    return _git(repo, "rev-parse", "--verify", f"{revision}^{{commit}}").stdout.strip()


def _fetched_oid(repo: pathlib.Path, revision: str) -> str:
    if _git(repo, "cat-file", "-e", f"{revision}^{{commit}}", check=False).returncode != 0:
        _git(repo, "fetch", "--quiet", "origin", revision)
    return _oid(repo, revision)


def _is_ancestor(repo: pathlib.Path, ancestor: str, descendant: str) -> bool:
    return _git(repo, "merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode == 0


def _require_publisher(repo: pathlib.Path) -> None:
    from agent_toolkit._atk.publisher_gate import require_publisher

    require_publisher(remote.normalize_remote_url(_git(repo, "remote", "get-url", "origin").stdout.strip()))


def _open_pr(repo: pathlib.Path, branch: str) -> str:
    argv = ["gh", "pr", "list", "--state", "open", "--head", branch, "--json", "url", "--jq", ".[].url"]
    try:
        result = process_tree.run_with_timeout(
            argv, cwd=repo, capture_output=True, text=True, encoding="utf-8", check=True, timeout=30
        )
    except OSError, subprocess.SubprocessError:
        return "照会不能"
    return result.stdout.strip() or "なし"


def _require_free_release(repo: pathlib.Path) -> None:
    listed = _git(repo, "ls-remote", "--heads", "origin", "refs/heads/release/*")
    found = [line.split("\t", 1)[1].removeprefix("refs/heads/") for line in listed.stdout.splitlines()]
    if found:
        details = "、".join(f"{name}（open PR: {_open_pr(repo, name)}）" for name in found)
        raise ValueError(
            Check.DATA.explain(
                f"originに{details}が既にある。既存の便を再開する。作り直す場合はrelease-dotfilesの手順で"
                "open PRがなく、origin/developにない変更が採番とmasterの取り込みだけと確認してから片付ける"
            )
        )


def successful_develop_runs() -> list[dict[str, str]]:
    fields = "headSha,updatedAt,url,status,conclusion"
    argv = ["gh", "run", "list", "--workflow", "ci.yaml", "--branch", "develop", "--event", "push"]
    argv += ["--limit", "300", "--json", fields]
    by_commit: dict[str, list[dict[str, str]]] = {}
    for run in json.loads(subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", check=True).stdout):
        # 締切の時点の候補を選ぶため、後から始めて結論の出ていない実行は数えない。 pyfltr: allow-comment(判断の理由)
        if commit_ci.run_state(run) in commit_ci.CONCLUSIVE:
            by_commit.setdefault(run["headSha"], []).append(run)
    return [run for runs in by_commit.values() if commit_ci.judge(runs) is commit_ci.State.SUCCESS for run in runs]


def _messages(repo: pathlib.Path, base: str, head: str) -> list[tuple[str, str]]:
    log = _git(repo, "log", "--topo-order", "--format=%H%x00%B%x1e", f"{base}..{head}").stdout
    records = (record.strip("\n").partition("\x00") for record in log.split("\x1e"))
    return [(commit, message) for commit, separator, message in records if separator]


def release_notices(repo: pathlib.Path, master: str, head: str) -> list[str]:
    notices: list[str] = []
    reverted: set[str] = set()
    for commit, message in _messages(repo, master, head):
        if commit in reverted:
            continue
        for target in _REVERTED.findall(message):
            reverted.update(_git(repo, "rev-list", f"{target}^1..{target}", check=False).stdout.split())
        notices += [" ".join(text.split()) for text in reversed(_NOTICE.findall(message))]
    return list(dict.fromkeys(reversed(notices)))


def check_notices(repo: pathlib.Path, pr: str) -> dict[str, object]:
    argv = ["gh", "pr", "view", pr, "--json", "headRefOid,body"]
    shown = json.loads(subprocess.run(argv, cwd=repo, capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    head = _fetched_oid(repo, shown["headRefOid"])
    notices = release_notices(repo, _oid(repo, "origin/master"), head)
    opening = re.split(r"\n## ", shown["body"].replace("\r\n", "\n").strip(), maxsplit=1)[0]
    missing = [text for text in notices if "".join(text.split()) not in "".join(opening.split())]
    return {"head": head, "release_notices": notices, "missing": missing}


def _wi_commits(repo: pathlib.Path, master: str, develop: str, names: tuple[str, ...]) -> list[str]:
    messages = _messages(repo, master, develop)
    commits = []
    for name in names:
        found = [commit for commit, message in messages if name in _WI_LINE.findall(message)]
        if not found:
            raise ValueError(Check.MISTAKE.explain(f"WI {name} を記すコミットがmasterへ未反映のdevelopに無い"))
        commits += found
    return commits


def _commits(repo: pathlib.Path, *args: str) -> list[str]:
    return _git(repo, "log", "--no-merges", "--format=%h %s", *args).stdout.splitlines()


def _description(repo: pathlib.Path, revision: str, path: str) -> str | None:
    text = _git(repo, "show", f"{revision}:{path}").stdout
    found = _DESCRIPTION.search(text.partition("\n---\n")[0]) if text.startswith("---\n") else None
    return found and found[0]


def _changed_descriptions(repo: pathlib.Path, master: str, candidate: str, root: str) -> list[str]:
    names = _git(repo, "diff", "--name-only", "-z", "--diff-filter=M", master, candidate, "--", f"{root}/*.md").stdout
    return [
        path for path in names.split("\0") if path and _description(repo, master, path) != _description(repo, candidate, path)
    ]


def _plugin_changes(repo: pathlib.Path, master: str, candidate: str) -> list[dict[str, object]]:
    changes: list[dict[str, object]] = []
    for name, root in check_plugin_version._plugins(repo, candidate):
        if not check_plugin_version._changed_files(repo, master, candidate, root):
            continue
        paths = ("--", root, ":(exclude)*_test.py")
        documents = _git(repo, "diff", "--unified=0", master, candidate, "--", f"{root}/*.md").stdout.splitlines()
        moved = _git(repo, "diff", "--name-status", "--diff-filter=ADR", master, candidate, *paths)
        changes.append(
            {
                "plugin": name,
                "size": _git(repo, "diff", "--shortstat", master, candidate, *paths).stdout.strip(),
                "added_deleted_renamed": moved.stdout.splitlines(),
                "sections": [line for line in documents if _SECTION_LINE.fullmatch(line)],
                "descriptions_changed": _changed_descriptions(repo, master, candidate, root),
                "commits": _commits(repo, f"{master}..{candidate}", *paths),
            }
        )
    return changes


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
            reason = f"締切までに{'、'.join(required_wis)}の修正を含むdevelopのコミットのCIが成功していない"
            return {**result, "candidate": None, "reason": reason}
        return {**result, "candidate": None, "reason": "締切までにCIが成功したdevelopのコミットが無い"}
    candidate = best["headSha"]
    unreleased = release_content.unreleased(repo, master, candidate)
    if unreleased is None:
        raise ValueError(f"候補{candidate}とmaster{master}の内容を比べられない")
    if not unreleased:
        return {**result, "candidate": None, "reason": "候補にmasterへ未反映の変更が無い"}
    commits = _git(repo, "rev-list", "--count", f"{master}..{candidate}").stdout.strip()
    bumps = check_plugin_version.check(repo, base=master, current=candidate)
    return {
        **result,
        "candidate": candidate,
        "ci_run": best["url"],
        "unreleased_commits": int(commits),
        "release_notices": release_notices(repo, master, candidate),
        "plugins_to_bump": bumps,
        "plugin_changes": _plugin_changes(repo, master, candidate),
        "fixes_after_candidate": _commits(repo, "-E", "--grep=^fix(\\(|!|:)", f"{candidate}..{develop}"),
    }


def _run_candidate_script(repo: pathlib.Path, script: str, *args: str) -> None:
    environment = {name: value for name, value in os.environ.items() if name != "VIRTUAL_ENV"}
    argv = ["uv", "run", "--frozen", "python", f"scripts/{script}", *args]
    subprocess.run(argv, cwd=repo, env=environment, check=True)


def prepare(repo: pathlib.Path, candidate: str, branch: str, bumps: list[str]) -> dict[str, object]:
    if not branch.startswith("release/"):
        raise ValueError(Check.MISTAKE.explain("リリースブランチの名前はrelease/で始める"))
    if _oid(repo, "HEAD") != candidate:
        raise ValueError(Check.AUTHORITY.explain(f"作業ツリーのHEADが候補{candidate}と異なる"))
    if _git(repo, "status", "--porcelain").stdout.strip():
        raise ValueError(Check.DATA.explain("作業ツリーに未コミットの変更がある"))
    ref = f"refs/heads/{branch}"
    _require_free_release(repo)
    master = _oid(repo, "origin/master")
    if not _is_ancestor(repo, master, "HEAD"):
        merged = _git(repo, "merge", "--no-ff", "--no-edit", "-m", f"Merge {master[:12]} into release", master, check=False)
        if merged.returncode:
            _git(repo, "merge", "--abort", check=False)
            raise ValueError(f"公開済みmasterを取り込めない: {(merged.stdout + merged.stderr).strip()}")
    for bump in bumps:
        plugin, _, kind = bump.partition("=")
        if kind not in _BUMP_KINDS:
            raise ValueError(Check.MISTAKE.explain(f"--bumpは<プラグイン名>=<{'|'.join(_BUMP_KINDS)}>で指定する: {bump}"))
        _run_candidate_script(repo, "agent_toolkit_bump.py", "--plugin", plugin, kind)
    _run_candidate_script(repo, "sync_generated_files.py")
    _git(repo, "add", "-A")
    if _git(repo, "diff", "--cached", "--quiet", check=False).returncode:
        _git(repo, "commit", "--quiet", "-m", f"chore(release): {branch.removeprefix('release/')}の便を採番する")
    if failures := check_plugin_version.check(repo, base=master, current="HEAD"):
        raise ValueError(Check.MISTAKE.explain("採番が足りない: " + " ".join(failures)))
    head = _oid(repo, "HEAD")
    release_verification.verify(repo, head)
    _require_free_release(repo)
    pushed = _git(repo, "push", "--porcelain", f"--force-with-lease={ref}:", "origin", f"{head}:{ref}", check=False)
    # 同じOIDのブランチが先に作られるとプッシュは「up to date」で成功するため、新規作成だけを成功とする。
    # pyfltr: allow-comment(外部制約)
    if not any(line.split("\t")[:2] == ["*", f"{head}:{ref}"] for line in pushed.stdout.splitlines()):
        raise ValueError(f"{branch}を新しく作れなかった: {(pushed.stdout + pushed.stderr).strip()}")
    return {"branch": branch, "head": head, "candidate": candidate, "master": master}


def release_assets(repo: pathlib.Path, head: str) -> dict[str, object]:
    head = _fetched_oid(repo, head)
    tags = []
    problems = []
    for binary in rust_releases.BINARIES:
        tag = binary.tag(rust_releases.source_oid(repo, binary, head), develop=False)
        tags.append(tag)
        problems += rust_releases.release_problems(repo, binary, tag)
    result: dict[str, object] = {"head": head, "tags": tags}
    if not problems:
        return {**result, "published": True}
    next_step = (
        "マージせずに止める。リリースブランチのCIと、それに続くRelease Rust binariesのワークフローの結果を"
        "gh run listで確かめ、失敗を直して公開を終えてから同じコマンドで再確認する。"
    )
    return {**result, "published": False, "problems": problems, "next": next_step}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    select_help = "締切までにCIが成功したdevelopの最新のコミットを選ぶ。originにrelease/*があれば停止する。"
    select = commands.add_parser("candidate", help=select_help, description=select_help)
    select.add_argument("--receipt", type=pathlib.Path, help="定時便の判定結果を保存する新規ファイル。")
    select.add_argument("--cutoff", type=datetime.datetime.fromisoformat, required=True, help="締切（時差付きISO 8601）。")
    select.add_argument(
        "--require-wi", action="append", default=[], help="緊急便で候補に含める修正のWI名（コミットのWI:行）。複数指定可能。"
    )
    prepare_help = "候補の作業ツリーで採番・検証し、originに無いリリースブランチを作ってプッシュする。"
    build = commands.add_parser(
        "prepare",
        help=prepare_help,
        description=prepare_help
        + "originにrelease/*が1本でもあれば、プッシュせずに失敗する。"
        + "プッシュは作ったコミットの完全OIDからrefs/heads/<--branch>への新規作成に限る。",
    )
    build.add_argument("--worktree", type=pathlib.Path, required=True, help="候補のOIDをチェックアウトしたworktreeの絶対パス。")
    build.add_argument("--candidate", required=True, help="candidateが選んだ完全OID。")
    build.add_argument(
        "--branch", required=True, help="release/<YYYY-MM-DD>-<HH>（緊急便はrelease/<YYYY-MM-DD>-urgent-<HHMM>）。"
    )
    build.add_argument("--bump", action="append", default=[], help="<プラグイン名>=<patch|minor|major>。複数指定可能。")
    assets_help = "リリースブランチの先端に対応するatk-launcherとstatusLineのReleaseが公開済みかを確かめる。"
    published = commands.add_parser(
        "release-assets",
        help=assets_help,
        description=assets_help + "公開済みなら終了0で確かめたタグを、未公開なら終了1で欠けている内容と次の操作をJSONで出す。",
    )
    published.add_argument("--head", required=True, help="リリースブランチの先端のOID（PRのheadRefOid）。")
    notices_help = "便の範囲のコミットが`リリース案内:`で頼んだ案内が、PRの本文の冒頭に全部載っているかを確かめる。"
    notices = commands.add_parser(
        "notices",
        help=notices_help,
        description=notices_help
        + "冒頭は2つ目の章（`## `）の手前までとする。欠けた案内があれば、`missing`に出して終了1を返す。",
    )
    notices.add_argument("--pr", required=True, help="マージ前のリリースPRの番号かURL。")
    args = parser.parse_args(argv)
    try:
        repo = args.worktree if args.command == "prepare" else pathlib.Path.cwd()
        if not repo.is_absolute():
            raise ValueError(Check.MISTAKE.explain("--worktreeは絶対パスで指定する"))
        repo = pathlib.Path(_git(repo, "rev-parse", "--show-toplevel").stdout.strip())
        if args.command in ("candidate", "prepare"):
            _require_publisher(repo)
        if args.command == "candidate" and args.cutoff.tzinfo is None:
            raise ValueError(Check.MISTAKE.explain("--cutoffは時差付きで指定する"))
        if args.command == "candidate" and args.receipt:
            if args.require_wi:
                raise ValueError("定時便では緊急便の条件を指定できない")
            if evidence := scheduled_release.confirmed_evidence(args.receipt, args.cutoff):
                print(json.dumps(evidence, ensure_ascii=False, indent=2))
                return 0
        _git(repo, "fetch", "--quiet", "origin", "develop", "master")
        with contextlib.ExitStack() as publication:
            if args.command == "candidate":
                _require_free_release(repo)
            if args.command in ("candidate", "prepare"):
                publication_mark.begin(repo)
                publication.callback(publication_mark.end)
            if args.command == "candidate":
                result = select_candidate(repo, args.cutoff, successful_develop_runs(), tuple(args.require_wi))
                if args.receipt:
                    with args.receipt.open("x", encoding="utf-8") as stream:
                        json.dump({**result, "exit": 0 if result["candidate"] else 1}, stream, ensure_ascii=False)
            elif args.command == "release-assets":
                result = release_assets(repo, args.head)
            elif args.command == "notices":
                result = check_notices(repo, args.pr)
            else:
                result = prepare(repo, args.candidate, args.branch, args.bump)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            if result.get("candidate", True) and result.get("published", True) and not result.get("missing"):
                publication.pop_all()
                return 0
            return 1
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError, check_plugin_version.CheckError) as error:
        print(release_verification.error_detail(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
