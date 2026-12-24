"""処理中から戻ったまま次の一手がないAWIの警告が、2つの選定のコマンドで出ることを確かめる。  pyfltr: allow-comment"""

import datetime
import json
import pathlib
from collections.abc import Callable

import pytest
import yaml

from agent_toolkit import atk
from agent_toolkit._atk import lane_claims, lane_records
from agent_toolkit._atk.loop import cli, runner
from agent_toolkit._atk.wi import assignments, frontmatter, lease
from agent_toolkit._common import delegated_session, private_notes
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing import git_repository, wi_entry_files

_REPO = "github.com/test/selection"
_ASSIGNED, _URGENT, _NORMAL, _MERGE = [f"20261023-100000-{index:03d}.md" for index in range(1, 5)]
_NOTICE = "次の一手も待ちもない未割当WIがある: "

type Flagged = Callable[[], set[str]]


def _write(notes: pathlib.Path, name: str, **metadata: object) -> None:
    state = str(metadata.get("state", "inbox"))
    frontmatter = {"state": state, "type": "awi", "target_repo": _REPO, "target_branch": "main", **metadata}
    wi_entry_files.entry_path(notes, name, state=state).write_text(
        "---\n" + yaml.safe_dump(frontmatter) + "---\n\n# 対象\n", encoding="utf-8"
    )


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    repo = git_repository.init_repository(
        tmp_path / "repo", initial_branch="main", origin="https://github.com/test/selection.git", commit_message="基点"
    )
    git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git_repository.run_git(repo, "branch", "--set-upstream-to=origin/main", "main")
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", commit_message="キュー")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    branches = {"branches": ["main"], "default_branch": "main"}
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES",
        json.dumps({_REPO: {"path": str(repo), "edit": "allow", "process_loop": True, **branches}}),
    )
    _write(notes, _ASSIGNED, state="processing")
    _write(notes, _URGENT)
    _write(notes, _NORMAL)
    git_repository.commit_all(notes, "交代前のキュー")
    for module in (lane_records, assignments):
        monkeypatch.setattr(module, "list_resources", lambda: {"records": [], "errors": []})
    return notes


@pytest.fixture(name="flagged")
def _flagged(notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> Flagged:
    """単回の選定の候補を出し、警告に挙がったWIを返す。  pyfltr: allow-comment"""
    assert notes.is_dir()
    argv = ["wi", "list", "--state=processable", "--selection-candidates", "--jsonl", "--skip-pull"]

    def run() -> set[str]:
        return _warned(capsys, [*argv, f"--target-repo={tmp_path / 'repo'}"])

    return run


def _warned(capsys: pytest.CaptureFixture[str], argv: list[str]) -> set[str]:
    capsys.readouterr()
    with pytest.raises(SystemExit) as ended:
        atk.main(argv)
    captured = capsys.readouterr()
    assert ended.value.code == 0, captured.err
    assert _NOTICE not in captured.out
    lines = [line for line in captured.err.splitlines() if _NOTICE in line]
    assert len(lines) <= 1
    return set(lines[0].partition(_NOTICE)[2].split("、")) if lines else set()


def _atk(*argv: str) -> None:
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", *argv, f"--target-repo={_REPO}"])
    assert result.value.code == 0


def _text(notes: pathlib.Path, name: str) -> str:
    return wi_entry_files.entry_path(notes, name).read_text(encoding="utf-8")


def _rewrite(notes: pathlib.Path, name: str, **metadata: object) -> None:
    path = wi_entry_files.entry_path(notes, name)
    parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    path.write_text(frontmatter.serialize_frontmatter({**parsed[0], **metadata}, parsed[1]), encoding="utf-8")
    git_repository.commit_all(notes, "記録を足す")


def test_return_keeps_the_next_step_and_flags_only_missing_ones(
    notes: pathlib.Path, flagged: Flagged, capsys: pytest.CaptureFixture[str]
) -> None:
    _atk("start-processing", _URGENT, _NORMAL)
    capsys.readouterr()
    _atk("return-to-inbox", _URGENT)
    warned = capsys.readouterr().err
    assert _URGENT in warned
    assert "--next-step" in warned
    _atk("return-to-inbox", _NORMAL, "--next-step=案Aは不成立。次は案Bを試す")
    assert _NORMAL not in capsys.readouterr().err
    assert "next_step: 案Aは不成立。次は案Bを試す" in _text(notes, _NORMAL)
    assert flagged() == {_URGENT}

    _atk("start-processing", _URGENT)
    _atk("return-to-inbox", _URGENT, "--next-step=原因を切り分ける")
    assert flagged() == set()

    _atk("start-processing", _NORMAL)
    _atk("return-to-inbox", _NORMAL)
    assert "案Aは不成立。次は案Bを試す" in _text(notes, _NORMAL)
    assert flagged() == {_NORMAL}

    _atk("start-processing", _NORMAL)
    _atk("adopt", _NORMAL, "--note=済み")
    assert "next_step" not in _text(notes, _NORMAL)


@pytest.mark.parametrize(
    "metadata",
    [
        {"observation": {"resume": "observe"}},
        {"cooldown_until": "2999-01-01T00:00:00+00:00", "cooldown_reason": "回復時刻"},
        {"depends_on": [_ASSIGNED]},
        {"merge_branch": "proposal"},
    ],
    ids=["observation", "deadline", "dependency", "merge"],
)
@pytest.mark.parametrize("when", ["before", "after"])
def test_recorded_continuation_is_not_flagged(
    notes: pathlib.Path, flagged: Flagged, metadata: dict[str, object], when: str
) -> None:
    _write(notes, _MERGE, state="adopted")
    git_repository.commit_all(notes, "依存先")
    _atk("start-processing", _URGENT)
    if when == "before":
        _rewrite(notes, _URGENT, **metadata)
    _atk("return-to-inbox", _URGENT)
    if when == "after":
        assert flagged() == {_URGENT}
        _rewrite(notes, _URGENT, **metadata)
    assert flagged() == set()


@pytest.mark.parametrize(
    "metadata",
    [
        {"cooldown_until": "2000-01-01T00:00:00+00:00", "cooldown_reason": "回復時刻"},
        {"depends_on": [_MERGE]},
        {"next_step": "前の回の案"},
    ],
    ids=["deadline", "dependency", "next-step"],
)
def test_finished_wait_does_not_count_as_a_next_step(
    notes: pathlib.Path, flagged: Flagged, metadata: dict[str, object]
) -> None:
    _write(notes, _MERGE, state="adopted")
    _rewrite(notes, _URGENT, **metadata)
    _atk("start-processing", _URGENT)
    _atk("return-to-inbox", _URGENT)
    assert flagged() == {_URGENT}


def test_dependency_kept_at_the_return_is_not_flagged_after_it_ends(notes: pathlib.Path, flagged: Flagged) -> None:
    _atk("start-processing", _URGENT)
    _rewrite(notes, _URGENT, depends_on=[_ASSIGNED])
    _atk("return-to-inbox", _URGENT)
    _rewrite(notes, _ASSIGNED, state="adopted")
    assert flagged() == set()


def test_release_of_an_ended_owner_is_flagged_unless_it_waits(notes: pathlib.Path, flagged: Flagged) -> None:
    now = datetime.datetime(2026, 12, 5, tzinfo=datetime.UTC)
    process = ProcessIdentity(4242, 1000.0)
    owner = lease.Owner("a" * 32, lease.host_name(), lease.Kind.CONVERSATION, "ended", process, now)
    records: dict[str, dict[str, object]] = {_URGENT: {}, _NORMAL: {"depends_on": [_ASSIGNED]}}
    for name, metadata in records.items():
        _rewrite(notes, name, state="processing", owner=owner.to_frontmatter(), **metadata)
    observer = lease.Observer(lease.host_name(), frozenset(), lambda _session: "missing", alive=lambda _process: False)
    result = lease.reconcile(notes, now=now, observer=observer)
    assert result is not None and len(result.released) == 2
    assert flagged() == {_URGENT}


def test_reopened_finished_wi_is_not_a_return_from_processing(notes: pathlib.Path, flagged: Flagged) -> None:
    assert notes.is_dir()
    _atk("start-processing", _URGENT)
    _atk("adopt", _URGENT, "--note=済み")
    _atk("return-to-inbox", _URGENT, "--state=adopted")
    assert flagged() == set()


def test_unassigned_wi_is_flagged_only_after_its_delegate_took_over(
    notes: pathlib.Path,
    flagged: Flagged,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """担当が引き継ぐ前に割り当てをやめたWIは、試して戻したものに数えない。  pyfltr: allow-comment"""
    monkeypatch.setattr(private_notes, "default_private_notes", lambda *_args, **_kwargs: notes)
    for name in (*delegated_session.CURRENT_CONVERSATION_ENVS, delegated_session.OWNER_SESSION_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent")
    callers = frozenset({"parent"})
    assert lane_claims.claim([_URGENT, _NORMAL], callers).started == (_URGENT, _NORMAL)

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "worker")
    monkeypatch.setenv(delegated_session.OWNER_SESSION_ENV, "parent")
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "start-processing", _NORMAL, f"--target-repo={_REPO}"])
    assert result.value.code == 0
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent")
    monkeypatch.delenv(delegated_session.OWNER_SESSION_ENV)
    assert lane_claims.release([_URGENT, _NORMAL], callers) == [_URGENT, _NORMAL]

    assert flagged() == {_NORMAL}
    assert lane_claims.claim([_NORMAL], callers).started == (_NORMAL,)
    assert lane_claims.release([_NORMAL], callers) == [_NORMAL]
    assert flagged() == {_NORMAL}


def test_process_loop_candidates_warn_until_the_wi_is_assigned(
    notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "supervisor"
    directory.mkdir()
    (directory / "state.json").write_text(json.dumps({"orchestrator": "first", "supervisor_id": "sup"}), encoding="utf-8")
    monkeypatch.setattr(runner, "root", lambda: directory)
    monkeypatch.setattr(cli, "_own_session", lambda: "first")
    argv = ["wi", "process-loop", "candidates"]
    assert _warned(capsys, argv) == set()
    _atk("start-processing", _URGENT)
    _atk("return-to-inbox", _URGENT)
    assert _warned(capsys, argv) == {_URGENT}

    record = {"lane": "lane-01", "ready": True, "wis": [_URGENT], "base_branch": "main"}
    listed = {"records": [{"record_path": str(tmp_path / "lane-01.json"), "record": record}], "errors": []}
    for module in (lane_records, assignments):
        monkeypatch.setattr(module, "list_resources", lambda: listed)
    assert _warned(capsys, argv) == set()
