#!/usr/bin/env -S uv run --frozen python
"""dotfilesのリリースbranchを、CIが成功したdevelopの候補から作る。

`candidate`は便の締切までにpush CIが成功したdevelopの最新のcommitを選び、採番が要るプラグインを示す。
`prepare`は候補をcheckoutした別のworktreeで、公開済みmasterの取り込み・採番・生成物の同期・commitを行い、
originにないrelease branchを作ってpushする。名前にかかわらずrelease branchがoriginにあればpushせずに失敗する。
`release-assets`はrelease branchの先端に対応するatk-launcherと（statuslineに差分がある便では）statusLineの
GitHub Releaseが公開済みかを確かめる。masterを追跡するホストは取り込んだソースのReleaseを名指しで取得するため、
マージ前にこの確認を通す。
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
import tomllib

import check_plugin_version
import release_verification
from agent_toolkit._atk import commit_ci
from agent_toolkit._common import process_tree
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import release_content, remote

_BUMP_KINDS = ("patch", "minor", "major")
_WI_LINE = re.compile(r"^WI:\s*(\S+)", re.MULTILINE)
_LAUNCHER_DIR = "rust/atk-launcher"
_STATUSLINE_DIR = "rust/claude-statusline"
# 配布物名は`release-atk-launcher.yaml`と`release-statusline.yaml`の定義に合わせ、試験で照合する。
# pyfltr: allow-comment(連動先)
LAUNCHER_ASSETS = ("atk-launcher-x86_64-unknown-linux-musl", "atk-launcher-x86_64-pc-windows-msvc.exe")
STATUSLINE_ASSETS = ("claude-statusline-x86_64-unknown-linux-gnu", "claude-statusline-x86_64-pc-windows-msvc.exe")


def _git(repo: pathlib.Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8", check=check)


def _oid(repo: pathlib.Path, revision: str) -> str:
    return _git(repo, "rev-parse", "--verify", f"{revision}^{{commit}}").stdout.strip()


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


def _wi_commits(repo: pathlib.Path, master: str, develop: str, names: tuple[str, ...]) -> list[str]:
    log = _git(repo, "log", "--format=%H%x00%B%x1e", f"{master}..{develop}").stdout
    records = [record.strip("\n").split("\x00", 1) for record in log.split("\x1e")]
    commits = []
    for name in names:
        found = [fields[0] for fields in records if len(fields) == 2 and name in _WI_LINE.findall(fields[1])]
        if not found:
            raise ValueError(Check.MISTAKE.explain(f"WI {name} を記すcommitがmasterへ未反映のdevelopに無い"))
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
    environment = {name: value for name, value in os.environ.items() if name != "VIRTUAL_ENV"}
    argv = ["uv", "run", "--frozen", "python", f"scripts/{script}", *args]
    subprocess.run(argv, cwd=repo, env=environment, check=True)


def prepare(repo: pathlib.Path, candidate: str, branch: str, bumps: list[str]) -> dict[str, object]:
    if not branch.startswith("release/"):
        raise ValueError(Check.MISTAKE.explain("release branchの名前はrelease/で始める"))
    if _oid(repo, "HEAD") != candidate:
        raise ValueError(Check.AUTHORITY.explain(f"作業ツリーのHEADが候補{candidate}と異なる"))
    if _git(repo, "status", "--porcelain").stdout.strip():
        raise ValueError(Check.DATA.explain("作業ツリーに未commitの変更がある"))
    ref = f"refs/heads/{branch}"
    _require_free_release(repo)
    master = _oid(repo, "origin/master")
    if not _is_ancestor(repo, master, "HEAD"):
        merged = _git(repo, "merge", "--no-ff", "--no-edit", "-m", f"Merge {master[:12]} into release", master, check=False)
        if merged.returncode:
            _git(repo, "merge", "--abort", check=False)
            raise ValueError(f"公開済みmasterの取り込みが競合した: {merged.stdout.strip()}")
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
    # 同じOIDのbranchが先に作られるとpushは「up to date」で成功するため、新規作成だけを成功とする。
    # pyfltr: allow-comment(外部制約)
    if not any(line.split("\t")[:2] == ["*", f"{head}:{ref}"] for line in pushed.stdout.splitlines()):
        raise ValueError(f"{branch}を新しく作れなかった: {(pushed.stdout + pushed.stderr).strip()}")
    return {"branch": branch, "head": head, "candidate": candidate, "master": master}


def _release_problems(tag: str, assets: tuple[str, ...]) -> list[str]:
    argv = ["gh", "release", "view", tag, "--json", "isDraft,isPrerelease,assets"]
    viewed = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", check=False)
    if viewed.returncode != 0:
        return [f"{tag}のReleaseを照会できない（未公開か照会の失敗）: {viewed.stderr.strip()}"]
    release = json.loads(viewed.stdout)
    problems = []
    if release["isDraft"]:
        problems.append(f"{tag}のReleaseが下書きのまま")
    if release["isPrerelease"]:
        problems.append(f"{tag}のReleaseがプレリリース")
    uploaded = {asset["name"] for asset in release["assets"] if asset.get("state", "uploaded") == "uploaded"}
    if missing := [name for name in assets if name not in uploaded]:
        problems.append(f"{tag}のReleaseに配布物が無い: {' '.join(missing)}")
    return problems


def release_assets(repo: pathlib.Path, head: str) -> dict[str, object]:
    head = _oid(repo, head)
    launcher_tree = _git(repo, "rev-parse", f"{head}:{_LAUNCHER_DIR}").stdout.strip()
    tags = [f"atk-launcher-{launcher_tree}"]
    problems = _release_problems(tags[0], LAUNCHER_ASSETS)
    changed = _git(repo, "diff", "--quiet", "origin/master", head, "--", _STATUSLINE_DIR, check=False)
    if changed.returncode not in {0, 1}:
        raise ValueError(f"originのmasterと{head}の{_STATUSLINE_DIR}を比べられない: {changed.stderr.strip()}")
    if changed.returncode == 1:
        manifest = tomllib.loads(_git(repo, "show", f"{head}:{_STATUSLINE_DIR}/Cargo.toml").stdout)
        tag = f"statusline-v{manifest['package']['version']}"
        tags.append(tag)
        problems += _release_problems(tag, STATUSLINE_ASSETS)
        fetched = _git(
            repo, "fetch", "--quiet", "--no-tags", "--force", "origin", f"refs/tags/{tag}:refs/tags/{tag}", check=False
        )
        if fetched.returncode != 0:
            problems.append(f"originにタグ{tag}を取得できない: {fetched.stderr.strip()}")
        else:
            tagged = _git(repo, "rev-parse", f"refs/tags/{tag}^{{commit}}:{_STATUSLINE_DIR}", check=False).stdout.strip()
            if tagged != _git(repo, "rev-parse", f"{head}:{_STATUSLINE_DIR}").stdout.strip():
                problems.append(f"タグ{tag}のcommitの{_STATUSLINE_DIR}がrelease branchの先端と異なる")
    result: dict[str, object] = {"head": head, "tags": tags}
    if not problems:
        return {**result, "published": True}
    next_step = (
        "マージせずに止める。release branchのCIと、それに続くRelease atk-launcher・Release statusLineのworkflowの結果を"
        "gh run listで確かめ、失敗を直して公開を終えてから同じコマンドで再確認する。"
        "既存のstatusLineのタグが別のソースを指す時は、rust/claude-statusline/Cargo.tomlのversionを上げる。"
    )
    return {**result, "published": False, "problems": problems, "next": next_step}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    select_help = "締切までにCIが成功したdevelopの最新のcommitを選ぶ。originにrelease/*があれば停止する。"
    select = commands.add_parser("candidate", help=select_help, description=select_help)
    select.add_argument("--receipt", type=pathlib.Path, help="定時便の判定結果を保存する新規ファイル。")
    select.add_argument("--cutoff", type=datetime.datetime.fromisoformat, required=True, help="締切（時差付きISO 8601）。")
    select.add_argument(
        "--require-wi", action="append", default=[], help="緊急便で候補に含める修正のWI名（commitのWI:行）。複数指定可能。"
    )
    prepare_help = "候補の作業ツリーで採番・検証し、originに無いrelease branchを作ってpushする。"
    build = commands.add_parser(
        "prepare",
        help=prepare_help,
        description=prepare_help
        + "originにrelease/*が1本でもあれば、pushせずに失敗する。"
        + "pushは作ったcommitの完全OIDからrefs/heads/<--branch>への新規作成に限る。",
    )
    build.add_argument("--worktree", type=pathlib.Path, required=True, help="候補のOIDをcheckoutしたworktreeの絶対パス。")
    build.add_argument("--candidate", required=True, help="candidateが選んだ完全OID。")
    build.add_argument(
        "--branch", required=True, help="release/<YYYY-MM-DD>-<HH>（緊急便はrelease/<YYYY-MM-DD>-urgent-<HHMM>）。"
    )
    build.add_argument("--bump", action="append", default=[], help="<プラグイン名>=<patch|minor|major>。複数指定可能。")
    assets_help = "release branchの先端に対応するatk-launcherとstatusLineのReleaseが公開済みかを確かめる。"
    published = commands.add_parser(
        "release-assets",
        help=assets_help,
        description=assets_help + "公開済みなら終了0で確かめたタグを、未公開なら終了1で欠けている内容と次の操作をJSONで出す。",
    )
    published.add_argument("--head", required=True, help="release branchの先端のOID（PRのheadRefOid）。")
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
            base = args.receipt.parent
            stamp = str(int(args.cutoff.timestamp()))
            rows = json.loads((base.parent / "scheduled-releases.json").read_text(encoding="utf-8"))
            slot = rows.get(stamp, {})
            if base.name != f"release-{stamp}-{slot.get('attempt')}":
                raise ValueError("定時便の試行が交代した。公開せず終了する")
            if not slot.get("session"):
                raise ValueError("この試行には定時便の担当が確定していない")
            if evidence := slot.get("evidence"):
                print(json.dumps(evidence, ensure_ascii=False, indent=2))
                return 0
        _git(repo, "fetch", "--quiet", "origin", "develop", "master")
        if args.command == "candidate":
            _require_free_release(repo)
            result = select_candidate(repo, args.cutoff, successful_develop_runs(), tuple(args.require_wi))
            if args.receipt:
                with args.receipt.open("x", encoding="utf-8") as stream:
                    json.dump({**result, "exit": 0 if result["candidate"] else 1}, stream, ensure_ascii=False)
        elif args.command == "release-assets":
            if _git(repo, "cat-file", "-e", f"{args.head}^{{commit}}", check=False).returncode != 0:
                _git(repo, "fetch", "--quiet", "origin", args.head)
            result = release_assets(repo, args.head)
        else:
            result = prepare(repo, args.candidate, args.branch, args.bump)
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError, check_plugin_version.CheckError) as error:
        detail = error.stderr if isinstance(error, subprocess.CalledProcessError) and error.stderr else ""
        print(f"{error} {detail}".strip(), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("candidate", True) and result.get("published", True) else 1


if __name__ == "__main__":
    sys.exit(main())
