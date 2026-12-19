import argparse
import json
import pathlib
import subprocess
import sys

import verification_records
from agent_toolkit import wait_ci
from agent_toolkit._atk import wait_ci_records
from agent_toolkit._common import process_tree
from agent_toolkit._common.state_paths import state_dir

_PREFIX = "ci-candidate/"
_REQUIRED_FILE_COUNT = 200
_WINDOWS_SUFFIXES = (".cmd", ".ps1", ".ps1.tmpl", ".win32.json")
_COMMAND_TIMEOUT = 60
_DESCRIPTION = (
    "HEADのcommitをoriginの一時ブランチへpushし、GitHub ActionsのCI全体の結果を返す。"
    "--required-onlyでは、統合先からの差分がCIだけの検査に当たる時だけ候補のCIを待ち、当たらなければpushせずに終了0を返す。"
    "時間内に終わらなければ一時ブランチを残して終了2を返し、同じ引数の再実行で同じrunの待機を再開する。"
    "終了したrunは成否にかかわらず、候補を指したままの一時ブランチだけを消す。"
    "成功済みの同じcommitは再実行せず成功を返す。"
)


def _run(*argv: str) -> str:
    return process_tree.run_with_timeout(
        argv, check=True, capture_output=True, text=True, encoding="utf-8", timeout=_COMMAND_TIMEOUT
    ).stdout.strip()


def _repository() -> str:
    return json.loads(_run("gh", "repo", "view", "--json", "nameWithOwner"))["nameWithOwner"]


def _succeeded(repository: str, branch: str, sha: str) -> str | None:
    runs = json.loads(
        _run(
            "gh",
            "run",
            "list",
            "--repo",
            repository,
            "--workflow",
            "ci.yaml",
            "--branch",
            branch,
            "--commit",
            sha,
            "--event",
            "push",
            "--json",
            "status,conclusion,url",
            "--limit",
            "20",
        )
    )
    return next((run["url"] for run in runs if run["status"] == "completed" and run["conclusion"] == "success"), None)


def required_reasons(paths: list[str]) -> list[str]:
    """統合前に候補のCI全体を待つ条件のうち、変更ファイルが当たったものを返す。空なら待たない。  pyfltr: allow-comment"""
    reasons = []
    if len(paths) >= _REQUIRED_FILE_COUNT:
        reasons.append(f"変更ファイルが{len(paths)}件（{_REQUIRED_FILE_COUNT}件以上）")
    rules = (
        (
            "CIの設定と判定スクリプト",
            lambda path, name: path.startswith(".github/") or (path.startswith("scripts/ci_") and path.endswith(".py")),
        ),
        (
            "性能検査の基盤",
            lambda path, name: path == "agent-toolkit/agent_toolkit/_testing/work_scenarios.py" or "perf_regression" in path,
        ),
        (
            "更新経路（update-dotfilesと更新時に実行されるchezmoiの設定・スクリプト）",
            lambda path, name: (
                "update_dotfiles" in name
                or name.startswith("update-dotfiles")
                or path == "scripts/check_update_dotfiles_upgrade.py"
                or path == ".chezmoiroot"
                or (path.startswith(".chezmoi-source/") and path.count("/") == 1 and name.startswith((".chezmoi", "run_")))
            ),
        ),
        (
            "Windowsだけで動く経路",
            lambda path, name: name.endswith(_WINDOWS_SUFFIXES) or "-windows" in path or "windows" in name.lower(),
        ),
    )
    for label, matches in rules:
        hits = [path for path in paths if matches(path, path.rsplit("/", 1)[-1])]
        if hits:
            reasons.append(f"{label}（{', '.join(hits[:3])}{' ほか' if len(hits) > 3 else ''}）")
    return reasons


def _remote_head(branch: str) -> str:
    return _run("git", "ls-remote", "origin", f"refs/heads/{branch}").partition("\t")[0]


def _delete(branch: str, baseline: pathlib.Path, candidate: str) -> None:
    baseline.unlink(missing_ok=True)
    remote = _remote_head(branch)
    if remote == candidate:
        ref = f"refs/heads/{branch}"
        try:
            _run("git", "push", f"--force-with-lease={ref}:{candidate}", "origin", "--delete", ref)
        except subprocess.CalledProcessError:
            remote = _remote_head(branch)
            if remote == candidate:
                raise
        else:
            return
    if remote:
        print(f"ci-candidate: 一時ブランチ {branch} は別のcommit {remote} を指すため削除しなかった。")


def verify(base: str | None, *, prefix: str, timeout: float, required_only: bool = False) -> int:
    candidate = _run("git", "rev-parse", "HEAD")
    if (
        base is not None
        and process_tree.run_with_timeout(
            ["git", "merge-base", "--is-ancestor", base, candidate], check=False, timeout=_COMMAND_TIMEOUT
        ).returncode
    ):
        print(f"ci-candidate: 統合先 {base} が候補 {candidate} の祖先でない。統合先を候補へmergeしてから再実行する。")
        return wait_ci.EXIT_USAGE
    if required_only:
        if base is None:
            print("ci-candidate: --required-onlyには統合先のcommitを指定する。")
            return wait_ci.EXIT_USAGE
        changed = _run("git", "diff", "--name-only", "--no-renames", base, candidate).splitlines()
        reasons = required_reasons(changed)
        if not reasons:
            print(
                f"ci-candidate: 統合先 {base} からの変更{len(changed)}件はCIだけの検査の条件に当たらない。候補のCIを待たない。"
            )
            return 0
        print(f"ci-candidate: 候補のCI全体を待つ条件に当たる: {'、'.join(reasons)}", flush=True)
    branch = f"{prefix}{candidate[:12]}"
    repository = _repository()
    baseline = state_dir() / "ci-candidate" / f"{candidate}.json"
    target = ["--repo", repository, "--forge", "github", "--ref", f"refs/heads/{branch}", "--source-ref", "HEAD"]
    remote = _remote_head(branch)
    if remote and remote != candidate:
        print(f"ci-candidate: 一時ブランチ {branch} が別のcommit {remote} を指す。更新元を確かめてから再実行する。")
        return wait_ci.EXIT_USAGE
    if not remote:
        if (url := _succeeded(repository, branch, candidate)) is not None:
            print(f"ci-candidate: 候補 {candidate} はCI全体に成功済み: {url}")
            verification_records.record_impact_success(pathlib.Path.cwd(), candidate)
            return 0
        baseline.parent.mkdir(parents=True, exist_ok=True)
        baseline.unlink(missing_ok=True)
        code = wait_ci.main(["--write-baseline", str(baseline), "--sha", candidate, *target])
        if code:
            return code
        _run("git", "push", "origin", f"{candidate}:refs/heads/{branch}")
        print(f"ci-candidate: 候補 {candidate} を {branch} へpushした。CI全体を待つ。", flush=True)
    wait = ["--baseline", str(baseline)] if baseline.is_file() else ["--wait-sha", candidate, *target]
    common = ["--timeout", str(timeout), "--poll-interval", "30", "--registration-grace", "180"]
    with wait_ci_records.EARLY_FAILURE_GUIDANCE.set(
        f"残りのjobは同じ候補を再pushせず、`gh run list --commit {candidate}`で既存のrunを特定し、"
        "`gh run view <run-id>`で確認する"
    ):
        code = wait_ci.main([*wait, *common])
    if code == wait_ci.EXIT_TIMEOUT:
        print(f"ci-candidate: CIは実行中。{branch} を残したので、同じ引数で再実行すると同じrunの待機を再開する。")
        return code
    _delete(branch, baseline, candidate)
    if code == wait_ci.EXIT_SUCCESS:
        print(f"ci-candidate: 候補 {candidate} はCI全体に成功した。")
        verification_records.record_impact_success(pathlib.Path.cwd(), candidate)
    else:
        print(f"ci-candidate: 候補 {candidate} はCIに成功しなかった（終了{code}）。失敗を直したcommitで再実行する。")
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=_DESCRIPTION)
    parser.add_argument("base", nargs="?", help="統合先のcommit。指定するとHEADがこれを含むことを確かめる。")
    parser.add_argument("--branch-prefix", default=_PREFIX, help=f"一時ブランチ名の接頭辞。既定は{_PREFIX}。")
    parser.add_argument("--timeout", type=float, default=1800.0, help="1回の起動でCIを待つ秒数。既定は1800秒。")
    parser.add_argument(
        "--required-only",
        action="store_true",
        help=(
            f"統合先からHEADまでの変更が、{_REQUIRED_FILE_COUNT}件以上、.github/かscripts/ci_*、性能検査の基盤、"
            "Windowsだけで動く経路、更新経路（update-dotfilesとchezmoiの設定・適用時スクリプト）のいずれかに当たる時だけCI全体を待つ。統合先の指定が必要。"
        ),
    )
    args = parser.parse_args(argv)
    try:
        return verify(args.base, prefix=args.branch_prefix, timeout=args.timeout, required_only=args.required_only)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        detail = error.stderr if isinstance(error, subprocess.CalledProcessError) and error.stderr else error
        print(f"ci-candidate: 候補のCIを確かめられない: {detail}", file=sys.stderr)
        print("次の操作: originへのpush権限とghの認証を確かめて、同じ引数で再実行する。", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
