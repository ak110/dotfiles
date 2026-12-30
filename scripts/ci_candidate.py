import argparse
import contextlib
import datetime
import hashlib
import json
import pathlib
import re
import shlex
import socket
import subprocess
import sys
import time
import typing
import uuid
from collections.abc import Generator

import ci_scope
import ci_skipped_tests
import pyfltr_precommit
import verification_records
from agent_toolkit import wait_ci
from agent_toolkit._atk import (
    ci_expiry,
    ci_query_failures,
    commit_ci,
    lane_merge_queue,
    lane_records,
    wait_ci_failed_tests,
    wait_ci_records,
)
from agent_toolkit._common import atomic_file, ci_cache, file_lock, process_tree
from agent_toolkit._common.state_paths import state_dir

_PREFIX = "ci-candidate/"
LANE_PREFIX = "ci-lane/"
"""一部のジョブを省く候補のブランチ。`develop`の結果の再利用とマージキューの検証は、`_PREFIX`の成功だけを使う。
省くジョブは、`common-checks.yaml`の`platform`の条件と、`ci_scope.py`のRustとブラウザーの判定が決める。 pyfltr: allow-comment(連動先)
"""
_RELEASED = "master"
_REQUIRED_FILE_COUNT = 200
_WINDOWS_SUFFIXES = (".cmd", ".ps1", ".ps1.tmpl", ".win32.json")
_WINDOWS_ONLY = re.compile(r'!= "(?:nt|win32)"|== "win32" else')
_COMMAND_TIMEOUT = 60
_POLL_SECONDS = 60
_QUEUE_CANDIDATE = re.compile(r"Merge commit '[0-9a-f]{40}' into HEAD")
"""マージキューはブランチを指さない作業ツリーで候補を作るため、件名がこの形になる。 pyfltr: allow-comment(外部制約)"""
_YIELD_SECONDS = 1200.0
_YIELD_POLL_SECONDS = 180
_NEXT_CANDIDATE_SECONDS = 300.0
"""マージキューの候補のCIが終わってから次の候補が始まるまでは、2026年12月27日の7回で0〜5分だった。
pyfltr: allow-comment(判断の理由)
"""
_DESCRIPTION = (
    "HEADのコミットをoriginの一時ブランチへプッシュし、GitHub ActionsのCI全体の結果を返す。"
    "一時ブランチは作業ツリーごとに1つで、新しい候補は前の候補を置き換え、前の候補の実行中のCIは取り消される。"
    "候補がorigin/masterを含まない時は、プッシュせずに終了2を返す。"
    "手元の検査（pyfltr_precommit.py --review-static）の成功記録がない候補は、プッシュの前に検査し、"
    "落ちたらプッシュせずに終了1を返す。"
    "実行レビューの結果を待つ間は始めない（指摘を直すと出し直しになるため）。収束した先端は`atk lane submit`が確かめる。"
    "レビューの前に使うのは、CIだけで起きる失敗を直していて結果を見ないと次の直し方を決められない時（レビューと並べて始めない）と、--required-onlyの時に限る。"
    "--required-onlyは、手元で確かめられない変更がある時だけ候補のCIを待つ。"
    "マージキューかリリースの候補のCIに始まっていないジョブがある間は、新しいCIを始めずに最長20分待つ（マージキューの候補は待たない）。"
    "順番待ちで時間切れになった時はプッシュせずに終了2を返す。"
    "プッシュ後に時間内に終わらない時は終了2、CIの結果を照会できない時は終了3を返し、どちらも一時ブランチを残す。"
    "同じ引数で再実行すると同じrunの待機を再開する。"
    "待つ間に新しい候補へ置き換わった時も終了2を返し、再実行すると今のHEADを確かめる。"
    "終了したrunは成否にかかわらず、候補を指したままの一時ブランチだけを消す。"
    "成功済みの同じコミットは再実行せず成功を返す。"
    "同じコミットの直近のrunがジョブの失敗で終わっていれば、プッシュせずに、落ちたジョブだけを動かし直して結果を返す。"
)


def _run(*argv: str, deadline: float | None = None) -> str:
    timeout = _COMMAND_TIMEOUT if deadline is None else min(_COMMAND_TIMEOUT, deadline - time.monotonic())
    if timeout <= 0:
        raise subprocess.TimeoutExpired(argv, 0)
    return process_tree.run_with_timeout(
        argv, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout
    ).stdout.strip()


def _error_detail(error: Exception) -> str:
    return error.stderr.strip() if isinstance(error, subprocess.CalledProcessError) and error.stderr else str(error)


def _repository() -> str:
    return json.loads(_run("gh", "repo", "view", "--json", "nameWithOwner"))["nameWithOwner"]


def _worktree_key() -> str:
    """リポジトリは公開されているため、ホスト名とパスはハッシュにする。 pyfltr: allow-comment(判断の理由)"""
    identity = f"{socket.gethostname()}\0{_run('git', 'rev-parse', '--show-toplevel')}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]


def _own_branch(prefix: str) -> str:
    return f"{prefix}{_worktree_key()}"


def _current_branch() -> str:
    try:
        return _run("git", "symbolic-ref", "--short", "HEAD")
    except subprocess.CalledProcessError:
        return ""


def _prefix_dir(prefix: str) -> pathlib.Path:
    key = hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:16]
    return state_dir() / "ci-candidate" / key


def _last_failure_path(prefix: str = _PREFIX) -> pathlib.Path:
    return _prefix_dir(prefix) / f"last-failure-{_worktree_key()}.json"


def _fetch_run_jobs(repository: str, run_id: int) -> dict[str, typing.Any]:
    return json.loads(_run("gh", "run", "view", str(run_id), "--repo", repository, "--json", "databaseId,url,jobs"))


def _baseline(prefix: str, candidate: str) -> pathlib.Path:
    return _prefix_dir(prefix) / f"{candidate}.json"


def _recorded_shown_job_ids(prefix: str, candidate: str, jobs: list[dict[str, typing.Any]]) -> list[int]:
    logs_dir = _baseline(prefix, candidate).with_suffix(".json.logs")
    shown: set[int] = set()
    if logs_dir.is_dir():
        for log_file in logs_dir.glob("job-*.log"):
            digits = log_file.stem.removeprefix("job-")
            if digits.isdigit():
                shown.add(int(digits))
    if not shown:
        for job in jobs:
            job_id = job.get("databaseId")
            if job.get("conclusion") in {"failure", "timed_out"} and isinstance(job_id, int):
                shown.add(job_id)
    return sorted(shown)


@contextlib.contextmanager
def _failure_lock(path: pathlib.Path) -> Generator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+b") as lock:
        file_lock.acquire_until(lock, time.monotonic() + _COMMAND_TIMEOUT, target=str(path))
        yield


def _write_last_failure(payload: dict[str, typing.Any]) -> None:
    path = _last_failure_path(payload["prefix"])
    with _failure_lock(path):
        atomic_file.atomic_write(
            path, json.dumps({**payload, "worktree": _run("git", "rev-parse", "--show-toplevel")}, ensure_ascii=False)
        )


def _record_pending_run(prefix: str, candidate: str) -> None:
    _write_last_failure(
        {
            "branch": _current_branch(),
            "candidate": candidate,
            "prefix": prefix,
            "run_id": None,
            "push_id": uuid.uuid4().hex,
            "url": "",
            "shown_job_ids": [],
        }
    )


def _record_last_failure(repository: str, prefix: str, candidate: str) -> None:
    try:
        runs = _runs(repository, prefix, candidate)
        if not runs:
            return
        run_id = runs[0]["databaseId"]
        run = _fetch_run_jobs(repository, run_id)
    except OSError, ValueError, KeyError, subprocess.SubprocessError:
        return
    jobs = run.get("jobs") or []
    _write_last_failure(
        {
            "branch": _current_branch(),
            "candidate": candidate,
            "prefix": prefix,
            "run_id": run_id,
            "url": run.get("url") or runs[0].get("url", ""),
            "shown_job_ids": _recorded_shown_job_ids(prefix, candidate, jobs),
        }
    )


def _show_failed_jobs(repository: str, prefix: str, candidate: str, jobs: list[dict[str, typing.Any]]) -> None:
    logs_dir = _baseline(prefix, candidate).with_suffix(".json.logs")
    with wait_ci_failed_tests.enabled(repository, lambda: logs_dir):
        details = wait_ci_failed_tests.describe_failures([(job, "job") for job in jobs], "github")
    for job in jobs:
        job_id = job["databaseId"]
        print(f"- ジョブ: {job.get('name', job_id)}（{job.get('conclusion')}）", flush=True)
        for line in details.lines.get(job_id, ()):
            print(line, flush=True)


def _check_previous_failures(repository: str, candidate: str) -> int:
    paths = (state_dir() / "ci-candidate").glob(f"*/{_last_failure_path().name}")
    return max((_check_previous_run(repository, candidate, path) for path in paths), default=0)


def _check_previous_run(repository: str, candidate: str, path: pathlib.Path) -> int:
    try:
        with _failure_lock(path):
            original = path.read_bytes()
        record = json.loads(original)
        prev_candidate = record["candidate"]
    except OSError, ValueError, KeyError, TypeError:
        return 0
    recorded_branch = record.get("branch")
    current_branch = _current_branch()
    if isinstance(recorded_branch, str) and recorded_branch and current_branch and recorded_branch != current_branch:
        return 0
    if prev_candidate == candidate:
        return 0
    prev_prefix = str(record.get("prefix") or _PREFIX)
    raw_run_id = record.get("run_id")
    run_id: int | None = None
    if raw_run_id is not None:
        try:
            run_id = int(raw_run_id)
        except ValueError, TypeError:
            return 0
    else:
        try:
            runs = _runs(repository, prev_prefix, prev_candidate)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            print(
                f"ci-candidate: 前のCI（候補 {prev_candidate}）を照会できなかったため確認を省略: {_error_detail(error)}",
                flush=True,
            )
            return 0
        if not runs:
            return 0
        run_id = int(runs[0]["databaseId"])
        record["run_id"] = run_id
        if runs[0].get("url"):
            record["url"] = runs[0]["url"]
    try:
        run = _fetch_run_jobs(repository, run_id)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(
            f"ci-candidate: 前のCI（run {run_id}）の追加失敗を照会できなかったため確認を省略: {_error_detail(error)}",
            flush=True,
        )
        return 0
    shown = {int(job_id) for job_id in record.get("shown_job_ids", ()) if isinstance(job_id, int)}
    unseen = [
        job
        for job in (run.get("jobs") or [])
        if job.get("conclusion") in {"failure", "timed_out"}
        and isinstance(job.get("databaseId"), int)
        and job["databaseId"] not in shown
    ]
    if not unseen:
        return 0
    url = run.get("url") or record.get("url", "")
    print(
        f"ci-candidate: 前の候補 {prev_candidate} のCI（{url}）で、前回の終了後に次のジョブが落ちていたため、新しいCIを始めなかった。",
        flush=True,
    )
    _show_failed_jobs(repository, prev_prefix, prev_candidate, unseen)
    record["shown_job_ids"] = sorted(shown | {job["databaseId"] for job in unseen})
    with _failure_lock(path):
        if path.exists() and path.read_bytes() == original:
            atomic_file.atomic_write(path, json.dumps(record, ensure_ascii=False))
    print(
        "次の操作: 上の失敗を確認・修正したうえで、もう一度同じ提出を実行する（確認済みのため次は新しいCIへ進む）。",
        flush=True,
    )
    return wait_ci.EXIT_CI_FAILED


def _runs(repository: str, prefix: str, sha: str) -> list[dict[str, typing.Any]]:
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
            "databaseId,attempt,status,conclusion,url,headBranch",
            "--limit",
            "20",
        )
    )
    return [run for run in runs if run["headBranch"].startswith(prefix)]


def _waiting_priority(repository: str, deadline: float) -> str | None:
    fields = "databaseId,status,url,headBranch,displayTitle,updatedAt"
    runs = json.loads(
        _run(
            "gh",
            "run",
            "list",
            "--repo",
            repository,
            "--workflow",
            "ci.yaml",
            "--event",
            "push",
            "--json",
            fields,
            "--limit",
            "50",
            deadline=deadline,
        )
    )
    queue = [run for run in runs if run["headBranch"].startswith(_PREFIX) and _QUEUE_CANDIDATE.fullmatch(run["displayTitle"])]
    releases = [run for run in runs if run["headBranch"].startswith("release/")]
    for run in (*queue, *releases):
        if run["status"] == "completed":
            continue
        jobs = json.loads(
            _run("gh", "run", "view", str(run["databaseId"]), "--repo", repository, "--json", "jobs", deadline=deadline)
        )["jobs"]
        # 最初の数件のジョブが終わるまで、残りのジョブは一覧に出ない。 pyfltr: allow-comment(外部制約)
        expanded = any(job["name"].startswith("common-checks / ") for job in jobs)
        if not expanded or any(job["status"] == "queued" for job in jobs):
            return f"始まっていないジョブがある: {run['url']}"
    if queue and all(run["status"] == "completed" for run in queue):
        ended = max(datetime.datetime.fromisoformat(run["updatedAt"]) for run in queue)
        elapsed = (datetime.datetime.now(datetime.UTC) - ended).total_seconds()
        if elapsed < _NEXT_CANDIDATE_SECONDS and lane_merge_queue.waiting_branches(f"github.com/{repository}", "develop"):
            return "マージキューの次の候補がもうすぐ始まる"
    return None


def _yield_to_priority(repository: str, deadline: float) -> None:
    """マージキューが続いてもいつかは始まるよう、待つ長さに上限を置く。 pyfltr: allow-comment(判断の理由)"""
    try:
        title = _run("git", "log", "-1", "--format=%s", deadline=deadline)
    except subprocess.TimeoutExpired:
        if time.monotonic() >= deadline:
            return
        raise
    if _QUEUE_CANDIDATE.fullmatch(title):
        return
    announced = False
    while time.monotonic() < deadline:
        try:
            reason = _waiting_priority(repository, deadline)
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, KeyError) as error:
            if time.monotonic() < deadline:
                print(f"ci-candidate: 先に終わらせるCIを照会できないため、待たずに始める: {_error_detail(error)}", flush=True)
            return
        if reason is None or time.monotonic() >= deadline:
            return
        if not announced:
            print(
                f"ci-candidate: マージキューとリリースのCIを先に進めるため、残り時間の範囲で最長{_YIELD_SECONDS / 60:.0f}分待つ（{reason}）。",
                flush=True,
            )
            announced = True
        if (rest := deadline - time.monotonic()) > 0:
            time.sleep(min(_YIELD_POLL_SECONDS, rest))


def _succeeded(repository: str, prefix: str, sha: str) -> str | None:
    runs = _runs(repository, prefix, sha)
    for run in runs:
        if commit_ci.run_state(run) is commit_ci.State.SUCCESS:
            if run.get("databaseId") and run.get("attempt"):
                ci_expiry.finish_rerun(sha, run["databaseId"], run["attempt"])
            return run["url"]
    return None


def _settled(repository: str, number: int, attempt: int, deadline: float) -> dict[str, typing.Any] | None:
    failures = ci_query_failures.QueryFailures()
    while True:
        try:
            fields = "attempt,status,conclusion,url,jobs"
            run = json.loads(_run("gh", "run", "view", str(number), "--repo", repository, "--json", fields))
            failures.clear()
        except (subprocess.SubprocessError, ValueError) as error:
            failures.add(_error_detail(error))
            if failures.gives_up(deadline - time.monotonic()):
                raise
        else:
            if run["attempt"] >= attempt and run["status"] == "completed":
                return run
        if (rest := deadline - time.monotonic()) <= 0:
            return None
        time.sleep(min(failures.pause(_POLL_SECONDS, rest), rest))


def _rerun_failed(repository: str, prefix: str, candidate: str, timeout: float, *, record_failure: bool) -> int | None:
    """頼んだやり直しを記録し、待ちが時間切れになった後の起動が、続きの待機か次のやり直しかを見分ける。
    pyfltr: allow-comment(判断の理由)
    """
    if not (runs := _runs(repository, prefix, candidate)):
        return None
    latest = runs[0]
    number = latest["databaseId"]
    marker = _baseline(prefix, candidate).with_suffix(".rerun.json")
    try:
        asked = json.loads(marker.read_text(encoding="utf-8"))
    except FileNotFoundError, ValueError, RecursionError:
        asked = None
    deadline = time.monotonic() + timeout
    if (
        isinstance(asked, dict)
        and type(asked.get("run")) is int
        and asked["run"] == number
        and type(asked.get("attempt")) is int
        and 2 <= asked["attempt"] <= latest["attempt"] + 1
    ):
        attempt = asked["attempt"]
    elif latest["attempt"] > 1 and latest["status"] != "completed":
        attempt = latest["attempt"]
    else:
        # 検証は最初の失敗で返るため、残りのジョブが動いていることがある。再実行を頼めるのはrunが終わった後である。
        # pyfltr: allow-comment(外部制約)
        if (run := _settled(repository, number, latest["attempt"], deadline)) is None:
            return _still_running(candidate, latest["url"])
        if run["conclusion"] == "success":
            return _passed(candidate, run["url"], prefix)
        if run["conclusion"] not in {"failure", "timed_out"}:
            return None
        attempt = run["attempt"] + 1
        worktree = _run("git", "rev-parse", "--show-toplevel")
        try:
            _run("gh", "run", "rerun", str(number), "--failed", "--repo", repository)
        except subprocess.CalledProcessError as error:
            print(f"ci-candidate: 落ちたジョブを動かし直せないため、CI全体を動かす: {(error.stderr or '').strip()}", flush=True)
            return None
        atomic_file.atomic_write(marker, json.dumps({"run": number, "attempt": attempt, "worktree": worktree}))
        print(f"ci-candidate: 候補 {candidate} の落ちたジョブだけを動かし直した: {run['url']}", flush=True)
    if (run := _settled(repository, number, attempt, deadline)) is None:
        return _still_running(candidate, latest["url"])
    marker.unlink(missing_ok=True)
    if run["conclusion"] == "success":
        return _passed(candidate, run["url"], prefix)
    if run["conclusion"] not in {"failure", "timed_out"}:
        return None
    failed = [job for job in run["jobs"] if job["conclusion"] in {"failure", "timed_out"}]
    print(f"ci-candidate: 候補 {candidate} は、動かし直しても次のジョブが落ちた: {run['url']}", flush=True)
    _show_failed_jobs(repository, prefix, candidate, failed)
    if record_failure:
        _write_last_failure(
            {
                "branch": _current_branch(),
                "candidate": candidate,
                "prefix": prefix,
                "run_id": number,
                "url": run["url"],
                "shown_job_ids": [job["databaseId"] for job in failed],
            }
        )
    return wait_ci.EXIT_CI_FAILED


def _still_running(candidate: str, url: str) -> int:
    print(f"ci-candidate: 候補 {candidate} のCIは実行中（{url}）。同じ引数で再実行すると続きを待つ。")
    return wait_ci.EXIT_TIMEOUT


def _scope(prefix: str) -> str:
    return "CI（Windows・更新・導入と、変更に関係のないRust・画面の試験のジョブを省く）" if prefix == LANE_PREFIX else "CI全体"


def _record_success(candidate: str, prefix: str) -> None:
    verification_records.record_impact_success(pathlib.Path.cwd(), candidate)
    path = _last_failure_path(prefix)
    with _failure_lock(path):
        path.unlink(missing_ok=True)


def _passed(candidate: str, url: str, prefix: str) -> int:
    print(f"ci-candidate: 候補 {candidate} は{_scope(prefix)}に成功した: {url}")
    _record_success(candidate, prefix)
    return 0


def required_reasons(paths: list[str]) -> list[str]:
    reasons = ci_only_reasons(paths)
    if len(paths) >= _REQUIRED_FILE_COUNT:
        reasons.append(f"変更ファイルが{len(paths)}件（{_REQUIRED_FILE_COUNT}件以上）")
    if verification_records.requires_impact_record(paths):
        reasons.append("Pythonファイル・役割文書・画面の資産")
    return reasons


def ci_only_reasons(paths: list[str]) -> list[str]:
    reasons = []
    rules = (
        (
            "CIの設定と判定スクリプト",
            lambda path, name: path.startswith(".github/") or (path.startswith("scripts/ci_") and path.endswith(".py")),
        ),
        (
            "性能回帰のチェックの基盤",
            lambda path, name: path == "agent-toolkit/agent_toolkit/_testing/work_scenarios.py" or "perf_regression" in path,
        ),
        (
            "更新の処理（update-dotfilesと更新時に実行されるchezmoiの設定・スクリプト）",
            lambda path, name: (
                "update_dotfiles" in name
                or name.startswith("update-dotfiles")
                or path == "scripts/check_update_dotfiles_upgrade.py"
                or path == ".chezmoiroot"
                or (path.startswith(".chezmoi-source/") and path.count("/") == 1 and name.startswith((".chezmoi", "run_")))
            ),
        ),
        (
            "Windowsだけで動く処理",
            lambda path, name: name.endswith(_WINDOWS_SUFFIXES) or "-windows" in path or "windows" in name.lower(),
        ),
    )
    for label, matches in rules:
        hits = [path for path in paths if matches(path, path.rsplit("/", 1)[-1])]
        if hits:
            reasons.append(f"{label}（{', '.join(hits[:3])}{' ほか' if len(hits) > 3 else ''}）")
    return reasons


def platform_reasons(root: pathlib.Path, paths: list[str]) -> list[str]:
    """`common-checks.yaml`の`platform`で省くジョブが確かめるものを増やしたら、条件を足す。 pyfltr: allow-comment(連動先)"""
    reasons = ci_only_reasons(paths)
    rules: tuple[tuple[str, typing.Callable[[str], bool]], ...] = (
        ("Rustと共有の設定", lambda path: path.startswith("rust/") or ci_scope.is_shared(path)),
        (
            "導入と適用の処理",
            lambda path: (
                path.startswith(("install.", "install_", "pytools/_internal/", "pytools/post_apply.py", "bin/", "libexec/"))
                or path.endswith((".sh", ".tmpl"))
            ),
        ),
        ("省くジョブだけが動かす試験", lambda path: _needs_platform_job(root, path)),
    )
    for label, matches in rules:
        if hits := [path for path in paths if matches(path)]:
            reasons.append(f"{label}（{', '.join(hits[:3])}{' ほか' if len(hits) > 3 else ''}）")
    return reasons


def _needs_platform_job(root: pathlib.Path, path: str) -> bool:
    """書き方で見分けるため漏れがありうる。漏れた失敗は、全部を動かすマージキューの候補で見つかる。
    pyfltr: allow-comment(判断の理由)
    """
    if path in ci_skipped_tests.EXCLUDED_FILES:
        return True
    if "_test" not in path.rsplit("/", 1)[-1] or not path.endswith(".py") or not (root / path).is_file():
        return False
    text = (root / path).read_text(encoding="utf-8")
    return any(name in text for name in ("linux_vm", "installer_runners")) or (
        "mark.windows" in text and _WINDOWS_ONLY.search(text) is not None
    )


def _remote_heads(pattern: str) -> dict[str, str]:
    lines = _run("git", "ls-remote", "origin", f"refs/heads/{pattern}").splitlines()
    return {ref.removeprefix("refs/heads/"): oid for oid, ref in (line.split("\t") for line in lines)}


def _remote_head(branch: str) -> str:
    return _remote_heads(branch).get(branch, "")


def _missing_released(candidate: str) -> str | None:
    if not _remote_head(_RELEASED):
        return None
    _run("git", "fetch", "--quiet", "origin", f"+refs/heads/{_RELEASED}:refs/remotes/origin/{_RELEASED}")
    released = _run("git", "rev-parse", f"refs/remotes/origin/{_RELEASED}")
    return None if lane_records.is_ancestor(pathlib.Path.cwd(), released, candidate) else released


def queue_release_action(released: str) -> str:
    """列の候補がリリースを含まない時の次の操作を、今の`develop`から決める。 pyfltr: allow-comment(判断の理由)"""
    _run("git", "fetch", "--quiet", "origin", "+refs/heads/develop:refs/remotes/origin/develop")
    if lane_records.is_ancestor(pathlib.Path.cwd(), released, "refs/remotes/origin/develop"):
        return (
            "次の操作: `origin/develop`の先端を取り込んで渡し直す"
            "（レーンのブランチは`git merge origin/develop`、マージキューの候補はその先端から作り直す）。"
        )
    return "次の操作: リリースの戻しのマージが`develop`へ入るのを待つ（`origin/develop`もまだ含まない）。"


def _check_locally(candidate: str) -> int:
    root = pathlib.Path.cwd()
    if not verification_records.needs_review_static(root, candidate):
        return 0
    if not (refs := verification_records.integration_refs(root)):
        raise ValueError("統合先のdevelopが見つからない")
    base = _run("git", "merge-base", candidate, *refs)
    print(
        f"ci-candidate: 候補 {candidate} は手元の検査の成功記録がない。{base} からの変更をプッシュの前に検査する。", flush=True
    )
    if pyfltr_precommit.main(["--review-static", base, "--whole"]) == 0:
        return 0
    print(
        f"ci-candidate: 候補 {candidate} は手元の検査を通らなかったため、プッシュしなかった。"
        "次の操作: 上に出た失敗を直してコミットし、同じ引数で再実行する。",
        flush=True,
    )
    return wait_ci.EXIT_CI_FAILED


def _delete_command(branch: str, candidate: str) -> list[str]:
    ref = f"refs/heads/{branch}"
    return ["git", "push", f"--force-with-lease={ref}:{candidate}", "origin", "--delete", ref]


def _delete(branch: str, candidate: str) -> None:
    remote = _remote_head(branch)
    if remote == candidate:
        try:
            _run(*_delete_command(branch, candidate))
        except subprocess.CalledProcessError:
            remote = _remote_head(branch)
            if remote == candidate:
                raise
        else:
            return
    if remote:
        print(f"ci-candidate: 一時ブランチ {branch} は別のコミット {remote} を指すため削除しなかった。")


def verify(
    base: str | None,
    *,
    prefix: str,
    timeout: float,
    required_only: bool = False,
    share: bool = True,
    local_check: bool = True,
    check_previous_failures: bool = True,
) -> int:
    candidate = _run("git", "rev-parse", "HEAD")
    if (
        base is not None
        and process_tree.run_with_timeout(
            ["git", "merge-base", "--is-ancestor", base, candidate], check=False, timeout=_COMMAND_TIMEOUT
        ).returncode
    ):
        print(f"ci-candidate: 統合先 {base} が候補 {candidate} の祖先でない。統合先を候補へマージしてから再実行する。")
        return wait_ci.EXIT_USAGE
    if required_only:
        if base is None:
            print("ci-candidate: --required-onlyには統合先のコミットを指定する。")
            return wait_ci.EXIT_USAGE
        changed = _run("git", "diff", "--name-only", "--no-renames", "-z", base, candidate).split("\0")[:-1]
        reasons = ci_only_reasons(changed)
        if not reasons:
            print(
                f"ci-candidate: 統合先 {base} からの変更{len(changed)}件はCIだけの検査の条件に当たらない。候補のCIを待たない。"
            )
            return 0
        print(f"ci-candidate: 候補のCI全体を待つ条件に当たる: {'、'.join(reasons)}", flush=True)
    heads = _remote_heads(f"{prefix}*")
    repository = _repository()
    ci_expiry.discard_superseded(repository, prefix, heads)
    with ci_cache.in_use():
        return _verify_candidate(
            base,
            prefix,
            timeout,
            candidate,
            heads,
            repository,
            share=share,
            local_check=local_check,
            check_previous_failures=check_previous_failures,
        )


def _verify_candidate(
    base: str | None,
    prefix: str,
    timeout: float,
    candidate: str,
    heads: dict[str, str],
    repository: str,
    *,
    share: bool,
    local_check: bool,
    check_previous_failures: bool,
) -> int:
    own = _own_branch(prefix)
    shared = heads if share else ()
    branch = next((name for name in (own, *shared) if heads.get(name) == candidate), own)
    baseline = _baseline(prefix, candidate)
    target = ["--repo", repository, "--forge", "github", "--ref", f"refs/heads/{branch}", "--source-ref", "HEAD"]
    if heads.get(branch) != candidate:
        if (url := _succeeded(repository, prefix, candidate)) is not None:
            print(f"ci-candidate: 候補 {candidate} は{_scope(prefix)}に成功済み: {url}")
            _record_success(candidate, prefix)
            return 0
        if check_previous_failures and (code := _check_previous_failures(repository, candidate)):
            return code
        if local_check and (code := _check_locally(candidate)):
            return code
        # 呼び出し元（`lane_merge_queue.py`の`_VERIFY_SECONDS`）の上限を超えないよう、待った分を差し引く。
        # pyfltr: allow-comment(連動先)
        if timeout > 0:
            started = time.monotonic()
            _yield_to_priority(repository, started + min(timeout, _YIELD_SECONDS))
            timeout -= time.monotonic() - started
            if timeout <= 0:
                print(
                    f"ci-candidate: 順番待ちで時間切れになったため、候補 {candidate} をプッシュしなかった。同じ引数で再実行する。"
                )
                return wait_ci.EXIT_TIMEOUT
        # 手元の検査は順番待ちを含めて数分かかりうるので、その間のリリースも見る。 pyfltr: allow-comment(判断の理由)
        if (released := _missing_released(candidate)) is not None:
            # 手元の検査を省くのは列の検証だけである。 pyfltr: allow-comment(判断の理由)
            action = (
                f"次の操作: `git merge origin/{_RELEASED}`で取り込んでから、同じ引数で再実行する。"
                if local_check
                else queue_release_action(released)
            )
            print(
                f"ci-candidate: 候補 {candidate} がorigin/{_RELEASED}（{released}）を含まないため、プッシュしなかった。{action}"
            )
            return wait_ci.EXIT_TIMEOUT
        if share:
            started = time.monotonic()
            if (
                code := _rerun_failed(repository, prefix, candidate, timeout, record_failure=check_previous_failures)
            ) is not None:
                return code
            timeout -= time.monotonic() - started
        if timeout <= 0:
            return wait_ci.EXIT_TIMEOUT
        baseline.parent.mkdir(parents=True, exist_ok=True)
        baseline.unlink(missing_ok=True)
        code = wait_ci.main(["--write-baseline", str(baseline), "--sha", candidate, *target])
        if code:
            return code
        previous = heads.get(branch, "")
        ref = f"refs/heads/{branch}"
        _run("git", "push", f"--force-with-lease={ref}:{previous}", "origin", f"{candidate}:{ref}")
        if check_previous_failures:
            _record_pending_run(prefix, candidate)
        replaced = f"前の候補 {previous} を置き換えた。" if previous else ""
        print(f"ci-candidate: 候補 {candidate} を {branch} へプッシュした。{replaced}{_scope(prefix)}を待つ。", flush=True)
    elif timeout <= 0:
        return wait_ci.EXIT_TIMEOUT
    wait = ["--baseline", str(baseline)] if baseline.is_file() else ["--wait-sha", candidate, *target]
    common = ["--timeout", str(timeout), "--poll-interval", str(_POLL_SECONDS), "--registration-grace", "180"]
    with wait_ci_records.EARLY_FAILURE_GUIDANCE.set(
        f"残りのジョブは同じ候補を再プッシュせず、`gh run list --commit {candidate}`で既存のrunを特定し、"
        "`gh run view <run-id>`で確認する"
    ):
        started = time.monotonic()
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
        print(
            f"ci-candidate: 候補 {candidate} のCIの結果を照会できなかった（終了{code}）。CIの失敗を示すものではない。"
            f"{branch} を残したので、照会できない原因を解消してから同じ引数で再実行すると、同じrunの待機を再開する。"
        )
        return code
    baseline.unlink(missing_ok=True)
    if code == wait_ci.EXIT_NO_RUNS and branch != own:
        print(f"ci-candidate: 別の作業ツリーの {branch} ではCIが登録されなかった。{own} へプッシュして確かめる。", flush=True)
        timeout -= time.monotonic() - started
        if timeout <= 0:
            return wait_ci.EXIT_TIMEOUT
        return verify(
            base,
            prefix=prefix,
            timeout=timeout,
            share=False,
            local_check=local_check,
            check_previous_failures=check_previous_failures,
        )
    if code == wait_ci.EXIT_SUCCESS:
        print(f"ci-candidate: 候補 {candidate} は{_scope(prefix)}に成功した。")
        _record_success(candidate, prefix)
    elif code == wait_ci.EXIT_NO_RUNS:
        print(f"ci-candidate: 候補 {candidate} のCIは登録されなかった（終了{code}）。同じ引数で再実行し、プッシュし直す。")
    else:
        if check_previous_failures and code in {wait_ci.EXIT_CI_FAILED, wait_ci.EXIT_NEW_FAILURE}:
            _record_last_failure(repository, prefix, candidate)
        print(f"ci-candidate: 候補 {candidate} はCIに成功しなかった（終了{code}）。失敗を直したコミットで再実行する。")
    if branch == own:
        try:
            _delete(branch, candidate)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(
                f"ci-candidate: 一時ブランチ {branch} を消せずに残した。上の合否は変わらない。"
                "新しいコミットの候補は、このブランチを置き換える。"
                f"同じコミットのCIをやり直す時は、先に`{shlex.join(_delete_command(branch, candidate))}`で消す。"
                f"理由: {_error_detail(error)}"
            )
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=_DESCRIPTION)
    parser.add_argument("base", nargs="?", help="統合先のコミット。指定するとHEADがこれを含むことを確かめる。")
    parser.add_argument("--branch-prefix", default=_PREFIX, help=f"一時ブランチ名の接頭辞。既定は{_PREFIX}。")
    parser.add_argument("--timeout", type=float, default=1800.0, help="1回の起動でCIを待つ秒数。既定は1800秒。")
    parser.add_argument(
        "--required-only",
        action="store_true",
        help=(
            "実行レビューの前に使う。統合先からHEADまでの変更が、.github/かscripts/ci_*、性能回帰のチェックの基盤、"
            "Windowsだけで動く処理、更新の処理（update-dotfilesとchezmoiの設定・適用時スクリプト）のいずれかに当たる時だけCI全体を待つ。統合先の指定が必要。"
        ),
    )
    args = parser.parse_args(argv)
    try:
        return verify(args.base, prefix=args.branch_prefix, timeout=args.timeout, required_only=args.required_only)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        detail = _error_detail(error)
        print(f"ci-candidate: 候補のCIを確かめられない: {detail}", file=sys.stderr)
        action = (
            ci_query_failures.RATE_LIMIT_NEXT_ACTION
            if ci_query_failures.is_rate_limited(detail)
            else "originへのプッシュ権限とghの認証を確かめて、同じ引数で再実行する。"
        )
        print(f"次の操作: {action}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
