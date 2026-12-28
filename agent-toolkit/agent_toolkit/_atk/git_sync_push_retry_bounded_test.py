from __future__ import annotations

import contextlib
import dataclasses
import io
import itertools
import pathlib
import subprocess
from collections.abc import Iterator

import pytest

from agent_toolkit._atk import git_sync, notes_merge, sync_record
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._git import command
from agent_toolkit._testing.git_sync_support import UPSTREAM

_RETRY_LIMIT = 3
_STEP_SECONDS = 0.5
_BUDGETS = (120.0, 16.0, 9.0, 6.0)
_LOCK_CONFLICT = " ! [remote rejected] main -> main (cannot lock ref 'refs/heads/main': is at {} but expected {})\n"
_PADDED = "     "
_REPLAYED = "replayed"
_TEMPORARY = (
    " ! [remote rejected] main -> main (incorrect old value provided)\n",
    " \x1b[31m! [remote rejected]\x1b[m main -> main (unable to migrate objects to permanent storage)\n",
    _LOCK_CONFLICT.format("1" * 40, "1" * 40),
    " ! [remote rejected] main -> main (reference already exists)\n",
)
_HISTORY = (
    " ! [rejected] main -> main (fetch first)\n",
    " ! [remote rejected] main -> main (failed to update ref)\n",
    _LOCK_CONFLICT.format("2" * 40, "1" * 40),
)

_PEERS = ("other", "wi", "head")
_SECOND_PEERS = ("other", "wi")
_AUTH = "git@example.invalid: Permission denied (publickey).\nfatal: Could not read from remote repository.\n"
_PATH = pathlib.Path("/model/private-notes")


def _response_schedules() -> list[tuple[str, ...]]:
    schedules: list[tuple[str, ...]] = [("temporary",) * 6]
    for count in range(6):
        schedules.extend(("temporary",) * count + (last,) for last in ("accept", "auth"))
    return schedules


@dataclasses.dataclass
class _Model:
    responses: tuple[str, ...]
    peer_events: dict[int, str]
    clock: float = 0.0
    remote_length: int = 1
    tracking: int = 1
    base: int = 1
    remote_operations: int = 0
    wi_edited: bool = False
    fetched_edit: bool = False
    accepted: bool = False
    remote_has_head: bool = False
    tracking_has_head: bool = False
    stale_rejected: bool = False
    pushes_after_delivery: int = 0
    rolled_back: bool = False
    failures: list[subprocess.CalledProcessError] = dataclasses.field(default_factory=list)
    pushes: int = 0
    integrations: int = 0

    def monotonic(self) -> float:
        return self.clock

    def sleep(self, seconds: float) -> None:
        self.clock += seconds

    def _remote_step(self) -> None:
        peer = self.peer_events.get(self.remote_operations)
        if peer is not None:
            if peer != "head":
                self.remote_length += 1
                self.wi_edited = self.wi_edited or peer == "wi"
            elif self.remote_length == self.base and not self.remote_has_head:
                self.remote_length += 1
                self.remote_has_head = True
        self.remote_operations += 1

    def run_git(self, args: list[str], cwd: pathlib.Path, *, forward_error_output: bool = True) -> None:
        del cwd, forward_error_output
        remaining = command.remaining_timeout()
        if remaining is not None and remaining < _STEP_SECONDS:
            self.clock += remaining
            raise subprocess.TimeoutExpired(["git", *args], remaining)
        self.clock += _STEP_SECONDS
        if args == ["push"]:
            self._push()
        elif args == ["fetch"]:
            self._remote_step()
            self.tracking = self.remote_length
            self.tracking_has_head = self.remote_has_head
            self.fetched_edit = self.wi_edited
        elif args == ["merge-base", "--is-ancestor", "@{u}", "HEAD"]:
            if self.tracking != self.base and not self.tracking_has_head:
                raise subprocess.CalledProcessError(1, ["git", *args])
        elif args == ["merge-base", "--is-ancestor", "HEAD", "@{u}"]:
            if not self.tracking_has_head:
                raise subprocess.CalledProcessError(1, ["git", *args])
        elif args == ["merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", "@{u}"]:
            if not self.tracking_has_head:
                raise subprocess.CalledProcessError(128, ["git", *args])
            self.base = self.tracking
        elif args[0] == "switch" and args[-1] == _REPLAYED:
            self.base = self.tracking
            self.integrations += 1
        elif args[:2] == ["reset", "--keep"]:
            self.rolled_back = True
        else:
            raise AssertionError(f"模していないGitの操作: {args}")

    def _push(self) -> None:
        self._remote_step()
        attempt = self.pushes
        self.pushes += 1
        response = self.responses[min(attempt, len(self.responses) - 1)]
        if self.remote_has_head:
            self.pushes_after_delivery += 1
            if self.stale_rejected:
                return
            self.stale_rejected = True
            stderr = _LOCK_CONFLICT.format("3" * 40, "1" * 40)
        elif response == "temporary":
            stderr = _TEMPORARY[attempt % len(_TEMPORARY)]
        elif response == "auth":
            stderr = _AUTH
        elif self.base != self.remote_length:
            stderr = _HISTORY[attempt % len(_HISTORY)]
        else:
            self.remote_length += 1
            self.accepted = True
            return
        if attempt % 2 == 0:
            stderr = stderr.replace("] ", "]" + _PADDED, 1)
        error = subprocess.CalledProcessError(1, ["git", "push"], stderr=stderr)
        self.failures.append(error)
        raise error

    def result(self, args: list[str], cwd: pathlib.Path) -> subprocess.CompletedProcess[str]:
        del cwd
        if args == ["rev-list", "--count", "@{u}..HEAD"]:
            return subprocess.CompletedProcess(args, 0, "1\n", "")
        if args[:3] == ["diff", "--quiet", "HEAD"]:
            return subprocess.CompletedProcess(args, 1, "", "")
        if args[:2] == ["status", "--porcelain"]:
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(f"模していないGitの照会: {args}")

    def verify_upstream(self) -> None:
        if self.fetched_edit:
            raise WebInputError("確認の後に他の更新で着手し直された", next_action="現在の状態を照会する")


@pytest.fixture(name="model_environment")
def _model_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_sync, "sharing", lambda _path: UPSTREAM)
    monkeypatch.setattr(git_sync, "assert_repo_lock_held", lambda _path: None)
    monkeypatch.setattr(git_sync, "ensure_not_rebasing", lambda _path: None)
    monkeypatch.setattr(git_sync, "_recover_matching_tree_divergence", lambda _path, **_kwargs: False)
    monkeypatch.setattr(notes_merge, "replay", lambda _path: notes_merge.Replayed(_REPLAYED))
    monkeypatch.setattr(git_sync, "_report_sync_failure", lambda *_args: None)
    for name in ("fetched", "sent", "failed"):
        monkeypatch.setattr(sync_record, name, lambda *_args, **_kwargs: None)
    monkeypatch.setattr(command, "output", lambda _args, _cwd: "before")

    def save(path, _message, _paths, *, skip_push, run_git, push_pending_fn):
        del run_git
        assert not skip_push
        return push_pending_fn(path)

    monkeypatch.setattr(git_sync, "commit_and_push", save)


def _run(model: _Model, budget: float, *, guarded: bool, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    monkeypatch.setattr(git_sync, "time", model, raising=False)
    monkeypatch.setattr(command, "time", model)
    monkeypatch.setattr(wi_sync, "run_git", model.run_git)
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr), command.timeout_scope(budget):
        try:
            if guarded:
                wi_sync.commit_guarded(_PATH, "採否", ["wi.md"], model.verify_upstream)
            else:
                git_sync.push_pending_commits(_PATH, run_git=model.run_git, result_runner=model.result)
        except WebInputError:
            return "guard-rejected", stderr.getvalue()
        except subprocess.CalledProcessError as error:
            assert error is model.failures[0], "最初のプッシュとは別の失敗を送出した"
            return "failed", stderr.getvalue()
    return "succeeded", stderr.getvalue()


def _violations(model: _Model, budget: float, outcome: str, stderr: str, *, guarded: bool) -> list[str]:
    found = []
    if model.accepted and model.wi_edited:
        found.append("上流を照合せずに他の主体のWIの更新を上書きした")
    if model.pushes_after_delivery > 1:
        found.append("リモートが手元のHEADを既に持つのに追加のプッシュをした")
    if model.pushes > 1 + _RETRY_LIMIT:
        found.append(f"追加のプッシュが上限{_RETRY_LIMIT}回を超えた")
    if model.clock > budget:
        found.append("排他ロックの保持期限を超えた")
    if outcome == "succeeded" and not (model.accepted or model.remote_has_head):
        found.append("リモートが手元のHEADを持たないのに成功を報告した")
    if outcome != "succeeded" and model.accepted:
        found.append("リモートが自分のプッシュを受理したのに失敗を報告した")
    refused = bool(model.failures) and model.failures[-1].stderr != _AUTH
    if outcome != "succeeded" and model.remote_has_head and refused and budget == _BUDGETS[0]:
        found.append("期限に余裕があり、拒否の後にリモートが手元のHEADを既に持つのに失敗した")
    if outcome == "failed" and stderr.count(model.failures[0].stderr) != 1:
        found.append("最初のプッシュの診断を1回だけ出していない")
    if outcome != "succeeded" and guarded and not model.rolled_back:
        found.append("失敗した照合付きの操作が手元の更新を戻していない")
    if outcome == "guard-rejected" and not model.wi_edited:
        found.append("WIが変わっていないのに照合の不一致で失敗した")
    gave_up = outcome == "failed" and model.failures[-1].stderr != _AUTH and model.pushes < 1 + _RETRY_LIMIT
    if gave_up and budget == _BUDGETS[0]:
        found.append("期限に余裕があるのに再送の機会を残して失敗した")
    return found


def _cases(guarded: bool) -> Iterator[tuple[tuple[str, ...], dict[int, str], float]]:
    """2回目の他の主体のプッシュは、1回目が対象のWIの外へコミットを足し、残り時間が120秒の時だけ置く。
    上流の前進のたびに取り込む性質は期限に余裕がある時に問われ、件数を試験の所要に収めるためである。
    pyfltr: allow-comment(判断の理由)
    """
    first_peers = _PEERS if guarded else ("other", "head")
    second_peers = _SECOND_PEERS if guarded else ("other",)
    singles: list[dict[int, str]] = [{}, *({at: peer} for at, peer in itertools.product(range(10), first_peers))]
    doubles = [
        {first_at: "other", second_at: second}
        for first_at in range(10)
        for second_at, second in itertools.product(range(first_at + 1, 10), second_peers)
    ]
    for responses in _response_schedules():
        for peer_events, budget in itertools.product(singles, _BUDGETS):
            yield responses, peer_events, budget
        for peer_events in doubles:
            yield responses, peer_events, _BUDGETS[0]


@pytest.mark.parametrize("guarded", [False, True], ids=["normal", "guarded"])
def test_push_retry_keeps_revision_cap_and_deadline_in_all_bounded_schedules(
    model_environment: None, monkeypatch: pytest.MonkeyPatch, guarded: bool
) -> None:
    del model_environment
    counterexamples: dict[str, str] = {}
    outcomes: dict[str, int] = {}
    cases = _cases(guarded)
    total = 0
    delivered = 0
    integrated_twice = 0
    for responses, peer_events, budget in cases:
        total += 1
        model = _Model(responses, peer_events)
        outcome, stderr = _run(model, budget, guarded=guarded, monkeypatch=monkeypatch)
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        delivered += model.stale_rejected
        integrated_twice += model.integrations >= 2 and outcome == "succeeded"
        for violation in _violations(model, budget, outcome, stderr, guarded=guarded):
            counterexamples.setdefault(
                violation, f"応答={responses} 他の主体（位置: 更新）={peer_events} 残り={budget}秒 結果={outcome}"
            )

    assert not counterexamples, counterexamples
    assert total == (13 * (31 * 4 + 90) if guarded else 13 * (21 * 4 + 45))
    assert delivered, "リモートが手元のHEADを既に持つ状態で拒否された順序が無い"
    assert integrated_twice, "上流の前進を2回取り込んで成功した順序が無い"
    assert all(outcomes.get(name) for name in ("succeeded", "failed")), outcomes
    assert not guarded or outcomes.get("guard-rejected"), outcomes
