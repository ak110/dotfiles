"""private-notesのpushの送り直しを、他の主体の更新の位置・一時拒否の継続・残り時間の全組合せで確かめる有界の列挙。

製品の`git_sync.push_pending_commits`と`wi.sync.commit_guarded`へ、remoteを模したGitの応答と時計を与える。
列挙の範囲:

- remoteの応答は、pushの試行ごとに一時拒否を0〜5回続けた後に受理か認証の失敗で終わる12通りと、一時拒否が続く1通り。
  一時拒否の理由と色の装飾は試行ごとに入れ替える。
  上流が進んだ後の拒否は、標準のGitが返す`fetch first`と`failed to update ref`を試行ごとに入れ替える。
- 他の主体のpushは1回だけで、自分のremote操作（fetch・push）の0〜9番目の直前か、起きないかの11通り。
  上流の照合付きの経路（リースの照合など）では、その更新が対象のWIを取り直すか、別のファイルだけを変えるかの2通り。
- 排他ロックの残り時間は120・16・9・6秒の4通り。Gitの1回の起動は0.5秒とする。

範囲外: 他の主体の2回以上のpush、Gitの起動途中の割り込み、rebaseの競合、手元の未保存の変更。
これらは`git_sync_interleaving_test.py`と`git_sync_recovery_test.py`が扱う。
pyfltr: allow-comment
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import itertools
import pathlib
import subprocess

import pytest

from agent_toolkit._atk import git_sync
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._git import command

_RETRY_LIMIT = 3
_STEP_SECONDS = 0.5
_BUDGETS = (120.0, 16.0, 9.0, 6.0)
_TEMPORARY = (
    " ! [remote rejected] main -> main (incorrect old value provided)\n",
    " \x1b[31m! [remote rejected]\x1b[m main -> main (unable to migrate objects to permanent storage)\n",
)
_HISTORY = (
    " ! [rejected] main -> main (fetch first)\n",
    " ! [remote rejected] main -> main (failed to update ref)\n",
)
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
    peer_at: int | None
    peer_edits_wi: bool
    clock: float = 0.0
    remote_length: int = 1
    tracking: int = 1
    base: int = 1
    remote_operations: int = 0
    wi_edited: bool = False
    fetched_edit: bool = False
    accepted: bool = False
    rolled_back: bool = False
    failures: list[subprocess.CalledProcessError] = dataclasses.field(default_factory=list)
    pushes: int = 0

    def monotonic(self) -> float:
        return self.clock

    def sleep(self, seconds: float) -> None:
        self.clock += seconds

    def _remote_step(self) -> None:
        if self.remote_operations == self.peer_at:
            self.remote_length += 1
            self.wi_edited = self.wi_edited or self.peer_edits_wi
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
            self.fetched_edit = self.wi_edited
        elif args == ["merge-base", "--is-ancestor", "@{u}", "HEAD"]:
            if self.tracking != self.base:
                raise subprocess.CalledProcessError(1, ["git", *args])
        elif args == ["merge-base", "--is-ancestor", "HEAD", "@{u}"]:
            raise subprocess.CalledProcessError(1, ["git", *args])
        elif args[-2:] == ["rebase", "@{u}"]:
            self.base = self.tracking
        elif args[:2] == ["reset", "--keep"]:
            self.rolled_back = True
        else:
            raise AssertionError(f"模していないGitの操作: {args}")

    def _push(self) -> None:
        self._remote_step()
        attempt = self.pushes
        self.pushes += 1
        response = self.responses[min(attempt, len(self.responses) - 1)]
        if response == "temporary":
            stderr = _TEMPORARY[attempt % 2]
        elif response == "auth":
            stderr = _AUTH
        elif self.base != self.remote_length:
            stderr = _HISTORY[attempt % 2]
        else:
            self.remote_length += 1
            self.accepted = True
            return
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
    monkeypatch.setattr(git_sync, "has_remote", lambda _path: True)
    monkeypatch.setattr(git_sync, "assert_repo_lock_held", lambda _path: None)
    monkeypatch.setattr(git_sync, "ensure_not_rebasing", lambda _path: None)
    monkeypatch.setattr(git_sync, "is_rebase_in_progress", lambda _path, **_kwargs: False)
    monkeypatch.setattr(git_sync, "_report_sync_failure", lambda *_args: None)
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
            assert error is model.failures[0], "最初のpushとは別の失敗を送出した"
            return "failed", stderr.getvalue()
    return "succeeded", stderr.getvalue()


def _violations(model: _Model, budget: float, outcome: str, stderr: str, *, guarded: bool) -> list[str]:
    found = []
    if model.accepted and model.wi_edited:
        found.append("上流を照合せずに他の主体のWIの更新を上書きした")
    if model.pushes > 1 + _RETRY_LIMIT:
        found.append(f"追加のpushが上限{_RETRY_LIMIT}回を超えた")
    if model.clock > budget:
        found.append("排他ロックの保持期限を超えた")
    if (outcome == "succeeded") != model.accepted:
        found.append("成功の報告とremoteの受理が一致しない")
    if outcome == "failed" and stderr.count(model.failures[0].stderr) != 1:
        found.append("最初のpushの診断を1回だけ出していない")
    if outcome != "succeeded" and guarded and not model.rolled_back:
        found.append("失敗した照合付きの操作が手元の更新を戻していない")
    if outcome == "guard-rejected" and not model.wi_edited:
        found.append("WIが変わっていないのに照合の不一致で失敗した")
    gave_up = outcome == "failed" and model.failures[-1].stderr != _AUTH and model.pushes < 1 + _RETRY_LIMIT
    if gave_up and budget == _BUDGETS[0]:
        found.append("期限に余裕があるのに再送の機会を残して失敗した")
    return found


@pytest.mark.parametrize("guarded", [False, True], ids=["normal", "guarded"])
def test_push_retry_keeps_revision_cap_and_deadline_in_all_bounded_schedules(
    model_environment: None, monkeypatch: pytest.MonkeyPatch, guarded: bool
) -> None:
    del model_environment
    counterexamples: dict[str, str] = {}
    outcomes: dict[str, int] = {}
    cases = itertools.product(_response_schedules(), (None, *range(10)), (False, True) if guarded else (False,), _BUDGETS)
    total = 0
    for responses, peer_at, peer_edits_wi, budget in cases:
        total += 1
        model = _Model(responses, peer_at, peer_edits_wi)
        outcome, stderr = _run(model, budget, guarded=guarded, monkeypatch=monkeypatch)
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        for violation in _violations(model, budget, outcome, stderr, guarded=guarded):
            counterexamples.setdefault(
                violation, f"応答={responses} 他の主体={peer_at} WIを変更={peer_edits_wi} 残り={budget}秒 結果={outcome}"
            )

    assert not counterexamples, counterexamples
    assert total == (1144 if guarded else 572)
    assert all(outcomes.get(name) for name in ("succeeded", "failed")), outcomes
    assert not guarded or outcomes.get("guard-rejected"), outcomes
