import json
import pathlib
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config
from agent_toolkit._atk.wi import listing, readiness, snapshot
from agent_toolkit._testing import git_repository
from agent_toolkit.atk_test import _make_subprocess_fake, _setup_notes, _write_awi_file, _write_uwi_file


def test_current_progress_remains_available_without_initial_scope(tmp_path, monkeypatch):
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, commit_message="隔離したWIキュー")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    repository = config.ConfiguredRepository("github.com/example/foo", tmp_path, tmp_path / ".git")
    monkeypatch.setattr(config, "resolve_configured_repositories", lambda **_kwargs: (repository,))
    filename = "20261123-140000-001.md"
    _write_awi_file(notes, filename, source="implement")
    git_repository.commit_all(notes, "WIを確定")

    assert listing.progress_new_wis("no-initial-scope") is None
    progress = listing.progress_wi_snapshot("no-initial-scope", include_current=True)
    assert progress is not None and progress.new_wis is None
    assert progress.registered == (repository,)
    assert progress.repositories[0].readiness.ready == (filename,)
    assert snapshot.progress_sources("no-initial-scope") == {}


@pytest.mark.parametrize("configured", [False, True])
def test_list_snapshot_precedes_filters(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], configured: bool
) -> None:
    notes = _setup_notes(tmp_path)
    for state in ("inbox", "processing", "hold", "adopted", "rejected"):
        path = _write_awi_file(notes, f"{state}.md", source="human")
        path.write_text(path.read_text(encoding="utf-8").replace("state: inbox", f"state: {state}"), encoding="utf-8")
    _write_uwi_file(notes, "unanswered.md", answer="")
    _write_awi_file(notes, "20261110-123456-001.md")
    _write_awi_file(notes, "20261110-083456-001.md")
    _write_awi_file(notes, "other.md", target_repo="github.com/example/other")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    target = ["--configured-repos"] if configured else ["--target-repo=github.com/example/foo"]
    if configured:
        repository = config.ConfiguredRepository("github.com/example/foo", tmp_path, tmp_path / ".git")
        monkeypatch.setattr(config, "resolve_configured_repositories", lambda **_kwargs: (repository,))
    baseline = tmp_path / "baseline.json"
    with pytest.raises(SystemExit) as result:
        atk.main(
            [
                "wi",
                "list",
                "--skip-pull",
                "--count",
                "--state=inbox",
                "--type=awi",
                "--source=human",
                *target,
                "--snapshot-output",
                str(baseline),
            ],
            home=tmp_path,
        )
    assert result.value.code == 0
    assert capsys.readouterr().out == "1\n"
    saved = baseline.read_bytes()
    records = json.loads(saved)
    names = {item["filename"] for item in records}
    assert names == {
        "inbox.md",
        "processing.md",
        "hold.md",
        "adopted.md",
        "rejected.md",
        "unanswered.md",
        "20261110-123456-001.md",
        "20261110-083456-001.md",
    } | (set() if configured else {"other.md"})
    assert all(set(item) == {"target_repo", "filename"} for item in records)
    for path in notes.rglob("*.md"):
        text = path.read_text(encoding="utf-8")
        for state in ("processing", "hold", "adopted", "rejected"):
            text = text.replace(f"state: {state}", "state: inbox")
        path.write_text(text, encoding="utf-8")
    new_names = {"20261110-123456-002.md", "20261109-233456-001.md"}
    for name in new_names:
        _write_awi_file(notes, name, source="human")
    _write_uwi_file(notes, "new-uwi.md", answer="回答", source="human")
    _write_awi_file(notes, "new-agent.md", source="agent")
    for output in ("--jsonl", "--summary-only", "--count", "--no-jsonl"):
        with pytest.raises(SystemExit) as result:
            atk.main(
                [
                    "wi",
                    "list",
                    "--skip-pull",
                    output,
                    *target,
                    "--state=inbox",
                    "--type=awi",
                    "--source=human",
                    "--new-since",
                    str(baseline),
                ],
                home=tmp_path,
            )
        assert result.value.code == 0
        captured = capsys.readouterr()
        assert not captured.err
        if output == "--count":
            assert captured.out == "2\n"
        elif output == "--no-jsonl":
            assert all(name in captured.out for name in new_names)
            assert "adopted.md" not in captured.out
        else:
            assert {json.loads(line)["filename"] for line in captured.out.splitlines()} == new_names
        assert baseline.read_bytes() == saved


@pytest.mark.parametrize(
    "content",
    [
        None,
        "{",
        "{}",
        '[{"filename":"x.md"}]',
        '[{"target_repo":3,"filename":"x.md"}]',
        '[{"target_repo":"bad","filename":"x.md"}]',
        '[{"target_repo":"","filename":"../x.md"}]',
    ],
)
def test_list_rejects_invalid_baseline(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], content: str | None
) -> None:
    _setup_notes(tmp_path)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    baseline = tmp_path / "baseline.json"
    if content is not None:
        baseline.write_text(content, encoding="utf-8")
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "list", "--skip-pull", "--new-since", str(baseline)], home=tmp_path)
    assert result.value.code != 0
    captured = capsys.readouterr()
    assert "開始時集合" in captured.err and str(baseline) in captured.err
    assert not captured.out
    if content is not None:
        assert baseline.read_text(encoding="utf-8") == content
    else:
        assert not baseline.exists()


def test_list_snapshot_normalizes_repo_and_preserves_broken_entries(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    baseline = tmp_path / "baseline.json"
    command = ["wi", "list", "--skip-pull", "--target-repo=all", "--count"]
    with pytest.raises(SystemExit) as result:
        atk.main([*command, "--snapshot-output", str(baseline)], home=tmp_path)
    assert result.value.code == 0
    assert not json.loads(baseline.read_text(encoding="utf-8"))
    capsys.readouterr()
    item = _write_awi_file(notes, "url.md", target_repo="https://GitHub.com/Example/Foo.git")
    broken = _write_awi_file(notes, "broken.md")
    broken.write_text("---\n[broken\n", encoding="utf-8")
    with pytest.raises(SystemExit) as result:
        atk.main([*command, "--snapshot-output", str(baseline)], home=tmp_path)
    assert result.value.code == 0
    assert {tuple(sorted(record.items())) for record in json.loads(baseline.read_text(encoding="utf-8"))} == {
        (("filename", "url.md"), ("target_repo", "github.com/example/foo")),
        (("filename", "broken.md"), ("target_repo", "")),
    }
    capsys.readouterr()
    item.write_text(
        item.read_text(encoding="utf-8").replace("https://GitHub.com/Example/Foo.git", "github.com/example/foo"),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as result:
        atk.main([*command, "--new-since", str(baseline)], home=tmp_path)
    assert result.value.code == 0
    assert capsys.readouterr().out == "0\n"


@pytest.mark.parametrize("configured", [False, True])
def test_process_loop_baseline_finds_new_merge_work_item(tmp_path, monkeypatch, capsys, configured):
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes)
    repository = config.ConfiguredRepository("github.com/example/foo", tmp_path, tmp_path / ".git")
    monkeypatch.setattr(config, "resolve_configured_repositories", lambda **_kwargs: (repository,))
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", "snapshot-loop")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "snapshot-loop")
    before = "20261123-140000-001.md"
    new = "merge-lane.md"
    outside = "20261123-145959-002.md"
    _write_awi_file(notes, before, source="implement")
    target = "--configured-repos" if configured else "--target-repo=github.com/example/foo"
    baseline = tmp_path / "snapshot.json"
    with pytest.raises(SystemExit) as invocation:
        atk.main(
            ["wi", "list", "--skip-pull", "--count", target, "--snapshot-output", str(baseline)],
            home=tmp_path,
        )
    assert invocation.value.code == 0
    capsys.readouterr()
    original = baseline.read_bytes()
    path = _write_awi_file(notes, new, source="implement")
    path.write_text(
        path.read_text(encoding="utf-8").replace("state: inbox", "state: inbox\nmerge_branch: worktree-done"),
        encoding="utf-8",
    )
    _write_awi_file(notes, outside, target_repo="github.com/example/other", source="implement")
    cooling = _write_awi_file(notes, "20261123-145959-001.md")
    cooling.write_text(
        cooling.read_text(encoding="utf-8").replace(
            "state: inbox", 'state: processing\ncooldown_until: "2099-01-01T00:00:00+00:00"'
        ),
        encoding="utf-8",
    )

    git_repository.commit_all(notes, "WIを確定")
    later_baseline = tmp_path / "later-snapshot.json"
    with pytest.raises(SystemExit) as invocation:
        atk.main(["wi", "list", "--skip-pull", "--count", target, "--snapshot-output", str(later_baseline)], home=tmp_path)
    assert invocation.value.code == 0
    capsys.readouterr()
    expected = (listing.NewWorkItem(new, "implement", True),)
    assert listing.progress_new_wis("snapshot-loop") == expected
    current = listing.progress_wi_snapshot("snapshot-loop", include_current=True)
    assert current is not None and current.new_wis == expected
    assert cooling.name in current.unconfirmed["new_wi"][0]
    assert {entry[0].name for entry in current.repositories[0].candidates} == {before, new}
    assert baseline.read_bytes() == original
    assert later_baseline.read_bytes() == original
    (row,) = snapshot.progress_sources("snapshot-loop").values()
    registered_copy = pathlib.Path(row["path"])
    registered_copy.write_text("[]", encoding="utf-8")
    assert listing.progress_new_wis("snapshot-loop") is None

    sync_checks = []

    def check_sync(path):
        sync_checks.append(path)
        return False

    with monkeypatch.context() as patch:
        patch.setattr(listing, "has_remote", check_sync)
        progress = listing.progress_wi_snapshot("snapshot-loop", include_current=True)
    assert not sync_checks
    assert progress is not None and progress.new_wis is None
    assert progress.baseline_error == "開始時集合を読めない"
    assert {entry[0].name for entry in progress.repositories[0].candidates} == {before, new}
    assert registered_copy.read_text(encoding="utf-8") == "[]"
    assert baseline.read_bytes() == original
    with pytest.raises(SystemExit) as rejected:
        atk.main(
            ["wi", "list", "--skip-pull", "--count", target, "--snapshot-output", str(later_baseline)],
            home=tmp_path,
        )
    assert rejected.value.code != 0
    assert later_baseline.read_bytes() == original


def test_process_loop_progress_reads_new_merge_work_item_from_upstream(tmp_path, monkeypatch, capsys):
    notes = _setup_notes(tmp_path)
    server = git_repository.init_bare_repository(tmp_path / "origin.git")
    git_repository.init_repository(notes, initial_branch="main")
    before = "20261123-140000-001.md"
    _write_awi_file(notes, before, source="implement")
    observation = "20261123-140001-001.md"
    reopened = "20261123-140002-001.md"
    quoted = "20261123-140003-001.md"
    resume = "## 反映後の観測の再開記録\n\n- 再開区分: 反映後の観測だけが残る"
    for name, body in (
        (observation, resume),
        (reopened, f"{resume}\n\n## 反映後の観測の再開記録\n\n- 再開区分: 再実装へ戻す"),
        (quoted, f"```text\n{resume}\n```"),
    ):
        entry = _write_awi_file(notes, name, body=body, source="implement")
        entry.write_text(entry.read_text(encoding="utf-8").replace("state: inbox", "state: processing"), encoding="utf-8")
    git_repository.commit_all(notes, "begin")
    git_repository.run_git(notes, "remote", "add", "origin", str(server))
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    repository = config.ConfiguredRepository("github.com/example/foo", tmp_path, tmp_path / ".git")
    monkeypatch.setattr(config, "resolve_configured_repositories", lambda **_kwargs: (repository,))
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", "snapshot-remote")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "snapshot-remote")
    baseline = tmp_path / "snapshot.json"
    with pytest.raises(SystemExit) as invocation:
        atk.main(
            ["wi", "list", "--skip-pull", "--count", "--configured-repos", "--snapshot-output", str(baseline)],
            home=tmp_path,
        )
    assert invocation.value.code == 0
    capsys.readouterr()
    other_repo = config.ConfiguredRepository("github.com/example/bar", tmp_path, tmp_path / ".git", "main")
    monkeypatch.setattr(config, "resolve_configured_repositories", lambda **_kwargs: (repository, other_repo))
    other = tmp_path / "publisher"
    git_repository.run_git(tmp_path, "clone", "-b", "main", str(server), str(other))
    new = "20261123-145959-001.md"
    path = _write_awi_file(other, new, source="implement")
    text = path.read_text(encoding="utf-8").replace("state: inbox", "state: inbox\nmerge_branch: worktree-done")
    path.write_text(text, encoding="utf-8")
    git_repository.commit_all(other, "publish")
    git_repository.run_git(other, "push")
    assert not tuple(notes.rglob(new))
    before_sync = listing.progress_wi_snapshot("snapshot-remote")
    assert before_sync is not None and before_sync.new_wis == ()
    assert not tuple(notes.rglob(new))
    listing.status_snapshot(notes, repository.repo_id, pull=True)
    progress = listing.progress_wi_snapshot("snapshot-remote")
    assert progress is not None
    assert progress.new_wis == (listing.NewWorkItem(new, "implement", True),)
    assert progress.registered == (repository, other_repo)
    (hydrated,) = progress.repositories
    assert hydrated.repository == repository
    assert {entry[0].name for entry in hydrated.candidates} == {before, observation, reopened, quoted, new}
    assert listing.recorded_observation_wis(hydrated) == (observation,)


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("save_failed", [False, True])
def test_first_circuit_list_contract(tmp_path, monkeypatch, configured, explicit, save_failed):
    notes = _setup_notes(tmp_path)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    repo = "github.com/example/foo"
    repository = config.ConfiguredRepository(repo, tmp_path, tmp_path / ".git", "main")
    monkeypatch.setattr(config, "resolve_configured_repositories", lambda: (repository,))
    session = "first-list-contract"
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", session)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    expected = set()
    for branch, number in (("main", "001"), ("other", "002")):
        item = _write_awi_file(notes, f"20261124-085015-{number}.md")
        text = item.read_text(encoding="utf-8").replace("state: inbox", f"state: inbox\ntarget_branch: {branch}")
        item.write_text(text, encoding="utf-8")
        if not configured or branch == "main":
            expected.add((repo, item.name))
    output = tmp_path / "first.json"
    output.write_text("以前の出力", encoding="utf-8")
    args = ["--snapshot-output", str(output)] if explicit else []
    scope = "--configured-repos" if configured else f"--target-repo={repo}"

    def reject_write(*_args):
        raise OSError("テスト用の保存失敗")

    with monkeypatch.context() as first:
        if save_failed:
            first.setattr(snapshot, "atomic_write", reject_write)
        with pytest.raises(SystemExit) as result:
            atk.main(["wi", "list", "--skip-pull", "--count", "--status=processable", scope, *args], home=tmp_path)
    assert (result.value.code == 0) == (not explicit or not save_failed)
    if explicit and not save_failed:
        assert snapshot.read(output) == expected
    else:
        assert output.read_text(encoding="utf-8") == "以前の出力"
    assert bool(snapshot.progress_sources(session)) != save_failed


@pytest.mark.parametrize("phase", ["resolve", "open-lock", "acquire-lock", "claim"])
def test_failed_first_circuit_list_does_not_replace_the_initial_set(tmp_path, monkeypatch, phase):
    notes = _setup_notes(tmp_path)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    repo = "github.com/example/foo"
    repository = config.ConfiguredRepository(repo, tmp_path, tmp_path / ".git", "main")
    monkeypatch.setattr(config, "resolve_configured_repositories", lambda: (repository,))
    session = "first-list-failure"
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", session)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    _write_awi_file(notes, "20261124-085015-001.md", target_repo=repo)
    lock_name = "wi-circuit-start.lock"
    output = tmp_path / "baseline.json"
    args = ["wi", "list", "--skip-pull", "--count", "--configured-repos", "--snapshot-output", str(output)]

    def reject(*_args, **_kwargs):
        raise OSError("初回取得の隔離障害")

    with monkeypatch.context() as first:
        if phase == "open-lock":
            original_open = pathlib.Path.open

            def open_path(path, *args, **kwargs):
                if path.name == lock_name:
                    reject()
                return original_open(path, *args, **kwargs)

            first.setattr(pathlib.Path, "open", open_path)
        elif phase == "acquire-lock":
            original_acquire = snapshot.file_lock.acquire_lock

            def acquire(handle, **kwargs):
                if pathlib.Path(handle.name).name == lock_name:
                    reject()
                original_acquire(handle, **kwargs)

            first.setattr(snapshot.file_lock, "acquire_lock", acquire)
        elif phase == "claim":
            first.setattr(snapshot, "_claim_start", reject)
        else:
            first.setattr(snapshot.managed_temp, "resolve_session_temp", reject)
        with pytest.raises(SystemExit) as result:
            atk.main(args, home=tmp_path)
        assert result.value.code != 0

    _write_awi_file(notes, "20261124-085015-002.md", target_repo=repo)
    with pytest.raises(SystemExit) as result:
        atk.main(args, home=tmp_path)
    assert result.value.code != 0
    assert not output.exists()
    assert not snapshot.progress_sources(session)


def test_point_keeps_available_target_when_another_readiness_fails(tmp_path, monkeypatch):
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, initial_branch="main")
    name = "20261123-140000-001.md"
    _write_awi_file(notes, name, source="implement")
    git_repository.commit_all(notes, "WIを確定")
    good = config.ConfiguredRepository("github.com/example/foo", tmp_path, tmp_path / ".git")
    bad = config.ConfiguredRepository("github.com/example/bar", tmp_path, tmp_path / ".git")
    calculate = readiness.calculate_readiness
    syncs: list[pathlib.Path] = []

    def partial_readiness(private_notes, target, **kwargs):
        if target == bad.repo_id:
            raise OSError("隔離入力の対象だけを読めない")
        return calculate(private_notes, target, **kwargs)

    monkeypatch.setattr(readiness, "calculate_readiness", partial_readiness)
    monkeypatch.setattr(listing, "_sync_progress_notes", syncs.append)
    result = listing.progress_wi_snapshot("missing-baseline", include_current=True, registered=(good, bad), branch_settings={})
    assert result is not None and result.baseline_error == "開始時集合なし"
    assert not syncs
    available, unavailable = result.repositories
    assert available.readiness.ready == (name,) and available.problem is None
    assert unavailable.repository == bad and unavailable.problem == "OSError"


_CIRCUIT_LIST = """\
import pathlib
import sys
from agent_toolkit import atk
from agent_toolkit._atk import config
from agent_toolkit._atk.wi import snapshot
from agent_toolkit._common import file_lock

root, role, outcome, target = sys.argv[1:]
root = pathlib.Path(root)
config.resolve_configured_repositories = lambda **_: tuple(
    config.ConfiguredRepository(f"github.com/example/{name}", root / name, root / name / ".git", "main")
    for name in ("foo", "bar")
)
if role == "leader":
    atomic_write = snapshot.atomic_write
    def pause_before_source(path, data):
        if path.name == "source.json":
            print("leader-paused", file=sys.stderr, flush=True)
            sys.stdin.readline()
            if outcome == "write-failed":
                raise OSError("test publication error")
        atomic_write(path, data)
    snapshot.atomic_write = pause_before_source
else:
    acquire_lock = file_lock.acquire_lock
    def trace_wait(handle, **kwargs):
        if pathlib.Path(handle.name).name == "wi-circuit-start.lock":
            print("follower-awaits", file=sys.stderr, flush=True)
        return acquire_lock(handle, **kwargs)
    file_lock.acquire_lock = trace_wait
    read_start = snapshot._read_start
    def trace_publication(directory):
        source = read_start(directory)
        if source is None:
            print("follower-found-no-source", file=sys.stderr, flush=True)
        return source
    snapshot._read_start = trace_publication
atk.main(
    [
        "wi", "list", "--state=processable", "--selection-candidates", "--skip-pull",
        f"--target-repo={root / target}", "--target-branch=auto",
        "--snapshot-output", str(root / f"{role}.json"),
    ],
    home=root,
)
"""


@pytest.mark.parametrize("outcome", ["saved", "write-failed", "terminated"])
def test_parallel_target_lists_share_the_first_circuit_snapshot(tmp_path, monkeypatch, outcome):
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, initial_branch="main")
    monkeypatch.chdir(notes)
    session = "parallel-circuit"
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", session)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    for name in ("foo", "bar"):
        repository = tmp_path / name
        git_repository.init_repository(repository, initial_branch="main")
        git_repository.run_git(repository, "remote", "add", "origin", f"https://github.com/example/{name}.git")
    first = _write_awi_file(notes, "20261124-085015-001.md", target_repo="github.com/example/foo")
    second = _write_awi_file(notes, "20261124-085015-002.md", target_repo="github.com/example/bar")

    def start(role, target):
        return subprocess.Popen(
            [sys.executable, "-c", _CIRCUIT_LIST, str(tmp_path), role, outcome, target],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )

    def checkpoint(process, signals):
        assert process.stderr is not None
        for line in process.stderr:
            if line.strip() in signals:
                return line.strip()
        raise AssertionError("対象別取得が同期点へ到達する前に終了した")

    with ThreadPoolExecutor(max_workers=1) as monitor, start("leader", "foo") as leader:
        try:
            assert monitor.submit(checkpoint, leader, {"leader-paused"}).result(timeout=15) == "leader-paused"
            assert snapshot.progress_sources(session) == {}
            late = _write_awi_file(notes, "20261124-085015-003.md", target_repo="github.com/example/bar")
            with start("follower", "bar") as follower:
                try:
                    signal = monitor.submit(checkpoint, follower, {"follower-awaits", "follower-found-no-source"})
                    assert signal.result(timeout=15) == "follower-awaits"
                    if outcome == "terminated":
                        leader.kill()
                        leader_output, leader_error = leader.communicate(timeout=15)
                    else:
                        leader_output, leader_error = leader.communicate(input="finish\n", timeout=15)
                    follower_output, follower_error = follower.communicate(timeout=15)
                finally:
                    if follower.poll() is None:
                        follower.kill()
        finally:
            if leader.poll() is None:
                leader.kill()

    if outcome == "saved":
        assert leader.returncode == follower.returncode == 0, (leader_error, follower_error)
        assert {json.loads(line)["filename"] for line in leader_output.splitlines()} == {first.name}
        assert {json.loads(line)["filename"] for line in follower_output.splitlines()} == {second.name, late.name}
        expected = {("github.com/example/foo", first.name), ("github.com/example/bar", second.name)}
        assert snapshot.read(tmp_path / "leader.json") == expected
        assert snapshot.read(tmp_path / "follower.json") == expected
    else:
        assert leader.returncode != 0 and follower.returncode != 0
        assert "処理の開始時集合" in follower_error and "現在の一覧を開始時集合の代わりに使わない" in follower_error
        assert not (tmp_path / "follower.json").exists()
        assert snapshot.progress_sources(session) == {}
