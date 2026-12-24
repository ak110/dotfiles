import argparse
import hashlib
import json
import pathlib
import socket
import subprocess
import sys
import time

import integration_turn
import pyfltr_precommit
import verification_records
from agent_toolkit import wait_ci
from agent_toolkit._atk import lane_records, publisher_gate, wait_ci_records
from agent_toolkit._common import process_tree
from agent_toolkit._common.state_paths import state_dir
from agent_toolkit._git import remote as git_remote

_PREFIX = "ci-candidate/"
_RELEASED = "master"
_REQUIRED_FILE_COUNT = 200
_WINDOWS_SUFFIXES = (".cmd", ".ps1", ".ps1.tmpl", ".win32.json")
_COMMAND_TIMEOUT = 60
_TURN_POLL_SECONDS = 15.0
_KEEPS_TURN = frozenset({wait_ci.EXIT_SUCCESS, wait_ci.EXIT_TIMEOUT, wait_ci.EXIT_GH_ERROR, wait_ci.EXIT_NO_RUNS})
"""統合まで順番を保つ結果。これ以外は候補の失敗で、直す間は順番を次のレーンへ返す。  pyfltr: allow-comment"""
_DESCRIPTION = (
    "HEADのcommitをoriginの一時ブランチへpushし、GitHub ActionsのCI全体の結果を返す。"
    "一時ブランチは作業ツリーごとに1つで、新しい候補は前の候補を置き換え、前の候補の実行中のCIは取り消される。"
    "レーンの作業ツリーでは、CI全体が要る変更だけを、統合先ごとに1レーンずつの順番で通す。"
    "順番は、統合先へ入った時、CIが失敗した時、候補を直すcommitを足した時、blockedを報告した時、担当が終わった時に次のレーンへ移る。"
    "順番が来た時に統合先が進んでいれば終了2を返すので、統合先を取り込んでから再実行する。"
    "候補がorigin/masterを含まない時は、pushせずに終了2を返す。"
    "手元の検査（pyfltr_precommit.py --review-static）の成功記録がない候補は、pushの前に検査し、落ちたらpushせずに終了1を返す。"
    "--required-onlyは実行レビューの前に使い、手元で確かめられない変更がある時だけ、順番に並ばずに候補のCIを待つ。"
    "時間内に終わらない時は終了2、CIの結果を照会できない時は終了3を返し、どちらも一時ブランチを残す。"
    "同じ引数で再実行すると同じrunの待機を再開する。"
    "待つ間に新しい候補へ置き換わった時も終了2を返し、再実行すると今のHEADを確かめる。"
    "終了したrunは成否にかかわらず、候補を指したままの一時ブランチだけを消す。"
    "成功済みの同じcommitは再実行せず成功を返す。"
)


def _run(*argv: str) -> str:
    return process_tree.run_with_timeout(
        argv, check=True, capture_output=True, text=True, encoding="utf-8", timeout=_COMMAND_TIMEOUT
    ).stdout.strip()


def _repository() -> str:
    return json.loads(_run("gh", "repo", "view", "--json", "nameWithOwner"))["nameWithOwner"]


def _own_branch(prefix: str) -> str:
    """この作業ツリーの一時ブランチ名を返す。  pyfltr: allow-comment

    同じ名前を使い続けるので、新しい候補をpushすると、CIのconcurrencyが前の候補のrunを取り消す。
    リポジトリは公開されているため、ホスト名とパスはハッシュにする。
    """
    identity = f"{socket.gethostname()}\0{_run('git', 'rev-parse', '--show-toplevel')}"
    return f"{prefix}{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:12]}"


def _succeeded(repository: str, prefix: str, sha: str) -> str | None:
    runs = json.loads(
        _run(
            "gh",
            "run",
            "list",
            "--repo",
            repository,
            "--workflow",
            "ci.yaml",
            "--commit",
            sha,
            "--event",
            "push",
            "--json",
            "status,conclusion,url,headBranch",
            "--limit",
            "20",
        )
    )
    return next(
        (
            run["url"]
            for run in runs
            if run["status"] == "completed" and run["conclusion"] == "success" and run["headBranch"].startswith(prefix)
        ),
        None,
    )


def required_reasons(paths: list[str]) -> list[str]:
    """統合の前に候補のCI全体を待つ条件のうち、変更ファイルが当たったものを返す。空なら待たない。  pyfltr: allow-comment"""
    reasons = ci_only_reasons(paths)
    if len(paths) >= _REQUIRED_FILE_COUNT:
        reasons.append(f"変更ファイルが{len(paths)}件（{_REQUIRED_FILE_COUNT}件以上）")
    if verification_records.requires_impact_record(paths):
        reasons.append("Pythonファイルか役割文書")
    return reasons


def ci_only_reasons(paths: list[str]) -> list[str]:
    """手元で確かめられず、実行レビューの前でもCI全体を待つ変更を返す。  pyfltr: allow-comment"""
    reasons = []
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


def _remote_heads(pattern: str) -> dict[str, str]:
    lines = _run("git", "ls-remote", "origin", f"refs/heads/{pattern}").splitlines()
    return {ref.removeprefix("refs/heads/"): oid for oid, ref in (line.split("\t") for line in lines)}


def _remote_head(branch: str) -> str:
    return _remote_heads(branch).get(branch, "")


def _missing_released(candidate: str) -> str | None:
    """候補が含まない`master`の先頭を返す。含むか、originに`master`がなければNone。

    `master`だけにある採番や修正を含まない候補は、更新の試験などが必ず落ちる。  pyfltr: allow-comment
    """
    if not _remote_head(_RELEASED):
        return None
    _run("git", "fetch", "--quiet", "origin", f"+refs/heads/{_RELEASED}:refs/remotes/origin/{_RELEASED}")
    released = _run("git", "rev-parse", f"refs/remotes/origin/{_RELEASED}")
    return None if lane_records.is_ancestor(pathlib.Path.cwd(), released, candidate) else released


def _check_locally(candidate: str) -> int:
    """手元の検査に通った記録がなければ、統合先との分岐点から検査する。通らなければ0以外を返す。  pyfltr: allow-comment"""
    root = pathlib.Path.cwd()
    if not verification_records.needs_review_static(root, candidate):
        return 0
    if not (refs := verification_records.integration_refs(root)):
        raise ValueError("統合先のdevelopが見つからない")
    base = _run("git", "merge-base", candidate, *refs)
    print(f"ci-candidate: 候補 {candidate} は手元の検査の成功記録がない。{base} からの変更をpushの前に検査する。", flush=True)
    if pyfltr_precommit.main(["--review-static", base]) == 0:
        return 0
    print(
        f"ci-candidate: 候補 {candidate} は手元の検査を通らなかったため、pushしなかった。"
        "次の操作: 上に出た失敗を直してcommitし、同じ引数で再実行する。",
        flush=True,
    )
    return wait_ci.EXIT_CI_FAILED


def _delete(branch: str, candidate: str) -> None:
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


def verify(base: str | None, *, prefix: str, timeout: float, required_only: bool = False, share: bool = True) -> int:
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
        reasons = ci_only_reasons(changed)
        if not reasons:
            print(
                f"ci-candidate: 統合先 {base} からの変更{len(changed)}件はCIだけの検査の条件に当たらない。候補のCIを待たない。"
            )
            return 0
        print(f"ci-candidate: 候補のCI全体を待つ条件に当たる: {'、'.join(reasons)}", flush=True)
    own = _own_branch(prefix)
    heads = _remote_heads(f"{prefix}*")
    # 同じcommitを別の作業ツリーが確かめている間は、そのrunを待つ。  pyfltr: allow-comment
    shared = heads if share else ()
    branch = next((name for name in (own, *shared) if heads.get(name) == candidate), own)
    repository = _repository()
    baseline = state_dir() / "ci-candidate" / f"{candidate}.json"
    target = ["--repo", repository, "--forge", "github", "--ref", f"refs/heads/{branch}", "--source-ref", "HEAD"]
    if heads.get(branch) != candidate:
        if (url := _succeeded(repository, prefix, candidate)) is not None:
            print(f"ci-candidate: 候補 {candidate} はCI全体に成功済み: {url}")
            verification_records.record_impact_success(pathlib.Path.cwd(), candidate)
            return 0
        if code := _check_locally(candidate):
            return code
        # 手元の検査は順番待ちを含めて数分かかりうるので、その間のリリースも見る。  pyfltr: allow-comment
        if (released := _missing_released(candidate)) is not None:
            print(
                f"ci-candidate: 候補 {candidate} がorigin/{_RELEASED}（{released}）を含まないため、pushしなかった。"
                f"次の操作: `git merge origin/{_RELEASED}`で取り込んでから、同じ引数で再実行する。"
            )
            return wait_ci.EXIT_TIMEOUT
        baseline.parent.mkdir(parents=True, exist_ok=True)
        baseline.unlink(missing_ok=True)
        code = wait_ci.main(["--write-baseline", str(baseline), "--sha", candidate, *target])
        if code:
            return code
        previous = heads.get(branch, "")
        ref = f"refs/heads/{branch}"
        _run("git", "push", f"--force-with-lease={ref}:{previous}", "origin", f"{candidate}:{ref}")
        replaced = f"前の候補 {previous} を置き換えた。" if previous else ""
        print(f"ci-candidate: 候補 {candidate} を {branch} へpushした。{replaced}CI全体を待つ。", flush=True)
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
    if code != wait_ci.EXIT_SUCCESS and (current := _remote_head(branch)) not in {"", candidate}:
        baseline.unlink(missing_ok=True)
        print(
            f"ci-candidate: 候補 {candidate} の判定の前に、{branch} が新しい候補 {current} へ置き換わった。"
            "上に出た取り消しはこの置き換えによるもので、調べなくてよい。"
            "次の操作: 同じ引数で再実行し、今のHEADを確かめる。",
            flush=True,
        )
        return wait_ci.EXIT_TIMEOUT
    if code == wait_ci.EXIT_GH_ERROR:
        # 消すと再実行がpushし直しになり、実行中のrunを取り消す。  pyfltr: allow-comment
        print(
            f"ci-candidate: 候補 {candidate} のCIの結果を照会できなかった（終了{code}）。CIの失敗を示すものではない。"
            f"{branch} を残したので、照会できない原因を解消してから同じ引数で再実行すると、同じrunの待機を再開する。"
        )
        return code
    baseline.unlink(missing_ok=True)
    if code == wait_ci.EXIT_NO_RUNS and branch != own:
        print(f"ci-candidate: 別の作業ツリーの {branch} ではCIが登録されなかった。{own} へpushして確かめる。", flush=True)
        return verify(base, prefix=prefix, timeout=timeout, share=False)
    # 別の作業ツリーのブランチは、その作業ツリーの待機が消す。  pyfltr: allow-comment
    if branch == own:
        _delete(branch, candidate)
    if code == wait_ci.EXIT_SUCCESS:
        print(f"ci-candidate: 候補 {candidate} はCI全体に成功した。")
        verification_records.record_impact_success(pathlib.Path.cwd(), candidate)
    elif code == wait_ci.EXIT_NO_RUNS:
        print(f"ci-candidate: 候補 {candidate} のCIは登録されなかった（終了{code}）。同じ引数で再実行し、pushし直す。")
    else:
        print(f"ci-candidate: 候補 {candidate} はCIに成功しなかった（終了{code}）。失敗を直したcommitで再実行する。")
    return code


def _wait_turn(lane: integration_turn.Lane, candidate: str, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    shown = None
    while ahead := integration_turn.enter(lane, candidate):
        if ahead != shown:
            print(f"ci-candidate: {lane.base_branch}へ統合する順番を待つ。前に{ahead}レーン。", flush=True)
            shown = ahead
        if time.monotonic() >= deadline:
            print("ci-candidate: 順番はまだ来ていない。次の操作: 同じ引数で再実行すると、同じ位置で待ち続ける。")
            return False
        time.sleep(_TURN_POLL_SECONDS)
    return True


def verify_in_turn(lane: integration_turn.Lane, *, prefix: str, timeout: float) -> int:
    """統合へ進むレーンの候補を、順番が来てから、最新の統合先を取り込んだ形でCI全体に通す。  pyfltr: allow-comment"""
    changed = _run("git", "diff", "--name-only", "--no-renames", f"{lane.target}...HEAD").splitlines()
    if not (reasons := required_reasons(changed)):
        print(
            f"ci-candidate: {lane.base_branch}からの変更{len(changed)}件はCI全体が要る条件に当たらない。順番なしで統合へ進む。"
        )
        return 0
    repository = git_remote.resolve_repo_identifier(str(lane.worktree))
    if repository is not None and not publisher_gate.can_publish(repository):
        print(
            "ci-candidate: 公開担当は別の場所のため、候補のCIを動かさない。CI全体は`atk lane handoff`の一時ブランチで確かめる。"
            "次の操作: 統合の検証（`--integration`）は実行せず、`atk lane handoff`へ進む。"
        )
        return 0
    print(f"ci-candidate: CI全体が要る条件に当たる: {'、'.join(reasons)}", flush=True)
    candidate = _run("git", "rev-parse", "HEAD")
    if not _wait_turn(lane, candidate, timeout):
        return wait_ci.EXIT_TIMEOUT
    base = _run("git", "rev-parse", lane.target)
    if not lane_records.is_ancestor(lane.worktree, base, candidate):
        print(
            f"ci-candidate: 統合の順番が来た。{lane.base_branch}が{base}へ進んでいる。順番は保っている。"
            f"次の操作: `git merge {lane.base_branch}`で取り込み、合成後の検査を通してから、同じ引数で再実行する。"
        )
        return wait_ci.EXIT_TIMEOUT
    if verification_records.ci_passed(lane.worktree, base):
        print(f"ci-candidate: 候補 {candidate} はCI全体に成功済み。順番を保ったまま統合へ進む。")
        return 0
    code = verify(None, prefix=prefix, timeout=timeout)
    if code not in _KEEPS_TURN:
        integration_turn.leave(lane, "CIの失敗")
        print("ci-candidate: 順番を次のレーンへ返した。直したcommitで再実行すると並び直す。")
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=_DESCRIPTION)
    parser.add_argument("base", nargs="?", help="統合先のcommit。指定するとHEADがこれを含むことを確かめる。")
    parser.add_argument("--branch-prefix", default=_PREFIX, help=f"一時ブランチ名の接頭辞。既定は{_PREFIX}。")
    parser.add_argument(
        "--timeout", type=float, default=1800.0, help="1回の起動で、統合の順番とCIをそれぞれ待つ秒数。既定は1800秒。"
    )
    parser.add_argument(
        "--required-only",
        action="store_true",
        help=(
            "実行レビューの前に使う。統合先からHEADまでの変更が、.github/かscripts/ci_*、性能検査の基盤、"
            "Windowsだけで動く経路、更新経路（update-dotfilesとchezmoiの設定・適用時スクリプト）のいずれかに当たる時だけCI全体を待つ。統合先の指定が必要。"
        ),
    )
    args = parser.parse_args(argv)
    try:
        if not args.required_only:
            root = pathlib.Path(_run("git", "rev-parse", "--show-toplevel"))
            if (lane := integration_turn.current_lane(root)) is not None:
                return verify_in_turn(lane, prefix=args.branch_prefix, timeout=args.timeout)
        return verify(args.base, prefix=args.branch_prefix, timeout=args.timeout, required_only=args.required_only)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        detail = error.stderr if isinstance(error, subprocess.CalledProcessError) and error.stderr else error
        print(f"ci-candidate: 候補のCIを確かめられない: {detail}", file=sys.stderr)
        print("次の操作: originへのpush権限とghの認証を確かめて、同じ引数で再実行する。", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
