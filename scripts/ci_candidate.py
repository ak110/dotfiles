import argparse
import json
import pathlib
import subprocess
import sys

from agent_toolkit import wait_ci
from agent_toolkit._common import process_tree
from agent_toolkit._common.state_paths import state_dir

_PREFIX = "ci-candidate/"
_COMMAND_TIMEOUT = 60
_DESCRIPTION = (
    "HEADのcommitをoriginの一時ブランチへpushし、GitHub ActionsのCI全体の結果を返す。"
    "危険な変更を統合前にCI全体で確かめる任意の道具。"
    "時間内に終わらなければ一時ブランチを残して終了2を返し、同じ引数の再実行で同じrunの待機を再開する。"
    "終了したrunは成否にかかわらず一時ブランチを消す。成功済みの同じcommitは再実行せず成功を返す。"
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


def _remote_head(branch: str) -> str:
    return _run("git", "ls-remote", "origin", f"refs/heads/{branch}").partition("\t")[0]


def _delete(branch: str, baseline: pathlib.Path) -> None:
    baseline.unlink(missing_ok=True)
    if _remote_head(branch):
        _run("git", "push", "origin", "--delete", f"refs/heads/{branch}")


def verify(base: str | None, *, prefix: str, timeout: float) -> int:
    candidate = _run("git", "rev-parse", "HEAD")
    if (
        base is not None
        and process_tree.run_with_timeout(
            ["git", "merge-base", "--is-ancestor", base, candidate], check=False, timeout=_COMMAND_TIMEOUT
        ).returncode
    ):
        print(f"ci-candidate: 統合先 {base} が候補 {candidate} の祖先でない。統合先を候補へmergeしてから再実行する。")
        return wait_ci.EXIT_USAGE
    branch = f"{prefix}{candidate[:12]}"
    repository = _repository()
    baseline = state_dir() / "ci-candidate" / f"{candidate}.json"
    target = ["--repo", repository, "--forge", "github", "--ref", f"refs/heads/{branch}", "--source-ref", "HEAD"]
    remote = _remote_head(branch)
    if remote and remote != candidate:
        print(f"ci-candidate: 一時ブランチ {branch} が別のcommit {remote} を指す。消してから再実行する。")
        return wait_ci.EXIT_USAGE
    if not remote:
        if (url := _succeeded(repository, branch, candidate)) is not None:
            print(f"ci-candidate: 候補 {candidate} はCI全体に成功済み: {url}")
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
    code = wait_ci.main([*wait, *common])
    if code == wait_ci.EXIT_TIMEOUT:
        print(f"ci-candidate: CIは実行中。{branch} を残したので、同じ引数で再実行すると同じrunの待機を再開する。")
        return code
    _delete(branch, baseline)
    if code == wait_ci.EXIT_SUCCESS:
        print(f"ci-candidate: 候補 {candidate} はCI全体に成功した。")
    else:
        print(f"ci-candidate: 候補 {candidate} はCIに成功しなかった（終了{code}）。失敗を直したcommitで再実行する。")
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=_DESCRIPTION)
    parser.add_argument("base", nargs="?", help="統合先のcommit。指定するとHEADがこれを含むことを確かめる。")
    parser.add_argument("--branch-prefix", default=_PREFIX, help=f"一時ブランチ名の接頭辞。既定は{_PREFIX}。")
    parser.add_argument("--timeout", type=float, default=1800.0, help="1回の起動でCIを待つ秒数。既定は1800秒。")
    args = parser.parse_args(argv)
    try:
        return verify(args.base, prefix=args.branch_prefix, timeout=args.timeout)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        detail = error.stderr if isinstance(error, subprocess.CalledProcessError) and error.stderr else error
        print(f"ci-candidate: 候補のCIを確かめられない: {detail}", file=sys.stderr)
        print("次の操作: originへのpush権限とghの認証を確かめて、同じ引数で再実行する。", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
