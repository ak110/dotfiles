"""`atk lane create`が割り当てたWIに着手し、割り当てをやめたWIをinboxへ戻すことを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest
import yaml

from agent_toolkit import atk
from agent_toolkit._atk import config, config_repositories, lane, lane_claims, lane_records
from agent_toolkit._atk.wi import lease
from agent_toolkit._atk.wi.constants import OBSERVATION_ONLY_RESUME_LINE, OBSERVATION_RESUME_HEADING
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter
from agent_toolkit._atk.wi.mutations import transitions
from agent_toolkit._common import delegated_session, private_notes
from agent_toolkit._testing import git_repository, lane_support
from agent_toolkit._testing.lane_support import _invoke
from agent_toolkit._testing.wi_entry_files import entry_path, write_awi, write_uwi

pytestmark = [
    pytest.mark.usefixtures("own_process_tree"),
    pytest.mark.usefixtures("leaf_git_commands"),
    pytest.mark.cpu_limit(3.0, reason="実Gitのレーンと実際のWIファイルで、割り当てと着手の組を確かめる。"),
]

_LANE = "lane-20261207-100000-001"
_FIRST = "20261207-100000-001.md"
_SECOND = "20261207-100000-002.md"
_THIRD = "20261207-100000-003.md"
_QUESTION = "20261207-100000-009.md"
_ELSEWHERE = (
    "owner:\n  id: 0123456789abcdef0123456789abcdef\n  host: elsewhere\n  user: other\n  system: Linux\n"
    "  kind: delegate\n  session: other-session\n  acquired: '2026-12-07T00:00:00+00:00'\n"
)


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", commit_message="初期状態")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setattr(private_notes, "default_private_notes", lambda *_args, **_kwargs: notes)
    lane_support.allow_lanes(monkeypatch, 3)
    _converse(monkeypatch, "parent")
    return notes


@pytest.fixture(name="repo")
def _repo(tmp_path: pathlib.Path) -> pathlib.Path:
    return git_repository.init_repository(
        tmp_path / "repo", initial_branch="main", commit_message="初期状態", origin="https://github.com/example/repo.git"
    )


def _converse(monkeypatch: pytest.MonkeyPatch, session: str, owner: str | None = None) -> None:
    for name in (*delegated_session.CURRENT_CONVERSATION_ENVS, delegated_session.OWNER_SESSION_ENV, lane.SESSION_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    monkeypatch.setenv("CLAUDECODE", "1")
    if owner is not None:
        monkeypatch.setenv(delegated_session.OWNER_SESSION_ENV, owner)


def _start_elsewhere(notes: pathlib.Path, name: str) -> None:
    path = entry_path(notes, name)
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("state: inbox\n", f"state: processing\n{_ELSEWHERE}"), encoding="utf-8")


def _data(notes: pathlib.Path, name: str) -> dict[str, Any]:
    parsed = parse_frontmatter(entry_path(notes, name).read_text(encoding="utf-8"))
    assert parsed is not None
    return dict(parsed[0])


def _states(notes: pathlib.Path, *names: str) -> list[str]:
    return [_data(notes, name)["state"] for name in names]


def _last_subject(notes: pathlib.Path) -> str:
    return git_repository.git_output(notes, "log", "-1", "--format=%s")


def _create(capsys: pytest.CaptureFixture[str], repo: pathlib.Path, *wis: str, extra: tuple[str, ...] = ()) -> Any:
    arguments = [argument for name in wis for argument in ("--wi", name)]
    return _invoke(capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", _LANE, *arguments, *extra)


def _record_path(repo: pathlib.Path) -> pathlib.Path:
    return lane_records.record_path(lane_records.common(repo), "main", _LANE)


def _assigned(repo: pathlib.Path) -> list[str]:
    return json.loads(_record_path(repo).read_text(encoding="utf-8"))["wis"]


def test_create_starts_assigned_wis_and_drops_those_held_elsewhere(
    notes: pathlib.Path, repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    waiting, dependent = "20261207-100000-004.md", "20261207-100000-005.md"
    write_awi(notes, _FIRST)
    write_awi(notes, _SECOND)
    write_uwi(notes, _QUESTION)
    write_awi(notes, waiting, depends_on=(_QUESTION,))
    write_awi(notes, dependent, depends_on=(_FIRST,))
    git_repository.commit_all(notes, "WI")
    _start_elsewhere(notes, _SECOND)
    git_repository.commit_all(notes, "別の場所の着手")

    code, created, stderr = _create(capsys, repo, _FIRST, _SECOND, waiting, dependent)

    assert code == 0, stderr
    assert created["started_wis"] == [_FIRST, dependent]
    assert [row["wi"] for row in created["not_started_wis"]] == [waiting]
    assert [row["wi"] for row in created["dropped_wis"]] == [_SECOND]
    assert "elsewhere" in created["dropped_wis"][0]["reason"] and _SECOND in stderr
    assert _states(notes, _FIRST, dependent, waiting) == ["processing", "processing", "inbox"]
    assert _data(notes, _FIRST)["owner"]["session"] == "parent"
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "list", "--target-repo=github.com/example/repo", "--state=processing", "--jsonl", "--skip-pull"])
    assert result.value.code == 0
    listing = capsys.readouterr().out
    assert _FIRST in listing and dependent in listing and waiting not in listing
    assert _assigned(repo) == [_FIRST, waiting, dependent]


def test_create_leaves_nothing_when_every_wi_is_held_elsewhere(
    notes: pathlib.Path, repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_awi(notes, _FIRST)
    write_awi(notes, _SECOND)
    git_repository.commit_all(notes, "WI")
    _start_elsewhere(notes, _FIRST)
    git_repository.commit_all(notes, "別の場所の着手")

    code, _created, stderr = _create(capsys, repo, _FIRST)
    assert code == 2 and "別の会話か場所が処理中" in stderr
    assert not _record_path(repo).exists()

    code, _created, stderr = _create(capsys, repo, _SECOND)
    assert code == 0, stderr
    code, _created, stderr = _create(capsys, repo, _FIRST, _SECOND)
    assert code == 2 and _assigned(repo) == [_SECOND]


def test_selection_file_is_not_started_partially(
    tmp_path: pathlib.Path, notes: pathlib.Path, repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """選定原本の割り当ては書き換えられないため、外すWIがあれば何も着手せずに登録も残さない。  pyfltr: allow-comment"""
    write_awi(notes, _FIRST)
    write_awi(notes, _SECOND)
    git_repository.commit_all(notes, "WI")
    _start_elsewhere(notes, _SECOND)
    git_repository.commit_all(notes, "別の場所の着手")
    selected = tmp_path / "selection.yaml"
    document = {
        "選定": [{"WI": name, "レーン": _LANE, "鮮度": {}} for name in (_FIRST, _SECOND)],
        "レーン順序": [{"レーン": _LANE, "統合状態": "未統合"}],
    }
    selected.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    code, _created, stderr = _invoke(
        capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", _LANE, "--selection-file", str(selected)
    )
    assert code == 2 and "別の会話か場所が処理中" in stderr
    assert _states(notes, _FIRST) == ["inbox"] and not _record_path(repo).exists()


def test_prepare_failure_returns_wis_and_retry_starts_them(
    tmp_path: pathlib.Path, notes: pathlib.Path, repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_awi(notes, _FIRST)
    git_repository.commit_all(notes, "WI")
    commands = tmp_path / "commands.json"
    commands.write_text(json.dumps({"prepare": ["false"]}), encoding="utf-8")

    code, _created, _stderr = _create(capsys, repo, _FIRST, extra=("--commands-file", str(commands)))
    assert code == 2
    assert _states(notes, _FIRST) == ["inbox"] and _assigned(repo) == [_FIRST]
    assert _last_subject(notes) == "chore: unassign 1 entry"

    commands.write_text(json.dumps({"prepare": ["true"]}), encoding="utf-8")
    code, created, stderr = _create(capsys, repo, _FIRST, extra=("--commands-file", str(commands)))
    assert code == 0, stderr
    assert created["started_wis"] == [_FIRST] and _states(notes, _FIRST) == ["processing"]


def test_adding_narrowing_and_discarding_move_wis_with_the_allocation(
    notes: pathlib.Path, repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in (_FIRST, _SECOND, _THIRD):
        write_awi(notes, name)
    git_repository.commit_all(notes, "WI")
    code, _created, stderr = _create(capsys, repo, _FIRST, _SECOND)
    assert code == 0, stderr

    code, added, stderr = _create(capsys, repo, _FIRST, _SECOND, _THIRD)
    assert code == 0, stderr
    assert added["started_wis"] == [_THIRD]

    code, narrowed, stderr = _create(capsys, repo, _FIRST, _THIRD)
    assert code == 0, stderr
    assert narrowed["returned_wis"] == [_SECOND]
    assert _last_subject(notes) == "chore: unassign 1 entry"
    assert _states(notes, _FIRST, _SECOND, _THIRD) == ["processing", "inbox", "processing"]

    code, kept, _stderr = _invoke(capsys, "delete", "--lane", _LANE)
    assert code == 1 and "--discard" in kept["retained"][0]["reason"]
    code, deleted, stderr = _invoke(capsys, "delete", "--lane", _LANE, "--discard")
    assert code == 0, stderr
    assert deleted["returned_wis"] == [_FIRST, _THIRD]
    assert _last_subject(notes) == "chore: unassign 2 entries"
    assert _states(notes, _FIRST, _SECOND, _THIRD) == ["inbox", "inbox", "inbox"]


def test_delegate_takes_over_and_keeps_its_wis(
    notes: pathlib.Path, repo: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """担当は割り当てた会話の所有を引き継ぎ、割り当てた会話は引き継がれた後もWIを足せる。  pyfltr: allow-comment"""
    write_awi(notes, _FIRST)
    write_awi(notes, _SECOND)
    git_repository.commit_all(notes, "WI")
    code, _created, stderr = _create(capsys, repo, _FIRST)
    assert code == 0, stderr

    _converse(monkeypatch, "worker", owner="parent")
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "start-processing", _FIRST, "--target-repo=github.com/example/repo"])
    assert result.value.code == 0
    capsys.readouterr()
    taken = _data(notes, _FIRST)["owner"]
    assert taken["session"] == "worker"

    _converse(monkeypatch, "parent")
    code, added, stderr = _create(capsys, repo, _FIRST, _SECOND)
    assert code == 0, stderr
    assert added["started_wis"] == [_SECOND] and "dropped_wis" not in added
    assert _data(notes, _FIRST)["owner"] == taken

    code, narrowed, stderr = _create(capsys, repo, _SECOND)
    assert code == 0, stderr
    assert narrowed["returned_wis"] == [_FIRST]
    assert _last_subject(notes) == "chore: return 1 entry to inbox"


def test_wi_left_by_an_ended_delegate_is_assigned_and_operated(
    notes: pathlib.Path, repo: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """「再開」に出るWI（終わった担当の所有）は、所有のidを控えていないスーパーバイザーの会話からも割り当てて操作できる。

    pyfltr: allow-comment
    """
    write_awi(notes, _FIRST)
    git_repository.commit_all(notes, "WI")
    _converse(monkeypatch, "ended")
    monkeypatch.setenv(delegated_session.DELEGATED_SESSION_ENV, "1")
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "start-processing", _FIRST, "--target-repo=github.com/example/repo"])
    assert result.value.code == 0
    capsys.readouterr()
    assert _data(notes, _FIRST)["owner"]["kind"] == "delegate"

    monkeypatch.delenv(delegated_session.DELEGATED_SESSION_ENV)
    _converse(monkeypatch, "sup")
    monkeypatch.setattr(lease, "_supervisor_state", lambda: ("sup", True))
    monkeypatch.setattr(lease.session_launchers, "read_launcher", lambda _path: "sup")
    monkeypatch.setattr(lease, "_registry_state", lambda _session: "running")
    code, _created, stderr = _create(capsys, repo, _FIRST)
    assert code == 2 and "別の会話か場所が処理中" in stderr

    monkeypatch.setattr(lease, "_registry_state", lambda _session: "released")
    code, _created, stderr = _create(capsys, repo, _FIRST)
    assert code == 0, stderr
    assert _assigned(repo) == [_FIRST]

    _converse(monkeypatch, "worker", owner="sup")
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "start-processing", _FIRST, "--target-repo=github.com/example/repo"])
    assert result.value.code == 0, capsys.readouterr().err
    assert _data(notes, _FIRST)["owner"]["session"] == "worker"


def test_claim_replans_when_another_place_starts_between_reading_and_writing(
    notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_awi(notes, _FIRST)
    write_awi(notes, _SECOND)
    git_repository.commit_all(notes, "WI")
    transition = transitions.transition_entries
    calls: list[list[str]] = []

    def raced(*args: Any, **kwargs: Any) -> list[str]:
        calls.append(kwargs["filenames"])
        if len(calls) == 1:
            _start_elsewhere(notes, _SECOND)
            git_repository.commit_all(notes, "別の場所の着手")
        return transition(*args, **kwargs)

    monkeypatch.setattr(transitions, "transition_entries", raced)
    claims = lane_claims.claim([_FIRST, _SECOND], frozenset({"parent"}))

    assert calls == [[_FIRST, _SECOND], [_FIRST]]
    assert claims.started == (_FIRST,) and [name for name, _reason in claims.taken] == [_SECOND]
    assert set(lease.held("parent", notes)) == {_FIRST}


def test_claim_rechecks_wait_after_sync(notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_awi(notes, _FIRST)
    git_repository.commit_all(notes, "WI")
    transition = transitions.transition_entries

    def raced(*args: Any, **kwargs: Any) -> list[str]:
        write_uwi(notes, _QUESTION)
        write_awi(notes, _FIRST, depends_on=(_QUESTION,))
        git_repository.commit_all(notes, "回答待ち")
        return transition(*args, **kwargs)

    monkeypatch.setattr(transitions, "transition_entries", raced)
    claims = lane_claims.claim([_FIRST], frozenset({"parent"}))
    assert claims.not_started == ((_FIRST, "dependency-unmet-external"),)
    assert _states(notes, _FIRST) == ["inbox"]


def test_claim_refuses_wi_of_unregistered_branch(notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """未登録の系統を指すWIは、選定候補の表と同じ理由（branch-unregistered）で着手しない。  pyfltr: allow-comment"""
    path = write_awi(notes, _FIRST)
    path.write_text(path.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ntarget_branch: removed\n"))
    write_awi(notes, _SECOND)
    git_repository.commit_all(notes, "WI")
    settings = config_repositories.BranchSettings(branches=("main",), default_branch="main", merge_from={})
    monkeypatch.setattr(config, "repository_branch_settings", lambda: {"github.com/example/repo": settings})
    claims = lane_claims.claim([_FIRST, _SECOND], frozenset({"parent"}))
    assert claims.started == (_SECOND,)
    assert claims.not_started == ((_FIRST, "branch-unregistered"),)
    assert _states(notes, _FIRST, _SECOND) == ["inbox", "processing"]


def _group(notes: pathlib.Path, name: str, *, state: str, observing: bool = False) -> None:
    """同じmerge_branchの組のWIを置く。observingは反映後の観測だけを残す再開記録を足す。  pyfltr: allow-comment"""
    path = write_awi(notes, name, state=state)
    text = path.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\nmerge_branch: handoff/group\n", 1)
    if observing:
        text += f"\n## {OBSERVATION_RESUME_HEADING}\n\n{OBSERVATION_ONLY_RESUME_LINE}\n- 実装commit: {'a' * 40}\n"
    path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize("observing", [True, False])
def test_adding_wi_beside_group_member_handed_to_observation(
    notes: pathlib.Path, repo: pathlib.Path, capsys: pytest.CaptureFixture[str], observing: bool
) -> None:
    """観測担当へ移った延期adoptは組の不足と数えず、観測記録の無い残りは従来どおり拒否する。  pyfltr: allow-comment"""
    _group(notes, _FIRST, state="adopted")
    _group(notes, _SECOND, state="inbox", observing=observing)
    write_awi(notes, _THIRD)
    git_repository.commit_all(notes, "WI")
    _start_elsewhere(notes, _SECOND)
    git_repository.commit_all(notes, "観測担当の所有")

    code, created, stderr = _create(capsys, repo, _FIRST, _THIRD)

    if observing:
        assert code == 0, stderr
        assert created["started_wis"] == [_THIRD]
        assert _states(notes, _SECOND, _THIRD) == ["processing", "processing"]
    else:
        assert code == 2 and f"同じmerge_branchの未終了のWIが不足（handoff/group: {_SECOND}）" in stderr
        assert not _record_path(repo).exists()
