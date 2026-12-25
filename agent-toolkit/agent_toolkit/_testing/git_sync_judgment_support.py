from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import pathlib

from agent_toolkit._atk import git_sync
from agent_toolkit._atk.wi import background_sync
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.git_sync_world_support import (
    ENTRY_DIRECTORY,
    Repositories,
    Run,
    Scenario,
    Update,
    entry_file,
    merged_contents,
)
from agent_toolkit._testing.interleaving_properties import Property


def _blob_id(content: str) -> str:
    data = content.encode("utf-8")
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def _kept(update: Update, scenario: Scenario, blobs: set[str]) -> bool:
    merged = merged_contents(tuple(other for other in scenario.updates if other.path == update.path))
    return any(_blob_id(content) in blobs for content in (update.content, *merged))


def _reachable_blobs(repository: pathlib.Path, ref: str) -> set[str]:
    output = git_repository.git_output(repository, "rev-list", "--objects", ref)
    return {line.split()[0] for line in output.splitlines()}


def _outcome_name(outcome: object) -> str:
    return type(outcome).__name__ if isinstance(outcome, BaseException) else str(outcome)


STOPS = Property(
    "どの主体も止まらない",
    "すべての主体がロック待ちで止まった状態に至らず、各主体が停止の上限内に終わる（`_schedules`のdeadlockの判定と停止の上限）",
    "WIの操作と同期が止まり、後続の操作も同じロックを待ち続ける",
)


@dataclasses.dataclass
class Verdict:
    trace: list[str]
    outcomes: dict[str, str]
    end_state: str = ""
    content_conflict: bool = False
    violations: dict[Property, list[str]] = dataclasses.field(default_factory=dict)

    def violate(self, prop: Property, message: str) -> None:
        self.violations.setdefault(prop, []).append(message)


LOCKED = Property(
    "共有cloneの操作はロックの内側",
    "複数の主体が使うcloneへの操作は、配置などの照会を除き、そのcloneのロックを持つ主体だけが行う",
    "他の主体の操作の途中の状態を読むか書き換え、変更が消えるか別のcommitへ混ざる",
)
_CLEAN_END = Property(
    "途中の状態を残さない",
    "操作の終了時に、どのcloneもrebaseの途中でなく、未保存の変更もない",
    "そのホストの全てのWIの保存と送信が、人が直すまで止まる",
)


def _judge_ends(repositories: Repositories, run: Run, verdict: Verdict) -> None:
    for step in run.unlocked:
        verdict.violate(LOCKED, step)
    for clone in repositories.clones:
        path = repositories.path(clone)
        if git_sync.is_rebase_in_progress(path) or git_repository.git_output(path, "status", "--porcelain"):
            verdict.violate(_CLEAN_END, f"{clone}がrebaseの途中か、未保存の変更を残した")


_SUCCESS_ACCEPTED = Property(
    "成功は受理を伴う",
    "成功で終わった操作は、更新をcommitしている",
    "保存していない変更を、保存したと誤る",
)
_REFUSED_CLEAN = Property(
    "受理前の失敗は変更を残さない",
    "受理の前に失敗した操作は、作業ツリーに変更を残さない",
    "失敗した操作の書きかけが作業ツリーに残り、後の操作のcommitへ混ざる",
)
_NOT_LOST = Property(
    "受理した更新を失わない",
    "commitした更新は、後続の同期の後もremoteか自分のcloneのmainにある",
    "WIの状態遷移や結果がエラーも出ずに消える",
)
_SUCCESS_REMOTE = Property(
    "成功した更新はremoteにある",
    "同期した操作が成功した更新はremoteにある。非同期操作の成功はローカルのcommitの受理を表す",
    "同期成功の報告を誤るか、ローカル保存が完了していない",
)


def _judge_updates(
    repositories: Repositories,
    scenario: Scenario,
    run: Run,
    accepted: set[str],
    blobs: tuple[set[str], dict[str, set[str]]],
    verdict: Verdict,
) -> None:
    remote_blobs, local_blobs = blobs
    for update in scenario.updates:
        outcome = verdict.outcomes.get(update.actor)
        if outcome is None:
            verdict.violate(STOPS, f"{update.actor}が終わらなかった")
        elif update.kind == "archive":
            continue
        elif update.actor not in accepted:
            if outcome in ("ok", "deferred", "local"):
                verdict.violate(_SUCCESS_ACCEPTED, f"{update.actor}は{outcome}で終わったがcommitしていない")
            written = repositories.path(update.clone) / run.added.get(update.actor, update.path)
            if written.is_file() and written.read_text(encoding="utf-8") == update.content:
                verdict.violate(_REFUSED_CLEAN, f"{update.actor}は{outcome}で終わったが本文が書き換わったまま残る")
        else:
            if not _kept(update, scenario, remote_blobs | local_blobs[update.clone]):
                verdict.violate(_NOT_LOST, f"{update.actor}の更新がremoteにも{update.clone}のmainにも無い")
            if outcome == "ok" and not _kept(update, scenario, remote_blobs):
                verdict.violate(_SUCCESS_REMOTE, f"{update.actor}は成功で終わったが更新がremoteに無い")


_UNCONTENDED = Property(
    "競合がない操作は成功する",
    "競合がない操作は成功する。失敗は、他の主体が操作の間にremoteを変えた場合に限る",
    "競合のないWIの操作が失敗し、処理が止まるかやり直しになる（常に失敗する変更は、更新を失わない性質だけでは検出されない）",
)


def _judge_failures(scenario: Scenario, run: Run, verdict: Verdict) -> None:
    for update in scenario.updates:
        if not update.via_atk or isinstance(run.outcomes.get(update.actor), str):
            continue
        own = [index for index, step in enumerate(run.trace) if step.startswith(f"{update.actor}: ")]
        contended = bool(own) and any(
            written and not run.trace[index].startswith(f"{update.actor}: ")
            for index, written in enumerate(run.remote_writes)
            if own[0] <= index <= own[-1]
        )
        if not contended:
            verdict.violate(_UNCONTENDED, f"{update.actor}は他の主体がremoteを変えていない間に失敗した")


AT_END = Property(
    "操作の終了時に全て届く",
    "2つの更新と別ホストのcommitが、両方の操作の終了時にすべてremoteにある。非同期の更新は終了時のremote到達を求めない",
    "更新が他のホストへ届くのが次の操作まで遅れるか、操作をやり直す必要がある",
)
_AT_NEXT_SYNC = Property(
    "次の同期で全て届く",
    "別々の項目の更新は、受理したものが次の同期ですべてremoteに届く",
    "未pushのcommitが残り続ける",
)
NAMED = Property(
    "追加したWIは示した名前で残る",
    "後続の同期の後、remoteの、追加の時に示した名前に、追加した本文がある（`same-second-add`）",
    "2つのホストが同じ秒に追加したWIが同名になり、片方のWIの本文が写しへ移って一覧から見えなくなる",
)
NO_EXTRA_COPY = Property(
    "重なっていない変更の写しを作らない",
    "別々の項目の更新と、合成できる更新では、共有先に写しがない",
    "要らない確認待ちが付き、そのWIの採用が断られる",
)


def judge(repositories: Repositories, scenario: Scenario, run: Run) -> Verdict:
    verdict = Verdict(list(run.trace), {name: _outcome_name(value) for name, value in run.outcomes.items()})
    verdict.end_state = ", ".join(f"{name}={value}" for name, value in sorted(verdict.outcomes.items()))
    accepted = {
        update.actor
        for update in scenario.updates
        if update.kind != "archive"
        and (update.actor in run.commits or (not update.via_atk and verdict.outcomes.get(update.actor) == "ok"))
    }
    remote_blobs = _reachable_blobs(repositories.remote, "main")
    local_blobs = {clone: _reachable_blobs(repositories.path(clone), "refs/heads/main") for clone in repositories.clones}
    _judge_ends(repositories, run, verdict)
    _judge_updates(repositories, scenario, run, accepted, (remote_blobs, local_blobs), verdict)
    _judge_failures(scenario, run, verdict)
    refused = sorted(update.actor for update in scenario.updates if update.kind != "archive" and update.actor not in accepted)
    unpushed = sorted(
        update.actor
        for update in scenario.updates
        if update.actor in accepted and not update.local_only and not _kept(update, scenario, remote_blobs)
    )
    if refused or unpushed:
        verdict.violate(AT_END, f"受理前に失敗: {refused}、受理したがremoteに無い: {unpushed}")
    unsynced = {clone for clone in repositories.clones if local_blobs[clone] - remote_blobs}
    _follow_up(repositories, scenario, unsynced, verdict)
    remote_blobs = _reachable_blobs(repositories.remote, "main")
    for update in scenario.updates:
        if update.actor not in accepted:
            continue
        if not _kept(update, scenario, remote_blobs | _reachable_blobs(repositories.path(update.clone), "refs/heads/main")):
            verdict.violate(_NOT_LOST, f"後続の同期の後に、{update.actor}の更新が失われた")
        elif not _kept(update, scenario, remote_blobs):
            verdict.violate(_AT_NEXT_SYNC, f"受理した{update.actor}の更新がremoteに無い")
    for actor in sorted(run.added.keys() & accepted):
        entry = git_repository.git_output(repositories.remote, "ls-tree", "main", "--", run.added[actor])
        if _blob_id(next(update.content for update in scenario.updates if update.actor == actor)) not in entry:
            verdict.violate(NAMED, f"{actor}が追加した{run.added[actor]}がremoteに無い")
    _judge_content_conflict(repositories, scenario, run, verdict)
    if not (scenario.conflict and verdict.content_conflict):
        files = git_repository.git_output(repositories.remote, "ls-tree", "-r", "--name-only", "main").splitlines()
        if copies := [name for name in files if name.startswith("conflicts/") or "/conflict-" in name]:
            verdict.violate(NO_EXTRA_COPY, f"共有先に写しがある: {copies}")
    if any(update.kind == "reopen" for update in scenario.updates):
        _judge_archive(repositories, scenario, accepted, verdict)
    return verdict


_ATTACHMENT_KEPT = Property(
    "添付は共有先の先端に残る",
    "後続の同期の後、受理した添付が共有先の先端にある（`attach-reopen`）",
    "添付が、エラーも出ずに両方のホストから消える",
)
REOPENED_ONCE = Property(
    "再開した項目は元のパスだけにある",
    "後続の同期の後、remoteの先端で、再開した項目は元のパスだけに、ほかの項目は元のパスか台帳の一方だけにある（`archive-reopen`・`reopen-two-archived`・`attach-reopen`）",
    "再開か返信が退避に戻される、WIが消える、または二重に見えて一覧がエラーになる",
)


def _judge_archive(repositories: Repositories, scenario: Scenario, accepted: set[str], verdict: Verdict) -> None:
    remote = repositories.remote
    files = set(git_repository.git_output(remote, "ls-tree", "-r", "--name-only", "main", "--", ENTRY_DIRECTORY).splitlines())
    ledger = git_repository.run_git(remote, "show", "main:wi-archive/202611.json", check=False).stdout
    archived = {record["path"] for record in json.loads(ledger or "{}").values()}
    reopened = {update.path for update in scenario.updates if update.kind == "reopen" and update.actor in accepted}
    tree = git_repository.git_output(remote, "ls-tree", "-r", "main")
    for update in scenario.updates:
        if update.kind == "attach" and update.actor in accepted and _blob_id(update.content) not in tree:
            verdict.violate(_ATTACHMENT_KEPT, f"{update.actor}の添付が共有先の先端に無い")
    if files & archived or files | archived != scenario.base_files.keys() or not reopened <= files:
        verdict.violate(REOPENED_ONCE, f"元のパス: {sorted(files)}、台帳: {sorted(archived)}、再開: {sorted(reopened)}")


def _unseen(repositories: Repositories, run: Run, update: Update, other: Update) -> bool:
    revision = f"{run.commits[update.actor]}^:{other.path}"
    seen = git_repository.run_git(repositories.path(update.clone), "show", revision, check=False)
    return seen.returncode != 0 or seen.stdout != other.content


MERGED_BOTH = Property(
    "合成した時は両方の更新が残る",
    "状態の変更と、期限の設定と追記を、2つの主体が同じ項目へ互いの更新を見ずに行った順序では、止まらずに、remoteの先端の項目が両方の更新を持つ",
    "片方のホストの着手か追記が、エラーも出ずに消える。無関係なWIの操作まで止まる",
)
BOTH_COPIES = Property(
    "重なった時は両方の版が残る",
    "2つの主体が同じ項目を互いの更新を見ずに、合成できない形で変えた順序（それぞれのcommitの親に相手の更新がない）では、後続の同期の後、共有先の先端に両方の版がある",
    "先の更新か後の更新が、通知なく消える。更新は履歴に残るため、受理した更新を失わない性質では検出されない",
)
UNSEEN_NOT_ADOPTED = Property(
    "見ていない変更を採用済みにしない",
    "2つの主体が同じ項目を互いの更新を見ずに変え、片方が採用なら、共有先の項目は採用済みにならない",
    "誰も読んでいない追記か添付が、処理済みに見える",
)
_NO_FALSE_SUCCESS = Property(
    "成立しなかった変更を成功と返さない",
    "自分の版が写しだけにある時、その操作は成功で終わらない",
    "採用や引き渡しが済んだと誤り、次の操作（公開、ブランチの削除）へ進む",
)


def _judge_content_conflict(repositories: Repositories, scenario: Scenario, run: Run, verdict: Verdict) -> None:
    changed = [
        update
        for update in scenario.updates
        if update.actor in run.commits and update.kind not in ("archive", "reopen") and update.first_seq is None
    ]
    tree = git_repository.git_output(repositories.remote, "ls-tree", "-r", "main")
    for first, second in itertools.combinations(changed, 2):
        if first.entry != second.entry or not (
            _unseen(repositories, run, first, second) and _unseen(repositories, run, second, first)
        ):
            continue
        verdict.content_conflict = True
        tip = git_repository.run_git(repositories.remote, "show", f"main:{entry_file(first.entry)}").stdout
        pair = f"{first.actor}と{second.actor}が項目{first.entry}を互いの更新を見ずに変えた"
        if merged := merged_contents((first, second)):
            if tip not in merged:
                verdict.violate(MERGED_BOTH, f"{pair}が、共有先の項目が両方を持たない: {tip!r}")
            continue
        for update in (first, second):
            if _blob_id(update.content) not in tree:
                verdict.violate(BOTH_COPIES, f"{pair}が、{update.actor}の版が共有先の先端に無い")
            replayed = git_repository.run_git(
                repositories.remote, "merge-base", "--is-ancestor", run.commits[update.actor], "main", check=False
            ).returncode
            lost = update.kind != "attach" and tip != update.content
            if replayed and lost and verdict.outcomes.get(update.actor) == "ok":
                verdict.violate(_NO_FALSE_SUCCESS, f"{pair}。{update.actor}の版は写しだけにあるが、成功で終わった")
        if "adopt" in (first.kind, second.kind) and "state: adopted" in tip:
            verdict.violate(UNSEEN_NOT_ADOPTED, f"{pair}が、共有先の項目が採用済みになった")


def _follow_up(repositories: Repositories, scenario: Scenario, unsynced: set[str], verdict: Verdict) -> None:
    for clone in sorted(unsynced):
        path = repositories.path(clone)
        if clone == scenario.worker_clone:
            if not background_sync.run(path):
                verdict.violate(_AT_NEXT_SYNC, f"{clone}の裏の同期が共有先へ到達しなかった")
            continue
        with wi_sync.repo_lock(path):
            try:
                wi_sync.push_pending_commits(path)
                wi_sync.pull(path)
            except Exception as error:  # noqa: BLE001  # 試験の判定。予期しない失敗も性質違反として記録する
                verdict.violate(_AT_NEXT_SYNC, f"{clone}の同期が{error!r}")
