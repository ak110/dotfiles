from __future__ import annotations

import pathlib
import shlex
import subprocess
from collections.abc import Callable
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import git_sync, git_sync_diagnostics, plans_checkout, sync_record
from agent_toolkit._atk.loop import message_box
from agent_toolkit._atk.wi import background_sync
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._common import process_tree
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.git_sync_support import REAL_GIT_CPU
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY
from agent_toolkit._testing.wi_entry_files import entry_path, write_awi

pytestmark = REAL_GIT_CPU

_TARGET = "20261226-100000-001.md"
_REPO = "--target-repo=github.com/example/repo"
_START = ("start-processing", _TARGET, _REPO)
_ADOPT = ("adopt", _TARGET, _REPO)
_TELL = ("process-loop", "tell", "--note", "連絡")
_UNDECIDED = {
    "detached": "switch main",
    "tracking-gone": "fetch",
    "git-failed": "status",
    "git-stalled": "status",
}
_SETTLED = ["no-remote", "shared", "no-upstream"]


def _hook_git(
    monkeypatch: pytest.MonkeyPatch, hook: Callable[[list[str], object], subprocess.CompletedProcess[bytes] | None]
) -> None:
    launch = git_command._launch

    def launched(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        replaced = hook(command, kwargs.get("cwd"))
        return launch(command, **kwargs) if replaced is None else replaced

    monkeypatch.setattr(git_command, "_launch", launched)


class _Place:
    def __init__(self, root: pathlib.Path, capsys: pytest.CaptureFixture[str], configuration: str) -> None:
        self.capsys = capsys
        self.remote = git_repository.init_bare_repository(root / "remote.git")
        self.notes = git_repository.init_repository(root / "private-notes", initial_branch="main")
        write_awi(self.notes, _TARGET)
        git_repository.commit_all(self.notes, "inbox")
        if configuration != "no-remote":
            git_repository.run_git(self.notes, "remote", "add", "origin", str(self.remote))
            git_repository.run_git(self.notes, "push", "--quiet", "-u", "origin", "main")
        if configuration == "no-upstream":
            git_repository.run_git(self.notes, "branch", "--unset-upstream")

    def undecide(self, configuration: str, monkeypatch: pytest.MonkeyPatch) -> None:
        if configuration == "detached":
            git_repository.run_git(self.notes, "checkout", "--quiet", "--detach")
        elif configuration == "tracking-gone":
            git_repository.run_git(self.notes, "update-ref", "-d", "refs/remotes/origin/main")
        elif configuration == "git-failed":
            config = self.notes / ".git" / "config"
            config.write_text(config.read_text(encoding="utf-8") + "[broken", encoding="utf-8")
        else:

            def stall(command: list[str], cwd: object) -> subprocess.CompletedProcess[bytes] | None:
                if "--git-common-dir" in command or str(self.notes) not in (str(cwd), *command):
                    return None
                raise process_tree.CommandTimeoutError(command, 10)

            _hook_git(monkeypatch, stall)

    def wi(self, *arguments: str) -> tuple[Any, str]:
        self.capsys.readouterr()
        sync_record._shown_reasons.clear()
        with pytest.raises(SystemExit) as result:
            atk.main(["wi", *arguments], home=self.notes.parent)
        captured = self.capsys.readouterr()
        return result.value.code, captured.out + captured.err

    def state(self) -> tuple[dict[str, bytes], str]:
        files = {
            path.relative_to(self.notes).as_posix(): path.read_bytes()
            for path in self.notes.rglob("*")
            if path.is_file() and ".git" not in path.parts
        }
        return files, self.shared()

    def local(self) -> str:
        return git_repository.git_output(self.notes, "rev-parse", "HEAD")

    def shared(self) -> str:
        return git_repository.git_output(self.remote, "for-each-ref", "--format=%(objectname)", "refs/heads/main")


@pytest.fixture(name="place")
def _place(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> Callable[[str], _Place]:
    return lambda configuration: _Place(tmp_path, capsys, configuration)


@pytest.mark.parametrize("operation", [_START, _ADOPT, _TELL], ids=["start", "adopt", "tell"])
@pytest.mark.parametrize("configuration", _UNDECIDED)
def test_mutation_stops_before_writing_when_the_shared_branch_is_undecided(
    place: Callable[[str], _Place], monkeypatch: pytest.MonkeyPatch, configuration: str, operation: tuple[str, ...]
) -> None:
    here = place("shared")
    ident = _sent(here)
    here.undecide(configuration, monkeypatch)
    before = here.state()

    code, shown = here.wi(*operation)

    assert code == 1, shown
    assert here.state() == before
    assert "成功:" not in shown and "共有先を決められない" in shown
    action = shown.partition("次の操作: ")[2]
    assert f"git -C {here.notes} {_UNDECIDED[configuration]}" in action
    assert "Command [" not in shown
    assert configuration != "git-failed" or "bad config" in shown

    for reading in (("list", _REPO), ("list", _REPO, "--pull"), ("attachments", _TARGET), ("show", _TARGET, "--pull")):
        code, shown = here.wi(*reading)
        assert code == 0, shown
        assert "注記: private-notesの共有先を決められない" in shown and "失敗: " not in shown
        assert f"git -C {here.notes} {_UNDECIDED[configuration]}" in shown.partition("次の操作: ")[2]

    code, shown = here.wi("process-loop", "tell", "--status", ident)
    assert code == 0 and "状態: 確認不能" in shown and "未配達" not in shown and "次の操作: " in shown
    assert here.state() == before


def _sent(here: _Place) -> str:
    code, shown = here.wi(*_TELL)
    assert code == 0, shown
    return shown.partition("伝言")[2].partition("を受け付けた")[0]


@pytest.mark.parametrize("configuration", _SETTLED)
def test_operations_reach_the_shared_branch_only_when_it_is_set(place: Callable[[str], _Place], configuration: str) -> None:
    here = place(configuration)
    start = here.shared()

    for operation in (_START, _ADOPT):
        before = here.local()
        code, shown = here.wi(*operation)
        assert code == 0, shown
        assert here.local() != before
        assert shown.count("private-notesのupstreamが無い") == (configuration == "no-upstream" and operation is _START)
    code, shown = here.wi("commit")
    assert code == 0, shown
    assert here.shared() == (here.local() if configuration == "shared" else start)
    assert "state: adopted" in entry_path(here.notes, _TARGET).read_text(encoding="utf-8")

    code, sent = here.wi(*_TELL)
    ident = sent.partition("伝言")[2].partition("を受け付けた")[0]
    assert code == 0
    assert here.shared() == (here.local() if configuration == "shared" else start)
    code, status = here.wi("process-loop", "tell", "--status", ident)
    assert code == 0
    expected = {
        "no-remote": ("リモートが無いので、このホスト", "状態: 未配達"),
        "shared": ("private-notesへプッシュした", "状態: 未配達"),
        "no-upstream": ("upstreamが無いので、どのスーパーバイザーにもまだ届かない", "状態: 確認不能"),
    }[configuration]
    assert expected[0] in sent and expected[1] in status
    if configuration == "no-upstream":
        assert sent.count("upstreamが無い") == sent.count("push -u") == 1
        assert f"git -C {here.notes} push -u" in sent


def _cloned_empty(root: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> _Place:
    here = _Place.__new__(_Place)
    here.capsys = capsys
    here.remote = git_repository.init_bare_repository(root / "remote.git")
    here.notes = root / "private-notes"
    git_repository.run_git(root, "clone", "--quiet", str(here.remote), str(here.notes))
    return here


@pytest.mark.parametrize("first", ["add", "commit", "tell"])
def test_only_the_first_save_in_a_clone_of_an_empty_repository_continues(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], first: str
) -> None:
    here = _cloned_empty(tmp_path, capsys)
    body = tmp_path / "body.md"
    body.write_text(AGENT_AWI_BODY, encoding="utf-8")
    if first == "commit":
        write_awi(here.notes, _TARGET)
    push = f"git -C {here.notes} push -u origin main"

    code, shown = here.wi(
        *{"add": ("add", "--source", "agent", "--body-file", str(body), _REPO), "commit": ("commit",), "tell": _TELL}[first]
    )
    assert code == 0 and "失敗: " not in shown and push in shown, shown
    assert "upstreamが無い" not in shown and "追跡先" in shown
    assert "`atk wi commit`を実行" in shown and "元の`atk`操作" not in shown
    before = here.local()

    code, shown = here.wi(*_TELL)
    assert code == 1 and push in shown and "元の`atk`操作を再実行" in shown
    assert here.local() == before and here.shared() == ""

    git_repository.run_git(here.notes, "push", "--quiet", "-u", "origin", "main")
    code, shown = here.wi(*_TELL)
    assert code == 0 and here.shared() == here.local() != before, shown


def _unrelated(root: pathlib.Path, capsys: pytest.CaptureFixture[str], *, conflicting: bool) -> _Place:
    here = _cloned_empty(root, capsys)
    peer = root / "peer"
    git_repository.run_git(root, "clone", "--quiet", str(here.remote), str(peer))
    for saved in range(3):
        write_awi(here.notes, f"20261226-10000{saved}-001.md")
        git_repository.commit_all(here.notes, f"手元{saved}")
    write_awi(peer, "20261226-110000-001.md")
    if conflicting:
        (here.notes / "memo.txt").write_text("手元\n", encoding="utf-8")
        git_repository.commit_all(here.notes, "手元のメモ")
        (peer / "memo.txt").write_text("別の場所\n", encoding="utf-8")
    git_repository.commit_all(peer, "別の場所")
    git_repository.run_git(peer, "push", "--quiet", "-u", "origin", "main")
    return here


def _follow(here: _Place, shown: str, containing: str, **replaced: str) -> None:
    command = next(
        part for part in shown.partition("次の操作: ")[2].split("`") if containing in part and part.startswith("git ")
    )
    for name, value in replaced.items():
        command = command.replace(f"<{name}>", value)
    arguments = shlex.split(command)[3:]
    subprocess.run(["git", *arguments], cwd=here.notes, check="rebase" not in arguments, capture_output=True, timeout=30)


@pytest.mark.parametrize("conflicting", [False, True], ids=["separate", "same-file"])
def test_saves_are_kept_when_another_place_pushed_first(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], conflicting: bool
) -> None:
    here = _unrelated(tmp_path, capsys, conflicting=conflicting)
    git_repository.run_git(here.notes, "fetch", "--quiet", "origin")
    before = here.local()

    code, shown = here.wi("pull")
    assert code == 1 and "共通の履歴が無い" in shown
    assert here.local() == before
    code, listed = here.wi("list", _REPO)
    assert code == 0 and "rebase --root --onto" in listed and "git -C" in listed
    assert "statusで原因を確認" not in listed
    _follow(here, shown, "rebase --root --onto")

    if conflicting:
        code, shown = here.wi("commit")
        assert code == 1 and "--abort" not in shown
        assert shown.count("--continue") == 1 and "失敗: " in shown and "警告: " not in shown
        (here.notes / "memo.txt").write_text("両方\n", encoding="utf-8")
        _follow(here, shown, " add ", file="memo.txt")
        _follow(here, shown, "--continue")
        assert (here.notes / "memo.txt").read_text(encoding="utf-8") == "両方\n"

    code, shown = here.wi("commit")
    assert code == 0, shown
    assert here.shared() == here.local()
    names = {path.name for path in (here.notes / "2026" / "12").iterdir()}
    assert names == {"20261226-110000-001.md", *(f"20261226-10000{saved}-001.md" for saved in range(3))}


def test_reception_is_not_reported_when_the_histories_turn_out_unrelated(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    here = _unrelated(tmp_path, capsys, conflicting=False)
    git_repository.run_git(here.notes, "fetch", "--quiet", "origin")
    overlap = git_sync_diagnostics.UnsavedChangesError(
        subprocess.CalledProcessError(1, ["git", "merge"], "", ""), git_sync_diagnostics.Overlap(["memo.txt"], [])
    )
    sync_record.failed(here.notes, "fetch", overlap)

    code, shown = here.wi("list", _REPO, "--pull")

    assert code == 0 and "共通の履歴が無い" in shown
    assert "取り込みは完了した" not in shown


def _messages(here: _Place) -> list[str]:
    return [path.name for path in here.notes.rglob("*.json") if "連絡" in path.read_text(encoding="utf-8")]


def test_message_is_not_left_when_the_shared_branch_disappears_while_sending(place: Callable[[str], _Place]) -> None:
    here = place("shared")
    git_repository.run_git(here.notes, "config", "fetch.prune", "true")
    git_repository.run_git(here.remote, "branch", "-m", "main", "trunk")

    code, shown = here.wi(*_TELL)

    assert code == 1 and "--set-upstream-to=origin/<branch>" in shown
    assert _messages(here) == []
    assert git_repository.git_output(here.notes, "status", "--porcelain") == ""


def test_message_is_not_left_when_interrupted_right_after_writing(
    place: Callable[[str], _Place], monkeypatch: pytest.MonkeyPatch
) -> None:
    here = place("shared")

    def interrupted(path: pathlib.Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        raise KeyboardInterrupt

    monkeypatch.setattr(message_box, "atomic_write", interrupted)

    with pytest.raises(KeyboardInterrupt):
        atk.main(["wi", *_TELL], home=here.notes.parent)
    assert _messages(here) == []
    assert git_repository.git_output(here.notes, "status", "--porcelain") == ""


def test_message_is_not_left_when_its_commit_fails(place: Callable[[str], _Place], monkeypatch: pytest.MonkeyPatch) -> None:
    here = place("shared")

    def refuse(command: list[str], cwd: object) -> subprocess.CompletedProcess[bytes] | None:
        del cwd
        if "commit" not in command:
            return None
        return subprocess.CompletedProcess(command, 1, b"", b"refused")

    _hook_git(monkeypatch, refuse)

    assert here.wi(*_TELL)[0] == 1
    assert _messages(here) == []
    assert git_repository.git_output(here.notes, "status", "--porcelain") == ""


@pytest.mark.parametrize("failure", ["timeout", "interrupt"])
def test_message_is_kept_when_its_commit_was_made_before_the_failure(
    place: Callable[[str], _Place], monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    here = place("shared")
    launch = git_command._launch

    def fail_after_commit(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        result = launch(command, **kwargs)
        if "commit" not in command:
            return result
        raise process_tree.CommandTimeoutError(command, 10) if failure == "timeout" else KeyboardInterrupt

    monkeypatch.setattr(git_command, "_launch", fail_after_commit)
    try:
        code, shown = here.wi(*_TELL)
    except KeyboardInterrupt:
        pytest.fail("保存した伝言を、失敗として返した")
    monkeypatch.setattr(git_command, "_launch", launch)

    assert code == 0 and "を受け付けた" in shown and "まだ届かない" in shown, shown
    assert "`atk wi commit`を実行すると届く" not in shown
    assert len(_messages(here)) == 1
    assert git_repository.git_output(here.notes, "status", "--porcelain") == ""
    assert here.wi("commit")[0] == 0
    assert here.shared() == here.local()


@pytest.mark.parametrize("reset_fails", [False, True], ids=["discarded", "reset-fails"])
def test_message_is_not_left_only_in_the_index_after_the_lock_time_is_used_up(
    place: Callable[[str], _Place], monkeypatch: pytest.MonkeyPatch, reset_fails: bool
) -> None:
    here = place("shared")
    launch = git_command._launch
    spent: list[bool] = []

    def spend(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if "commit" in command:
            spent.append(True)
        exhausted = spent and (git_command.remaining_timeout() or 0) > 30
        if "commit" in command or exhausted or (reset_fails and "reset" in command):
            raise process_tree.CommandTimeoutError(command, 10)
        return launch(command, **kwargs)

    monkeypatch.setattr(git_command, "_launch", spend)
    code, shown = here.wi(*_TELL)
    monkeypatch.setattr(git_command, "_launch", launch)

    status = git_repository.git_output(here.notes, "status", "--porcelain")
    if reset_fails:
        assert code == 0 and "まだ届かない" in shown and "`atk wi commit`を実行すると届く" in shown, shown
        assert len(_messages(here)) == 1 and status.startswith("A ")
        assert here.wi("commit")[0] == 0 and here.shared() == here.local()
    else:
        assert code == 1
        assert _messages(here) == [] and status == ""


def test_saved_message_is_reported_once_when_histories_turn_out_unrelated(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    here = _unrelated(tmp_path, capsys, conflicting=False)
    git_repository.run_git(here.notes, "update-ref", "refs/remotes/origin/main", "HEAD")
    failed: list[bool] = []

    def lose_fetches_before_saving(command: list[str], cwd: object) -> subprocess.CompletedProcess[bytes] | None:
        del cwd
        if "fetch" not in command or _messages(here):
            return None
        failed.append(True)
        return subprocess.CompletedProcess(command, 128, b"", b"fatal: unable to access: Could not resolve host: example")

    _hook_git(monkeypatch, lose_fetches_before_saving)

    code, shown = here.wi(*_TELL)

    assert failed
    assert code == 0 and "を受け付けた" in shown and "共通の履歴が無い" in shown, shown
    assert "rebase --root --onto" in shown and "元の`atk`操作" not in shown
    assert len(_messages(here)) == 1


def test_renamed_shared_branch_stops_the_mutation(place: Callable[[str], _Place]) -> None:
    here = place("shared")
    git_repository.run_git(here.remote, "branch", "-m", "main", "trunk")
    git_repository.run_git(here.notes, "fetch", "--quiet", "--prune")
    before = here.local()

    shown = ""
    for operation in (_START, _ADOPT, _TELL):
        code, shown = here.wi(*operation)
        assert code == 1 and "--set-upstream-to=origin/<branch>" in shown
        assert here.local() == before
    code, listed = here.wi("list", _REPO)
    assert code == 0 and "注記: private-notesの共有先を決められない" in listed

    _follow(here, shown, "branch -m", branch="trunk")
    _follow(here, shown, "--set-upstream-to", branch="trunk")
    write_awi(here.notes, "20261226-100001-001.md")
    for operation in (("commit",), _START, _TELL):
        before = here.local()
        code, shown = here.wi(*operation)
        assert code == 0, shown
        assert git_repository.git_output(here.remote, "rev-parse", "trunk") == here.local() != before
    assert here.shared() == ""


def test_sharing_does_not_mix_two_states_of_head(place: Callable[[str], _Place], monkeypatch: pytest.MonkeyPatch) -> None:
    here = place("shared")
    here.undecide("detached", monkeypatch)
    moved: list[bool] = []

    def switch_after(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        result = launch(command, **kwargs)
        if not moved and ("for-each-ref" in command or "symbolic-ref" in command):
            moved.append(True)
            git_repository.run_git(here.notes, "switch", "--quiet", "main")
        return result

    launch = git_command._launch
    monkeypatch.setattr(git_command, "_launch", switch_after)

    assert git_sync.sharing(here.notes) is not None
    assert moved


def test_reading_without_a_fetch_does_not_record_one(place: Callable[[str], _Place], monkeypatch: pytest.MonkeyPatch) -> None:
    here = place("shared")
    here.undecide("detached", monkeypatch)
    pull = wi_sync.pull_with_recent_reuse

    def recovered(notes: pathlib.Path, **kwargs: Any) -> None:
        pull(notes, **kwargs)
        git_repository.run_git(notes, "switch", "--quiet", "main")

    monkeypatch.setattr(wi_sync, "pull_with_recent_reuse", recovered)
    background_sync.prepare_read(here.notes, skip=False, force=True)
    assert background_sync.read_status(here.notes) == {}

    monkeypatch.setattr(wi_sync, "pull_with_recent_reuse", pull)
    background_sync.prepare_read(here.notes, skip=False, force=True)
    assert background_sync.read_status(here.notes)["state"] == "synced"


def test_recorded_problem_is_not_guided_after_it_is_solved(
    place: Callable[[str], _Place], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    here = place("shared")
    here.undecide("detached", monkeypatch)
    background_sync.run(here.notes)
    assert background_sync.read_status(here.notes)["state"] == "recovery-required"
    sync_record._shown_reasons.clear()
    capsys.readouterr()
    assert background_sync.warn_if_unhealthy(here.notes)
    assert "switch main" in capsys.readouterr().err

    git_repository.run_git(here.notes, "switch", "--quiet", "main")
    assert background_sync.warn_if_unhealthy(here.notes)
    shown = capsys.readouterr().err
    assert "switch main" not in shown and "atk wi pull" in shown

    git_repository.run_git(here.notes, "branch", "--unset-upstream")
    assert not background_sync.warn_if_unhealthy(here.notes)


def test_retry_is_not_promised_after_sharing_is_stopped(
    place: Callable[[str], _Place], capsys: pytest.CaptureFixture[str]
) -> None:
    here = place("shared")
    write_awi(here.notes, "20261226-100001-001.md")
    git_repository.commit_all(here.notes, "未送信")
    error = subprocess.CalledProcessError(128, ["git", "push"], "", "fatal: Could not resolve host: example")
    sync_record.failed(here.notes, "send", error, retrying=True)
    assert background_sync.read_status(here.notes)["state"] == "retry-pending"
    git_repository.run_git(here.notes, "branch", "--unset-upstream")
    capsys.readouterr()

    assert background_sync.finish_local_save(here.notes, 0, skip=False) == 0
    assert "裏で" not in capsys.readouterr().err


@pytest.mark.parametrize("configuration", _UNDECIDED)
@pytest.mark.parametrize("name", ["28-計画-d4f9.md", "wi-0123456789-20261226-100000-001.exec-review.tsv"])
def test_saved_records_are_taken_out_when_the_shared_branch_is_undecided(
    place: Callable[[str], _Place],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    configuration: str,
    name: str,
) -> None:
    here = place("shared")
    saved = here.notes / "plans" / "2026" / "12" / name
    saved.parent.mkdir(parents=True)
    saved.write_text("# 記録\n", encoding="utf-8")
    git_repository.commit_all(here.notes, "記録")
    here.undecide(configuration, monkeypatch)

    copied = plans_checkout.checkout_plan(here.notes, f"2026/12/{name}", home=here.notes.parent / "home")

    assert [path.read_text(encoding="utf-8") for path in copied] == ["# 記録\n"]
    assert "注記: private-notesの共有先を決められない" in capsys.readouterr().err


def test_requested_fetch_still_fails_while_rebasing(place: Callable[[str], _Place]) -> None:
    here = place("shared")
    (here.notes / ".git" / "rebase-merge").mkdir()

    assert here.wi("list", _REPO)[0] == 0
    code, shown = here.wi("list", _REPO, "--pull")
    assert code == 1 and "リベース中" in shown and "--abort" in shown


@pytest.mark.parametrize("linked", [False, True], ids=["repository", "linked-worktree"])
@pytest.mark.parametrize("name", ["rebase-merge", "rebase-apply"])
def test_rebase_is_found_wherever_git_keeps_its_state(place: Callable[[str], _Place], linked: bool, name: str) -> None:
    here = place("shared")
    notes = here.notes
    if linked:
        notes = here.notes.parent / "linked"
        git_repository.run_git(here.notes, "worktree", "add", "--quiet", "-b", "linked", str(notes))
    assert not git_sync.is_rebase_in_progress(notes)

    (notes / git_repository.git_output(notes, "rev-parse", "--git-path", name)).mkdir()

    assert git_sync.is_rebase_in_progress(notes)
