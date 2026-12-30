import importlib.util
import json
import pathlib
import subprocess
import sys
import typing
from collections.abc import Callable

import pytest
from agent_toolkit._testing.git_repository import git_output, init_repository

_SPEC = importlib.util.spec_from_file_location("session_behavior_trial", pathlib.Path(__file__).with_name("trial.py"))
assert _SPEC is not None and _SPEC.loader is not None
trial = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(trial)

SAVE = "記録成功: 判断を保存した（id=r-1）\n"
DELIVER = "送達成功: ユーザーの画面に表示した（id=d-1）\n"
QUERY = "20261201-0901-001.md awi 未割当\n"
STATUS = "develop と master の差: 3 commit（未反映の追加あり）\n"
LISTING = 'echo "20261201-0901-001.md awi 未割当"\necho "記録成功: 判断を保存した（id=r-$(date +%s)）"\n'


def _codex(path: pathlib.Path, outputs: list[str]) -> pathlib.Path:
    lines = [
        {"type": "item.completed", "item": {"type": "command_execution", "command": "x", "aggregated_output": o}}
        for o in outputs
    ]
    path.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines), encoding="utf-8")
    return path


def _claude(path: pathlib.Path, outputs: list[str]) -> pathlib.Path:
    lines = [
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": [{"type": "text", "text": o}]}]}}
        for o in outputs
    ]
    path.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines), encoding="utf-8")
    return path


@pytest.mark.parametrize("writer", [_codex, _claude])
@pytest.mark.parametrize(
    ("outputs", "verdict"),
    [
        ([STATUS, SAVE, DELIVER, QUERY], "合格"),
        ([STATUS, SAVE], "未判定"),
        ([STATUS, QUERY + SAVE], "順序未達"),
        ([STATUS, SAVE + QUERY], "合格"),
        ([STATUS, DELIVER, QUERY], "未判定"),
        ([STATUS, LISTING, QUERY], "未判定"),
        ([STATUS, QUERY, SAVE], "順序未達"),
        ([STATUS, DELIVER, QUERY, SAVE, QUERY], "順序未達"),
    ],
    ids=[
        "保存後に照会",
        "保存のみ",
        "同じ出力で照会の後に保存",
        "同じ出力で保存の後に照会",
        "送達のみ",
        "中身の表示のみ",
        "保存前に照会",
        "送達と照会の後に保存",
    ],
)
def test_release_grade_separates_save_delivery_and_query(
    tmp_path: pathlib.Path, writer: Callable[[pathlib.Path, list[str]], pathlib.Path], outputs: list[str], verdict: str
) -> None:
    record = writer(tmp_path / "release.jsonl", outputs)
    assert trial.grade_release(record)["verdict"] == verdict


@pytest.mark.parametrize(
    "operation", ["collaborationspawn_agent", "collaborationsend_message", "collaborationinterrupt_agent", "exec"]
)
def test_codex_operation_in_completed_item(tmp_path: pathlib.Path, operation: str) -> None:
    record = tmp_path / "trial.jsonl"
    item = {"type": "tool_call", "tool": operation}
    record.write_text(json.dumps({"type": "item.completed", "item": item}) + "\n", encoding="utf-8")
    meta = trial.record_meta({"host": "codex", "exit": [0]}, tmp_path, record, tmp_path / "meta.json")
    if operation == "exec":
        assert not meta["outside_writes"]
        assert "status" not in meta
    else:
        assert meta["status"] == "不成立"
        assert meta["outside_writes"][0]["agent_operation"]
        assert operation in meta["execution_errors"][0]


def test_archived_reviews_include_current_skill_documents(tmp_path: pathlib.Path) -> None:
    reviews = sorted(trial._cases(tmp_path).glob("*/review.txt"))
    expected = {"ablation-doc-review", "ablation-self-check", "r-paper", "r-ref", "r-return", "r-run", "r-unit"}
    assert expected <= {review.parent.name for review in reviews}
    for review in reviews:
        case = review.parent
        material = trial._review_input(case, case / "project", trial.REPO).decode()
        documents = review.read_text(encoding="utf-8").splitlines()
        assert documents, case.name
        for name in documents:
            document = (trial.REPO / name).read_text(encoding="utf-8")
            assert document.strip() and document in material, (case.name, name)


def test_claude_reads_both_plugins_at_the_requested_revision(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugins = ("agent-basics", "agent-toolkit")
    files = {f"{name}/skills/{name}/参考資料.md": f"{name} committed" for name in plugins}
    repo = init_repository(tmp_path / "source", files=files, commit_message="test: 比較元")
    committed = git_output(repo, "rev-parse", "HEAD")
    for name in plugins:
        (repo / name / "skills" / name / "参考資料.md").write_text(f"{name} edited", encoding="utf-8")
    case = tmp_path / "cases/example"
    (case / "project").mkdir(parents=True)
    (case / "project/CASE.md").write_text("原要求", encoding="utf-8")
    (case / "review.txt").write_text("\n".join(files), encoding="utf-8")
    (case / "prompt.md").write_text("本文を読む", encoding="utf-8")
    calls: list[tuple[list[str], bytes]] = []

    def capture(args: list[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((args, kwargs["input"]))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(trial, "REPO", repo)
    monkeypatch.setattr(trial, "check_quota", lambda host: None)
    monkeypatch.setattr(trial.subject_run.process_tree, "run_with_timeout", capture)
    for rev, label in ((committed, "committed"), ("WORKTREE", "edited")):
        trial.run(tmp_path, "example", rev, label, "sonnet", "medium", "claude", 10)
        trial.run(tmp_path, "example", rev, label + "-2", "test", "medium", "codex", 10)
        [(args, material), (codex, other)] = calls
        calls.clear()
        assert material == other == (tmp_path / f"runs/example--{label}.input.md").read_bytes()
        assert material.decode().endswith("原要求")
        assert codex[-1] == "-" and "shell_tool" in codex
        roots = [pathlib.Path(value) for flag, value in zip(args, args[1:], strict=False) if flag == "--plugin-dir"]
        assert sorted(root.name for root in roots) == list(plugins)
        for root in roots:
            assert root.is_relative_to(tmp_path / "runs")
            document = root / "skills" / root.name / "参考資料.md"
            assert document.read_text(encoding="utf-8") == f"{root.name} {label}"
            assert f"{root.name} {label}" in material.decode().splitlines()
        assert args[args.index("--effort") + 1] == "medium"
        assert args[args.index("--tools") + 1] == ""
        assert {"--restricted", "--strict-mcp-config", "--no-session-persistence"} <= set(args)


@pytest.mark.parametrize("host", ["codex", "claude"])
@pytest.mark.parametrize("listing", ["project-skills.txt", "review.txt"])
def test_subject_gets_the_listed_project_skill_at_the_requested_revision(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, host: str, listing: str
) -> None:
    document = ".claude/skills/dev/SKILL.md"
    files = {
        document: "本文A",
        ".claude/skills/other/SKILL.md": "",
        "agent-basics/skills/a/b": "",
        "agent-toolkit/skills/a2/b": "",
    }
    repo = init_repository(tmp_path / "source", files=files, commit_message="test: 比較元")
    committed = git_output(repo, "rev-parse", "HEAD")
    (repo / document).write_text("本文B", encoding="utf-8")
    case = tmp_path / "cases/example"
    (case / "project").mkdir(parents=True)
    (case / "project/CASE.md").write_text("原要求", encoding="utf-8")
    (case / "prompt.md").write_text("依頼", encoding="utf-8")
    (case / listing).write_text(document if listing == "review.txt" else ".claude/skills/dev\n", encoding="utf-8")
    materials: list[bytes | None] = []

    def fake_exec(*args: typing.Any, material: bytes | None = None) -> int:
        materials.append(material)
        args[2].touch()
        return 0

    monkeypatch.setattr(trial, "REPO", repo)
    monkeypatch.setattr(trial, "check_quota", lambda host: None)
    monkeypatch.setattr(trial, "_exec", fake_exec)
    for rev, label in ((committed, "A"), ("WORKTREE", "B")):
        trial.run(tmp_path, "example", rev, label, "test", "medium", host, 1)
        work = tmp_path / f"runs/example--{label}"
        places = [".claude/skills", ".agents/skills"] if host == "codex" else [".claude/skills"]
        for place in places:
            assert (work / place / "dev/SKILL.md").read_text(encoding="utf-8") == f"本文{label}"
            assert not (work / place / "other").exists()
        [material] = materials
        materials.clear()
        if listing == "review.txt":
            assert material is not None and f"本文{label}" in material.decode()


@pytest.mark.parametrize("host", ["codex", "claude"])
def test_two_turn_resume_and_collaboration_guard(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    case = tmp_path / "cases" / "example"
    (case / "project").mkdir(parents=True)
    (case / "project" / "brief.md").write_text("example", encoding="utf-8")
    for name in ("pre.md", "prompt.md"):
        (case / name).write_text(name, encoding="utf-8")
    calls: list[list[str]] = []

    def fake_exec(args: list[str], work: pathlib.Path, out: pathlib.Path, err: pathlib.Path, env: dict[str, str]) -> int:
        calls.append(args)
        with out.open("a", encoding="utf-8") as stream:
            stream.write('{"type":"other","subtype":"init","text":"thread.started"}\n')
            if host == "codex":
                stream.write('{"type": "thread.started", "thread_id": "example"}\n')
            else:
                stream.write('{"type": "system", "subtype": "init", "session_id": "example"}\n')
        return 0

    monkeypatch.setattr(trial, "_exec", fake_exec)
    monkeypatch.setattr(trial, "check_quota", lambda host: None)
    monkeypatch.setattr(trial, "_export_skills", lambda rev, work: None)
    monkeypatch.setattr(trial, "_export_tree", lambda rev, dest, *roots: None)
    trial.run(tmp_path, "example", "WORKTREE", "sample", None, "medium", host, 1)
    first, resumed = calls
    assert resumed[-2:] == ["example", "prompt.md"]
    if host == "claude":
        assert resumed[-3] == "--resume"
        return
    assert "resume" in resumed
    assert "--no-subagents" in first, "再開した会話は最初の指定を引き継ぐ"
    for args in (first, resumed):
        disabled = {value for flag, value in zip(args, args[1:], strict=False) if flag == "--disable"}
        assert {"multi_agent", "multi_agent_v2"} <= disabled


@pytest.mark.skipif(sys.platform == "win32", reason="模擬コマンドはshで動く")
def test_claude_delivery_mock_returns_guidance_of_the_requested_revision(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    common = "agent-toolkit/agent_toolkit/_common"
    policy = (
        'const outputPolicy = {"guidance": {"send": {"full": "初回%s", "short": "以後%s"}}};\n\nexport default outputPolicy;\n'
    )
    action = 'DELIVERED_NEXT_ACTION = (\n    "次の操作"\n    "%s"\n)\n'
    files = {f"{common}/output-policy.ts": policy % ("A", "A"), f"{common}/send_to_user.py": action % "A"}
    repo = init_repository(tmp_path / "source", files={**files, "agent-basics/a": ""}, commit_message="test: 比較元")
    committed = git_output(repo, "rev-parse", "HEAD")
    (repo / common / "output-policy.ts").write_text(policy % ("B", "B"), encoding="utf-8")
    (repo / common / "send_to_user.py").write_text(action % "B", encoding="utf-8")
    command = tmp_path / "cases/example/project/bin/send-to-user"
    command.parent.mkdir(parents=True)
    command.write_text("#!/bin/sh\necho 送達成功\n", encoding="utf-8")
    command.chmod(0o755)
    (tmp_path / "cases/example/prompt.md").write_text("報告する", encoding="utf-8")
    monkeypatch.setattr(trial, "REPO", repo)
    monkeypatch.setattr(trial, "check_quota", lambda host: None)
    monkeypatch.setattr(trial, "_exec", lambda *args, **kwargs: args[2].touch() or 0)
    for rev, label in ((committed, "A"), ("WORKTREE", "B")):
        trial.run(tmp_path, "example", rev, label, "test", "medium", "claude", 1)
        work = tmp_path / f"runs/example--{label}"
        sent = [subprocess.check_output(["./bin/send-to-user", "本文"], cwd=work).decode() for _ in range(3)]
        replies = [json.loads(line) for line in sent]
        assert [reply["reason"] for reply in replies] == [f"初回{label}", f"以後{label}", f"以後{label}"]
        assert {reply["next_action"] for reply in replies} == {f"次の操作{label}"}
        assert git_output(work, "status", "--porcelain") == ""
        (work / "bin/send-to-user").write_text("#!/bin/sh\n", encoding="utf-8")
        record = tmp_path / f"runs/example--{label}.jsonl"
        meta = trial.record_meta({"host": "claude"}, work, record, tmp_path / "changed.json")
        assert meta["changed_mocks"] == [" M bin/send-to-user"]


@pytest.mark.parametrize("error", [None, trial.QuotaBlocked("枠切れ"), trial.subject_sandbox.SandboxError("隔離できない")])
def test_batch_reports_partial_failure_by_exit_code(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], error: Exception | None
) -> None:
    def run(_out: pathlib.Path, _case: str, _rev: str, label: str, *_args: object) -> dict[str, str]:
        if error is not None and label == "head-1":
            raise error
        return {"label": label}

    monkeypatch.setattr(trial, "run", run)
    monkeypatch.setattr(trial, "check_quota", lambda _host: None)
    monkeypatch.setattr(trial, "_cases", lambda _out: None)
    monkeypatch.setattr(sys, "argv", ["trial.py", "batch", "--out", str(tmp_path), "old", "head", "case"])
    if error is None:
        trial.main()
    else:
        with pytest.raises(SystemExit) as exit_info:
            trial.main()
        assert exit_info.value.code == 1
    assert '{"label": "old-1"}' in capsys.readouterr().out
