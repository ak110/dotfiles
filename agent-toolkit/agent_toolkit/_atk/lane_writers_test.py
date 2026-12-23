"""lane writersの契約を検証する。"""

from __future__ import annotations

import json
import pathlib
import sys

import pytest

from agent_toolkit._atk import lane_treatments
from agent_toolkit._common import session_registry
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import (
    _caller,
    _integration_args,
    _integration_setup,
    _role_document,
    _running,
)
from agent_toolkit._testing.lane_support import _create, _invoke, lane_wi

pytestmark = pytest.mark.usefixtures("own_process_tree")


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "書き込まない担当と呼出元の委譲元の連鎖は、--writer-"
        + "sessionなしでも統合を止めない。 実Gitの所有worktree"
        + "と保存状態でwriterの拒否/合意後再開を確認する。Linux同群"
        + "CPU最大0.581秒。"
    ),
)
@pytest.mark.parametrize("case", ["non-writer-role", "explore", "caller-self", "two-level", "codex-caller"])
def test_integrate_does_not_count_non_writers_or_caller_chain(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    _caller(monkeypatch)
    if case == "non-writer-role":
        _running("adder", repo, role="add-wi")
    elif case == "explore":
        _running("explorer", repo, kind="explore")
    elif case == "caller-self":
        _caller(monkeypatch, claude="lane-caller")
        _running("lane-caller", worktree)
    elif case == "two-level":
        _caller(monkeypatch, claude="caller")
        _running("caller", repo, role="exec", launcher="middle")
        _running("middle", worktree, role="exec", launcher="top")
        _running("top", repo)
    else:
        _caller(monkeypatch, codex="codex-caller")
        _running("codex-caller", worktree, role="exec", launcher="main")
        _running("main", repo)

    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, record["initial_head"]))

    assert code == 0 and result["phase"] == "finalized", stderr

    code, deleted, stderr = _invoke(capsys, "delete")
    assert ("lane-01" in deleted.get("removed", [])) is (case in {"non-writer-role", "explore"}), stderr


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "所有者・レーン担当・メインが別sessionでも、初回の全要素指定で"
        + "Git統合と最終化を完了する。 実Gitの所有worktreeと保存状"
        + "態でwriterの拒否/合意後再開を確認する。Linux同群CPU最大"
        + "0.581秒。"
    ),
)
def test_integrate_first_call_accepts_all_agreed_distinct_sessions(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature.txt").write_text("統合する成果", encoding="utf-8")
    head = git_repository.commit_all(worktree, "統合する成果")
    sessions = ["lane-test-session", "lane-writer", "integration-main"]
    assert len(set(sessions)) == 3
    _caller(monkeypatch)
    _running(sessions[0], worktree)
    _running(sessions[1], worktree, role="exec")
    _running(sessions[2], repo)
    assert all(session_registry.resolve(identity).state is session_registry.Resolution.RUNNING for identity in sessions)
    # 採否の操作の代わりに印を書く。  # pyfltr: allow-comment
    finalized = tmp_path / "finalized"
    finalize = [sys.executable, "-c", "import pathlib,sys; pathlib.Path(sys.argv[1]).write_text('finalized')", str(finalized)]
    monkeypatch.setattr(lane_treatments, "commands", lambda *_args: [finalize])
    writer_input = json.dumps(sessions)
    writers = [argument for identity in json.loads(writer_input) for argument in ("--writer-session", identity)]
    assert "integration" not in json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))

    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, head), "--session-id", sessions[0], *writers)

    assert code == 0, stderr
    assert result["phase"] == "finalized" and result["integrated_head"] == head
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    assert (repo / "feature.txt").read_text(encoding="utf-8") == "統合する成果"
    assert finalized.read_text(encoding="utf-8") == "finalized"
    persisted = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert "session_id" not in persisted
    assert persisted["integration"]["phase"] == "finalized" and persisted["treatments"] == {lane_wi(): "done"}


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "書き込む担当をレーンのworktreeから全件診断し、合意した担当を指定した"
        + "再実行で統合へ進む。 実Gitの所有worktreeと保存状態で"
        + "writerの拒否/合意後再開を確認する。Linux同群CPU最大0."
        + "581秒。"
    ),
)
@pytest.mark.parametrize("no_merge", [False, True])
def test_integrate_reports_all_unowned_writers_then_resumes_with_agreement(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], no_merge: bool
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    nested = repo / ".claude/worktrees/other"
    git_repository.run_git(repo, "worktree", "add", "-b", "other", str(nested))
    _caller(monkeypatch, claude="caller")
    _running("caller", worktree, role="exec", launcher="main")
    _running("main", repo)
    counted = {
        "exec-writer": worktree,
        "free-writer": worktree,
        "sibling": worktree,
        "mention": worktree,
    }
    _running("exec-writer", counted["exec-writer"], role="exec")
    _running("free-writer", counted["free-writer"])
    _running("sibling", counted["sibling"], role="exec", launcher="main")
    _running("mention", counted["mention"], prompt=f"次の文書を読んで比べよ: {_role_document('add-wi')}")
    _running("agreed", repo, role="exec")
    _running("finished", repo, role="exec", terminal=True)
    _running("elsewhere", nested, role="exec")
    _running("target-writer", repo, role="exec")

    outside = tmp_path / "managed-temp" / "reader"
    outside.mkdir(parents=True)
    _running("outside-reader", outside)
    args = (
        *_integration_args(record, repo, record["initial_head"]),
        "--writer-session",
        "agreed",
    )
    if no_merge:
        args = (*args, "--no-merge")
    target_head = git_repository.git_output(repo, "rev-parse", "HEAD")

    code, _result, stderr = _invoke(capsys, *args)

    assert code == 2
    assert f"現在の書込所有に含まれない担当が稼働中: {len(counted)}件" in stderr
    for session_id, cwd in counted.items():
        assert f"session_id={session_id}, label={session_id}-label" in stderr
        assert f"cwd={cwd}, 所属worktree={worktree}" in stderr
    assert f"役割文書={_role_document('exec')}" in stderr
    assert "--writer-sessionへ反復指定" in stderr
    assert "作業ディレクトリをレーンの作業ツリーの外にして起動し直してもよい" in stderr
    for excluded in ("caller", "main", "agreed", "finished", "elsewhere", "outside-reader", "target-writer"):
        assert f"session_id={excluded}," not in stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == target_head
    assert "integration" not in json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))

    agreed = [value for session_id in counted for value in ("--writer-session", session_id)]
    code, result, stderr = _invoke(capsys, *args, *agreed)

    assert code == 0 and result["phase"] == "finalized", stderr


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "解決できない担当登録は許可扱いにせず統合を拒否する。 実Gitの所有"
        + "worktreeと保存状態でwriterの拒否/合意後再開を確認する。"
        + "Linux同群CPU最大0.581秒。"
    ),
)
def test_integrate_rejects_unresolvable_registration(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    _caller(monkeypatch)
    directory = session_registry.registry_directory()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "broken.json").write_text("{", encoding="utf-8")

    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, record["initial_head"]))

    assert code == 2 and "担当登録を読めない" in stderr
    assert str((directory / "broken.json").resolve()) in stderr and "atk agents show broken" in stderr


@pytest.mark.cpu_limit(2.0, reason="旧い版が書いた統合の記録を、実Gitと採否の操作の失敗から2回で終える。")
def test_saved_commands_of_old_version_resume_with_the_confirmed_values(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """旧い記録のargvの参照を確定値へ置き換え、再開では再計算も、成功済みの操作の繰り返しもしない。  pyfltr: allow-comment"""
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo, state="processing")
    _caller(monkeypatch)
    worktree = pathlib.Path(record["worktree"])
    base = git_repository.git_output(repo, "rev-parse", "HEAD")
    head = git_repository.commit_all(worktree, "成果")
    git_repository.run_git(repo, "merge", "--ff-only", head)
    first, second, permit = (tmp_path / name for name in ("first", "second", "permit"))
    template = tmp_path / "record-template.md"
    template.write_text("記録: {{integrated_head_short}} {{completed_at}} {{lane_seconds}} {{other}}", encoding="utf-8")
    append = "import pathlib,sys;p=pathlib.Path(sys.argv[2]);p.open('a').write(pathlib.Path(sys.argv[1]).read_text())"
    gated = "import pathlib,sys;p=pathlib.Path;a=sys.argv;sys.exit(4) if not p(a[1]).exists() else p(a[2]).write_text(a[3])"
    commands = [
        [sys.executable, "-c", append, "{{expand-file:" + str(template) + "}}", str(first)],
        [sys.executable, "-c", gated, str(permit), str(second), "{{completed_at}} {{lane_seconds}}"],
    ]
    wi = lane_wi()
    path = pathlib.Path(record["record_path"])
    stored = json.loads(path.read_text(encoding="utf-8"))
    manifest = {"plans": [], "wis": [{"name": wi, "commands": commands}], "verification": []}
    identity = {"reviewed_head": head, "target": str(repo), "branch": "main", "no_merge": False, "manifest": manifest}
    heads = {"old_head": head, "new_head": head, "target_head": base, "verified_base": base, "integrated_head": head}
    stored["integration"] = {"phase": "git-integrated", "input": identity, "input_digest": "旧", "completed": [], **heads}
    path.write_text(json.dumps(stored), encoding="utf-8")
    args = _integration_args(record, repo, head)

    code, stopped, stderr = _invoke(capsys, *args)
    assert code == 2 and "終了4" in stderr and stopped["failed_step"] == f"wis:{wi}:1"
    stored = json.loads(path.read_text(encoding="utf-8"))
    values = stored["integration"]["finalization_values"]
    code, _, stderr = _invoke(capsys, *args, "--leave", wi)
    assert code == 2 and "統合後の操作の一部を済ませた" in stderr

    permit.touch()
    code, result, stderr = _invoke(capsys, *args)
    assert code == 0 and result["phase"] == "finalized", stderr
    assert result["finalization_values"] == values
    expected = f"{values['completed_at']} {values['lane_seconds']}"
    assert first.read_text(encoding="utf-8") == f"記録: {head[:7]} {expected} {{{{other}}}}"
    assert second.read_text(encoding="utf-8") == expected


def test_integrate_rejects_future_start_time_before_git(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    path = pathlib.Path(record["record_path"])
    stored = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**stored, "lane_started_at": "2999-01-01T00:00:00+09:00"}), encoding="utf-8")
    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, record["initial_head"]))
    assert code == 2 and "lane_started_atが現在時刻より後にある" in stderr and "起動時刻を時差付きISO 8601" in stderr
    assert "integration" not in json.loads(path.read_text(encoding="utf-8"))
