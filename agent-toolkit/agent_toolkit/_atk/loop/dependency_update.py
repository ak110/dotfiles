"""依存の一括更新を、一覧にある個人プロジェクトで、公開を担当する場所だけが1日1回まで行う。

更新コマンドは、個人の規範の一覧（`operate-ak110-projects`「前提」）から読む。全リポジトリに`make update`を当てると、
同じ名前で本番の環境を作り直すプロジェクトがあるためである。一覧のない環境では何もしない。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import itertools
import json
import os
import pathlib
import re
import shlex
import subprocess
import typing
from collections.abc import Callable, Iterable, Mapping
from time import monotonic

from agent_toolkit._atk import (
    config_repositories,
    lane_merge_queue,
    lane_records,
    managed_temp,
    trial_worktree,
    wait_ci_records,
)
from agent_toolkit._atk.loop.supervisor_records import CommandResult
from agent_toolkit._atk.loop_state import publication_scope
from agent_toolkit._atk.wi import add as wi_add
from agent_toolkit._atk.wi import constants as wi_constants
from agent_toolkit._atk.wi import entry_index
from agent_toolkit._common import inherited_venv, process_tree, storage_locations
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt

INTERVAL_SECONDS = 24 * 3600.0
"""ユーザーが示した「1日以上前」に合わせる。差分がない日と合格した日は、エージェントの費用がかからない。
pyfltr: allow-comment(判断の理由)
"""
FAILURE_LIMIT = 2
"""通信の失敗やほかの更新との重なりは次の回で直るため、続けて失敗した時だけ担当に渡す。 pyfltr: allow-comment(判断の理由)"""
CI_BRANCH = "ci/dependency-update"
HANDOFF_PREFIX = "handoff/dependency-update-"
_HOLD = (
    "上げない依存は、更新コマンドの対象から外す設定を理由とともに入れる（WIに書くだけでは、次の一括更新がまた上げて失敗する）。"
    "このWIが終わるまで、このリポジトリの一括更新は始まらない。上流の対応を待つ時も、外す設定を先に取り込んでこのWIを終える。"
)
_HANDOFF_TITLE = "# 依存をまとめて更新する"
_FAILURE_TITLE = "# 失敗が続く依存の一括更新を、直すか据え置く"
_PROPOSAL_PREFIX = f"{wi_constants.DEPENDENCY_UPDATE_SOURCE}/"
_FILE = "dependency-updates.json"
_SKILL = ".agents/skills/operate-ak110-projects/SKILL.md"
_COLUMN = "一括更新コマンド"
_REFLECT_COLUMN = "手元への反映コマンド"
_EXCLUDED = "対象外"
_NO_REFLECTION = "なし"
_NAME = re.compile(r"`([\w.-]+/[\w.-]+)`")
_COMMAND = re.compile(r"`([^`]+)`")
_UPDATE_SECONDS = 3600.0
_CI_SECONDS = 2700
_REFLECT_SECONDS = 600.0

type State = dict[str, dict[str, float]]
type Atk = Callable[[list[str], float], subprocess.CompletedProcess[str]]


class UpdateError(Exception):
    def __init__(self, reason: str, *, commit: str | None = None, ci: str = "") -> None:
        super().__init__(reason)
        self.commit = commit
        self.ci = ci


class MovedError(Exception):
    """統合先が進んだか、公開前の変更が手元にある。失敗に数えず、次の回でやり直す。 pyfltr: allow-comment(判断の理由)"""


@dataclasses.dataclass(frozen=True)
class Commands:
    update: str
    reflect: str | None


@dataclasses.dataclass(frozen=True)
class Target:
    repo: str
    item: config_repositories.RepositoryEntry
    command: str
    reflect: str | None


def read_commands() -> dict[str, Commands]:
    path = storage_locations.home() / _SKILL
    if not path.exists():
        return {}
    return parse_commands(path)


def parse_commands(path: pathlib.Path) -> dict[str, Commands]:
    text = path.read_text(encoding="utf-8")
    _, found, rest = text.partition(f"| {_COLUMN} | {_REFLECT_COLUMN} |")
    if not found:
        raise ValueError(f"{path}に「{_COLUMN}」と「{_REFLECT_COLUMN}」の列を持つ表がない")
    commands = {}
    for line in itertools.takewhile(lambda row: row.startswith("|"), rest.splitlines()[2:]):
        cells = [cell.strip() for cell in line.split("|")[1:4]]
        if len(cells) == 3 and cells[1] == _EXCLUDED:
            continue
        name, update = (pattern.fullmatch(cell) for pattern, cell in zip((_NAME, _COMMAND), cells, strict=False))
        reflect = _COMMAND.fullmatch(cells[2]) if len(cells) == 3 else None
        if name is None or update is None or (reflect is None and cells[2:] != [_NO_REFLECTION]):
            # 読めない行を飛ばすと、そのプロジェクトの更新が止まったことに誰も気付かない。 pyfltr: allow-comment(判断の理由)
            raise ValueError(f"{path}の「{_COLUMN}」の表に読めない行がある: {line}")
        commands[f"github.com/{name[1]}"] = Commands(update[1], reflect and reflect[1])
    return commands


def read_state(directory: pathlib.Path) -> State:
    try:
        return json.loads((directory / _FILE).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}


def _record(
    directory: pathlib.Path, repo: str, *, at: float | None = None, tried: float | None = None, failures: int = 0
) -> None:
    state = read_state(directory)
    kept = state.get(repo, {})
    state[repo] = {
        "at": kept.get("at", 0.0) if at is None else at,
        "tried": kept.get("tried", 0.0) if tried is None else tried,
        "failures": failures,
    }
    atomic_write(directory / _FILE, json.dumps(state, ensure_ascii=False, indent=2))


def _own(row: entry_index.IndexedEntry) -> bool:
    """担当がこの仕事のAWIから作った後続も`source`が同じになるため、登録の時に付けた`proposal_id`で見分ける。

    `proposal_id`を付ける前のバージョンが登録したAWIは、題名で見分ける。 pyfltr: allow-comment(判断の理由)
    """
    if str(row.metadata.get("proposal_id")).startswith(_PROPOSAL_PREFIX):
        return True
    return row.metadata.get("source") == wi_constants.DEPENDENCY_UPDATE_SOURCE and row.body.lstrip().startswith(
        (_HANDOFF_TITLE, _FAILURE_TITLE)
    )


def due(
    directory: pathlib.Path,
    commands: Mapping[str, Commands],
    entries: Iterable[entry_index.IndexedEntry],
    now: float,
) -> list[Target]:
    """この仕事のAWIが終わっていないリポジトリは、日数を数え直す。閉じた直後に、同じ更新を始めないためである。
    pyfltr: allow-comment(判断の理由)
    """
    unfinished = {
        str(row.metadata.get("target_repo")) for row in entries if row.state in wi_constants.WI_ACTIVE_STATES and _own(row)
    }
    for repo in unfinished & commands.keys():
        _record(directory, repo, at=now)
    state = read_state(directory)
    found = [
        Target(repo, item, commands[repo].update, commands[repo].reflect)
        for repo, item in publication_scope.repositories().items()
        if repo in commands
        and repo not in unfinished
        and item.get("edit") != "deny"
        and now - state.get(repo, {}).get("at", 0.0) >= INTERVAL_SECONDS
        and publication_scope.responsible(repo)
    ]
    # 1回に1件だけ更新するため、見送りや失敗の続く1件が先頭に残ると、ほかの更新が始まらない。
    # pyfltr: allow-comment(判断の理由)
    return sorted(found, key=lambda target: state.get(target.repo, {}).get("tried", 0.0))


def with_work(targets: Iterable[Target], entries: Iterable[entry_index.IndexedEntry], ready: set[str]) -> list[Target]:
    working = {
        str(row.metadata.get("target_repo"))
        for row in entries
        if row.kind == wi_constants.WI_TYPE_AWI
        and not _own(row)
        and (row.state == wi_constants.WI_STATE_PROCESSING or row.path.name in ready)
    }
    return [target for target in targets if target.repo in working]


def run(directory: pathlib.Path, notes: pathlib.Path, target: Target, at: datetime.datetime, atk: Atk) -> CommandResult:
    repo = target.repo
    failures = int(read_state(directory).get(repo, {}).get("failures", 0))
    logs, name = directory / "commands", f"dependency-update-{repo.rpartition('/')[2]}"
    logs.mkdir(parents=True, exist_ok=True)
    previous = max(logs.glob(f"{name}-*.txt"), default=None)
    log = logs / f"{name}-{at.astimezone():%Y%m%d-%H%M%S}.txt"
    failed = None
    if failures >= FAILURE_LIMIT:
        failed, log = UpdateError("途中で打ち切られた更新が続いた（時限か、常駐の停止）"), previous or log
    else:
        # 打ち切られると後の記録が残らないため、始める前に失敗として数える。 pyfltr: allow-comment(判断の理由)
        _record(directory, repo, tried=at.timestamp(), failures=failures + 1)
        try:
            result = _update(notes, target, at, atk, log)
        except MovedError as error:
            _record(directory, repo, failures=failures)
            return CommandResult(False, f"{repo}: 次の回に見送った（{error}）")
        except UpdateError as error:
            failed = error
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            failed = UpdateError(f"{type(error).__name__}: {error}")
        else:
            _record(directory, repo, at=at.timestamp())
            return CommandResult(result.handoff, f"{repo}: {result.text}")
    if failures + 1 < FAILURE_LIMIT:
        return CommandResult(False, f"{repo}: 失敗した。次の回にもう一度試す（{failed}）")
    _add(notes, target, at, _failure_body(target, failed, log))
    _record(directory, repo, at=at.timestamp())
    return CommandResult(False, f"{repo}: 失敗が続いたため、AWIを登録した（{failed}）")


def _update(notes: pathlib.Path, target: Target, at: datetime.datetime, atk: Atk, log: pathlib.Path) -> CommandResult:
    source = pathlib.Path(target.item["path"])
    branch = publication_scope.merge_target(target.repo)
    if branch is None:
        raise ValueError("統合先のブランチを決められない")
    base = _fetch(source, branch)
    queued = publication_scope.merge_queue_of(target.repo) is not None
    if not queued:
        _check_local(source, branch, base)
    _delete_leftovers(source)
    with _tree(source, target.repo, base) as tree:
        _run_command(tree, target.command, log, _UPDATE_SECONDS)
        lane_records.git(tree, "add", "--all")
        if not lane_records.git(tree, "diff", "--cached", "--name-only"):
            return CommandResult(False, "差分なし")
        # 検証は、下で待つCIが全部のOSで行う。 pyfltr: allow-comment(判断の理由)
        message = f"chore(deps): 依存をまとめて更新する\n\nprocess-loopの定期の仕事が`{target.command}`で更新した。"
        lane_records.git(tree, "commit", "--no-verify", "--quiet", "-m", message)
        commit = lane_records.git(tree, "rev-parse", "HEAD")
        lane_records.git(tree, "push", "--no-verify", "--force", "origin", f"{commit}:refs/heads/{CI_BRANCH}")
        _wait_ci(target.repo, commit, atk, log)
        if queued:
            return CommandResult(False, _hand_off(notes, target, at, tree, base, commit))
        # CI中にレーンが進むため、手元を確かめ直してから反映まで同じ排他を取る。 pyfltr: allow-comment(判断の理由)
        with lane_records.target_locked({"common_dir": lane_records.common(source)}, branch):
            _check_local(source, branch, base)
            _land(tree, branch, base, commit)
            problem = lane_merge_queue.advance_checkout_locked(source, branch)
    _clean_up(source)
    if problem is None:
        problem = _reflect(source, target.reflect, log)
    elif target.reflect is not None:
        problem += f"。直した後に{source}で`{target.reflect}`を動かす"
    return CommandResult(problem is not None, f"{branch}へ取り込んだ（{commit[:10]}）" + (f"。{problem}" if problem else ""))


def _reflect(source: pathlib.Path, command: str | None, log: pathlib.Path) -> str | None:
    """取り込みは済んでいるため、失敗しても更新をやり直さず、反映だけを担当に渡す。 pyfltr: allow-comment(判断の理由)"""
    if command is None:
        return None
    try:
        _run_command(source, command, log, _REFLECT_SECONDS)
    except (UpdateError, OSError, subprocess.SubprocessError) as error:
        return f"{source}で動いている開発環境へ反映できない（出力は{log}）: {error}"
    return None


def _fetch(source: pathlib.Path, branch: str) -> str:
    ref = f"refs/remotes/origin/{branch}"
    lane_records.git(source, "fetch", "--no-tags", "--no-write-fetch-head", "origin", f"+refs/heads/{branch}:{ref}")
    return lane_records.git(source, "rev-parse", ref)


def _delete(source: pathlib.Path, *branches: str) -> None:
    if branches:
        lane_records.git(source, "push", "--no-verify", "origin", *(f":refs/heads/{branch}" for branch in branches))


def _clean_up(source: pathlib.Path) -> None:
    """取り込みか引き渡しは済んでいるため、消せなくても失敗に数えない。残りは次の回が消す。 pyfltr: allow-comment(判断の理由)"""
    with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
        _delete(source, CI_BRANCH)


def _delete_leftovers(source: pathlib.Path) -> None:
    """この仕事のAWIが残っている間は始めないため、前の回の一時ブランチはもう使われない。 pyfltr: allow-comment(判断の理由)"""
    listed = lane_records.git(
        source, "ls-remote", "--refs", "origin", f"refs/heads/{CI_BRANCH}", f"refs/heads/{HANDOFF_PREFIX}*"
    )
    _delete(source, *(line.partition("\t")[2].removeprefix("refs/heads/") for line in listed.splitlines()))


@contextlib.contextmanager
def _tree(source: pathlib.Path, repo: str, base: str) -> typing.Generator[pathlib.Path]:
    parent = managed_temp.create_managed_temp("dependency-update")
    # Composeのプロジェクト名はディレクトリ名で決まり、ほかの作業ツリーと同じ名前だと互いの資源を消す。
    # pyfltr: allow-comment(外部制約)
    path = parent / f"{repo.rpartition('/')[2]}-{parent.name}".lower()
    trial = trial_worktree.create(source, path, base=base, discard=True)
    try:
        yield path
    finally:
        if trial_worktree.finish(trial.id, expected_path=path).removed:
            with contextlib.suppress(OSError):
                parent.rmdir()


def _run_command(tree: pathlib.Path, command: str, log: pathlib.Path, timeout: float) -> None:
    environment = os.environ.copy()
    inherited_venv.strip_inherited_venv(environment)
    inherited_venv.strip_distribution_pythonpath(environment, keep_under=tree)
    environment["MISE_TRUSTED_CONFIG_PATHS"] = str(tree)
    with log.open("a", encoding="utf-8") as stream:
        code = process_tree.run_with_timeout(
            shlex.split(command),
            cwd=tree,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        ).returncode
    if code:
        raise UpdateError(f"`{command}`が終了{code}")


def _wait_ci(repo: str, commit: str, atk: Atk, log: pathlib.Path) -> None:
    args = ["run-script", "wait-ci", "--", "--wait-sha", commit, "--repo", repo.partition("/")[2], "--forge", "github"]
    record = managed_temp.create_managed_temp("dependency-ci") / "failures.json"
    args += ["--ref", f"refs/heads/{CI_BRANCH}", "--failure-record", str(record)]
    start = monotonic()
    elapsed = 0.0
    failures: set[str] = set()
    resuming = False
    complete = False
    while elapsed < _CI_SECONDS:
        remaining = _CI_SECONDS - elapsed
        limits = ["--registration-grace", str(max(0, 300 - elapsed)), "--timeout", str(remaining)]
        try:
            result = atk([*args, *limits], remaining + 300.0)
        except subprocess.TimeoutExpired:
            reason = "wait-ciの応答が時限内に届かなかった"
            break
        if result.returncode == 0:
            if resuming:
                reason = "失敗を確認した後の再照会でwait-ciが終了0を返した"
                break
            return
        reason = f"wait-ciの終了{result.returncode}"
        output = result.stdout
        if saved := re.match(r"保存先: (.+)", output):
            try:
                output = pathlib.Path(saved[1]).read_text(encoding="utf-8")
            except OSError as error:
                reason += f"、失敗一覧を読めない: {error}"
                break
        with log.open("a", encoding="utf-8") as stream:
            stream.write(f"\n{output}\n{result.stderr}")
        failures.update(line for line in output.splitlines() if line.startswith(("run ", "job ")))
        if result.returncode != wait_ci_records.EXIT_NEW_FAILURE:
            complete = result.returncode == wait_ci_records.EXIT_CI_FAILED
            break
        resuming = True
        elapsed = monotonic() - start
    else:
        reason = "CIの待機時限に達した"
    summary = ""
    if failures:
        summary = "確認した失敗:\n\n```text\n" + diagnostic_excerpt("\n".join(sorted(failures))) + "\n```\n\n"
    if not complete:
        summary += "CIの結果は未確定。上のコミットの実行一覧と各ジョブの最終結果をGitHub Actionsで確認する。\n\n"
    raise UpdateError(f"更新したコミット{commit[:10]}のCIが合格しなかった（{reason}）", commit=commit, ci=summary)


def _check_local(source: pathlib.Path, branch: str, base: str) -> None:
    local = f"refs/heads/{branch}"
    if lane_records.git(source, "for-each-ref", "--format=%(objectname)", local):
        ahead = lane_records.git(source, "rev-list", "--count", f"{base}..{local}")
        if ahead != "0":
            raise MovedError(f"公開前の変更が手元に{ahead}件ある")


def _land(tree: pathlib.Path, branch: str, base: str, commit: str) -> None:
    ref = f"refs/heads/{branch}"
    try:
        lane_records.git(tree, "push", "--no-verify", f"--force-with-lease={ref}:{base}", "origin", f"{commit}:{ref}")
    except ValueError, subprocess.SubprocessError:
        observed = lane_records.git(tree, "ls-remote", "--refs", "origin", ref).partition("\t")[0]
        if observed == commit:
            return
        if observed != base:
            raise MovedError(f"CIを待つ間に{branch}が進んだ") from None
        raise


def _hand_off(notes: pathlib.Path, target: Target, at: datetime.datetime, tree: pathlib.Path, base: str, commit: str) -> str:
    branch = f"{HANDOFF_PREFIX}{commit[:12]}"
    lane_records.git(tree, "push", "--no-verify", "origin", f"{commit}:refs/heads/{branch}")
    files = lane_records.git(tree, "diff", "--name-only", base, commit).splitlines()
    listed = "\n".join(f"- `{name}`" for name in files)
    body = (
        f"{_HANDOFF_TITLE}\n\n"
        "日々の一括更新を、検証に合格した形で統合先へ入れる。\n\n"
        "## 反映内容と反映先\n\n"
        f"`{target.command}`で更新した次のファイルを、マージキューから統合先へ入れる。\n\n{listed}\n\n"
        f"マージキューから戻された時は、失敗の原因を直すか、上げない依存を決める。{_HOLD}\n\n"
        "## 調査結果と判断根拠\n\n"
        "process-loopの定期の仕事`dependency-update`が更新した。コードの変更はなく、更新したコミットのCIは合格した。\n\n"
        "## 完成条件\n\n更新が統合先に入るか、上げない依存を更新の対象から外す設定が統合先に入っている。\n\n"
        f"## 実装と検証の結果\n\n先端: {commit}\nCI: 合格（`{CI_BRANCH}`）\n"
    )
    _add(notes, target, at, body, merge_branch=branch)
    _clean_up(tree)
    return f"マージキューへ渡した（{commit[:10]}）"


def _failure_body(target: Target, failed: UpdateError, log: pathlib.Path) -> str:
    output = diagnostic_excerpt(log.read_text(encoding="utf-8").strip(), tail_chars=2000) if log.exists() else "なし"
    kept = (
        f"更新したコミット: `{failed.commit}`（一時ブランチ`{CI_BRANCH}`。次の一括更新で消える）\n\n" if failed.commit else ""
    )
    return (
        f"{_FAILURE_TITLE}\n\n"
        "依存の一括更新が止まったままにならないようにする。\n\n"
        "## 反映内容と反映先\n\n"
        f"`{target.command}`を作業ツリーで実行して失敗を再現し、"
        "`~/.agents/skills/operate-ak110-projects/SKILL.md`「依存の一括更新」に従って、原因を直すか、上げない依存を決める。"
        f"{_HOLD}更新できた分は同じ変更で取り込む。\n\n"
        "## 調査結果と判断根拠\n\n"
        f"process-loopの定期の仕事`dependency-update`が{FAILURE_LIMIT}回続けて失敗した。最後の理由: {failed}\n\n"
        f"{kept}{failed.ci}最後の出力の末尾（全文は`{log}`、7日で消える）:\n\n```text\n{output}\n```\n\n"
        "## 完成条件\n\n一括更新が終了0で終わって検証に合格する（上げない依存があれば、更新の対象から外す設定を入れた後の結果で確かめる）。\n"
    )


def _add(notes: pathlib.Path, target: Target, at: datetime.datetime, body: str, *, merge_branch: str | None = None) -> None:
    settings = config_repositories.branch_settings(target.item)
    lines = [f"target_repo: {target.repo}"]
    if settings is not None:
        lines.append(f"target_branch: {settings.default_branch}")
    lines += [f"source: {wi_constants.DEPENDENCY_UPDATE_SOURCE}", "kind: feature"]
    lines.append(f"proposal_id: {_PROPOSAL_PREFIX}{target.repo}/{at.timestamp():.0f}")
    if merge_branch is not None:
        lines.append(f"merge_branch: {merge_branch}")
    wi_add.add_entries(
        notes,
        messages=["---\n" + "\n".join(lines) + f"\n---\n\n{body}"],
        target_repo=target.repo,
        source=wi_constants.DEPENDENCY_UPDATE_SOURCE,
        now=at,
    )
