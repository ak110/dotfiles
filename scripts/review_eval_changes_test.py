import json
import pathlib
import subprocess
import sys

import pytest
import review_eval
import review_eval_changes
from agent_toolkit._common import atomic_file

_REPO = pathlib.Path(__file__).resolve().parent.parent


def test_bundled_changes_have_defects_and_controls() -> None:
    changes = review_eval_changes.load_changes(review_eval_changes.CHANGES_PATH)
    executed = [change for change in changes if change.role == review_eval_changes.EXEC_REVIEW]
    for group in review_eval_changes.GROUPS:
        members = [change for change in executed if change.group == group]
        assert sum(bool(change.defects) for change in members) == 10
        assert sum(not change.defects for change in members) == 5
    assert sum(len(change.defects) for change in changes if change.role == review_eval_changes.ORDER_REVIEW) == 3


def test_reviewer_input_does_not_tell_the_answer() -> None:
    for change in review_eval_changes.load_changes(review_eval_changes.CHANGES_PATH):
        prompt = review_eval_changes.review_prompt(change, _REPO)
        assert change.head in prompt
        assert change.id not in prompt
        assert not any(defect.text in prompt or defect.source in prompt for defect in change.defects)


@pytest.mark.parametrize(
    "broken",
    [
        {"defects": [{"text": "壊れる", "source": "abc123"}]},
        {"head": "abc123"},
        {"wis": {}},
        {"role": "order-review"},
        {"role": "unknown"},
        {"group": "unknown"},
    ],
)
def test_load_rejects_incomplete_change(tmp_path, broken) -> None:
    item = {"id": "x", "base": "0" * 40, "head": "1" * 40, "wis": {"20260101-000000-001.md": "2" * 40}}
    path = tmp_path / "cases.json"
    path.write_text(
        json.dumps({"changes": [item | {"defects": [{"text": "壊れる", "source": "3" * 40}]} | broken]}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="x: "):
        review_eval_changes.load_changes(path)


def test_later_commits_are_not_in_the_copy_given_to_the_reviewer(tmp_path) -> None:
    def git(repo: pathlib.Path, *args: str) -> str:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "core.hooksPath=/dev/null")
        return subprocess.run(["git", "-C", str(repo), *identity, *args], capture_output=True, text=True, check=True).stdout

    source, notes, norms = tmp_path / "source", tmp_path / "notes", tmp_path / "norms"
    for repo in (source, notes):
        repo.mkdir()
        git(repo, "init", "-q")
    (notes / "2026/01").mkdir(parents=True)
    (notes / "2026/01/20260101-000000-001.md").write_text("要求\n", encoding="utf-8")
    git(notes, "add", "-A")
    git(notes, "commit", "-qm", "wi")
    oids = []
    for text in ("base", "change", "fix"):
        (source / "code.py").write_text(text, encoding="utf-8")
        git(source, "add", "-A")
        git(source, "commit", "-qm", text)
        oids.append(git(source, "rev-parse", "HEAD").strip())
    for part in ("agent-toolkit", "agent-basics"):
        (norms / part / "skills/x").mkdir(parents=True)
        (norms / part / "skills/x/SKILL.md").write_text("手順", encoding="utf-8")
        (norms / part / "skills/x/code.py").write_text("直した後のコード", encoding="utf-8")
    wis = {"20260101-000000-001.md": git(notes, "rev-parse", "HEAD").strip()}
    change = review_eval_changes.Change("x", oids[0], oids[1], wis=wis)
    out = tmp_path / "out"
    out.mkdir()
    review_eval_changes._prepare(change, review_eval_changes.Reviewer("m", "medium", norms, notes, "m"), source, out)
    assert (out / "repo/code.py").read_text(encoding="utf-8") == "change"
    assert (
        subprocess.run(["git", "-C", str(out / "repo"), "cat-file", "-e", oids[2]], capture_output=True, check=False).returncode
        != 0
    )
    assert str(source) not in (out / "repo/.git/config").read_text(encoding="utf-8")
    assert (out / "wi/20260101-000000-001.md").read_text(encoding="utf-8") == "要求\n"
    assert not list((out / "norms").rglob("*.py"))


def test_summary_counts_found_and_control_findings() -> None:
    results = [
        {"case": "a", "findings": 3, "usd": 1.0, "found": 0, "defects": 1, "severe": True},
        {"case": "b", "findings": 2, "usd": 1.5, "found": 1, "defects": 2, "severe": False},
        {"case": "c", "findings": 1, "usd": 0.5},
    ]
    assert review_eval_changes.summarize(results) == {
        "found": 1,
        "defects": 3,
        "missed": ["a", "b"],
        "severe_missed": ["a"],
        "control_findings": 1,
        "controls": 1,
        "usd": 3.0,
    }


def _agy_events(status: str) -> list[dict]:
    usage = {"input_tokens": 200_000, "cache_read_tokens": 2_000_000, "output_tokens": 20_000, "thinking_tokens": 9_000}
    return [
        {"event": "step_update", "step_update": {"usage": {"input_tokens": 1}}},
        {"event": "result", "result": {"status": status, "structured_output": {"findings": [], "report": ""}, "usage": usage}},
    ]


def test_agy_findings_and_cost_come_from_the_final_event(tmp_path, monkeypatch) -> None:
    commands = []

    def isolated(_directory, _name, command):
        commands.append(command)
        return _agy_events("SUCCESS"), ""

    monkeypatch.setattr(review_eval_changes, "_isolated", isolated)
    reviewer = review_eval_changes.Reviewer("agy:gemini-4-hydrogen", "medium", _REPO, tmp_path, "m")
    final = review_eval_changes._agy(tmp_path, "依頼", reviewer)
    assert final["structured_output"] == {"findings": [], "report": ""}
    assert final["total_cost_usd"] == pytest.approx(0.2 * 1.5 + 2 * 0.075 + 0.02 * 7.5)
    assert commands[0][commands[0].index("--model") + 1] == "gemini-4-hydrogen"
    assert "--no-server" in commands[0]


def test_judge_conditions_do_not_follow_the_reviewer(tmp_path, monkeypatch) -> None:
    used = {}

    def isolated(_directory: pathlib.Path, name: str, command: list[str]) -> tuple[list[dict], str]:
        used[name] = [command[command.index(option) + 1] for option in ("--model", "--effort")]
        return [{"type": "result", "structured_output": {}}], ""

    monkeypatch.setattr(review_eval_changes, "_isolated", isolated)
    reviewer = review_eval_changes.Reviewer("opus", "high", _REPO, tmp_path, "sonnet")
    for name in ("review", "judge-1"):
        review_eval_changes._claude(tmp_path, name, "依頼", {}, reviewer, tools="")
    assert used == {"review": ["opus", "high"], "judge-1": ["sonnet", "medium"]}


def test_agy_failure_is_not_counted_as_a_review_without_findings(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(review_eval_changes, "_isolated", lambda *_: (_agy_events("ERROR"), ""))
    reviewer = review_eval_changes.Reviewer("agy:gemini-4-hydrogen", "medium", _REPO, tmp_path, "m")
    with pytest.raises(RuntimeError, match="ERROR"):
        review_eval_changes._agy(tmp_path, "依頼", reviewer)


@pytest.mark.skipif(sys.platform != "linux", reason="隔離はLinuxの名前空間を使う")
def test_claude_isolation_without_subdirectories(tmp_path) -> None:
    if subprocess.run(["unshare", "-Urm", "true"], capture_output=True, check=False).returncode:
        pytest.skip("ユーザーの名前空間を作れない")
    home, case = tmp_path / "home", tmp_path / "case"
    (home / ".claude").mkdir(parents=True)
    (case / "repo").mkdir(parents=True)
    program = tmp_path / "claude"
    program.write_text('#!/bin/sh\ntest -d "$1/.claude" && echo started\n', encoding="utf-8")
    program.chmod(0o755)
    result = subprocess.run(
        ["unshare", "-Urm", "bash", "-c", review_eval_changes._ISOLATE, "isolate", str(home), str(case)]
        + [str(program), "/bin/true", "claude", str(home)],
        env={"PATH": f"{home}/bin:/usr/bin:/bin"},
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == b"started\n"


@pytest.mark.skipif(sys.platform != "linux", reason="隔離はLinuxの名前空間を使う")
def test_agy_isolation_hides_home_and_protects_the_login(tmp_path) -> None:
    if subprocess.run(["unshare", "-Urm", "true"], capture_output=True, check=False).returncode:
        pytest.skip("ユーザーの名前空間を作れない")
    home, case = tmp_path / "home", tmp_path / "case"
    state = home / ".gemini/antigravity-cli"
    state.mkdir(parents=True)
    (state / "antigravity-oauth-token").write_text("login", encoding="utf-8")
    (state / "history.jsonl").write_text("過去の会話", encoding="utf-8")
    (home / "private-notes").mkdir()
    (case / "repo").mkdir(parents=True)
    program = tmp_path / "agy"
    program.write_text(
        '#!/bin/sh\nls -A "$1" "$1/.gemini/antigravity-cli"\n'
        'cat "$1/.gemini/antigravity-cli/antigravity-oauth-token"\n'
        'echo changed > "$1/.gemini/antigravity-cli/antigravity-oauth-token"\ntrue\n',
        encoding="utf-8",
    )
    program.chmod(0o755)
    result = subprocess.run(
        ["unshare", "-Urm", "bash", "-c", review_eval_changes._ISOLATE, "isolate", str(home), str(case)]
        + [str(program), "/bin/true", "agy", str(home)],
        env={"PATH": f"{home}/bin:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "login" in result.stdout
    assert "private-notes" not in result.stdout
    assert "history.jsonl" not in result.stdout
    assert (state / "antigravity-oauth-token").read_text(encoding="utf-8") == "login"


@pytest.mark.parametrize("count", [0, 1])
def test_detection_requires_an_existing_finding(tmp_path, monkeypatch, count) -> None:
    defects = (review_eval_changes.Defect("甲", "a"), review_eval_changes.Defect("乙", "b"))
    change = review_eval_changes.Change("example", "0" * 40, "1" * 40, defects=defects)
    reviewer = review_eval_changes.Reviewer("m", "medium", _REPO, tmp_path, "m")
    judges = []

    def isolated(_directory, name, _command):
        if name == "review":
            output = {"findings": [{"location": "x", "issue": "乙", "additional_improvement": False}] * count}
        else:
            judges.append(name)
            output = {"same": [0, 2] if name == "judge-1" else [1, 2], "reason": "判定"}
        return [{"type": "result", "structured_output": output, "total_cost_usd": 1.0}], ""

    monkeypatch.setattr(review_eval_changes, "_prepare", lambda *args: (args[-1] / "repo").mkdir())
    monkeypatch.setattr(review_eval_changes, "_isolated", isolated)
    result = review_eval_changes.evaluate(change, reviewer, _REPO, tmp_path)
    assert len(judges) == 2 * count
    assert result["same"] == [[], [1] if count else []]
    assert (result["found"], result["defects"]) == (count, 2)
    path = tmp_path / change.id / "result.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved.update(same=[[2], [1]], found=2)
    path.write_text(json.dumps(saved), encoding="utf-8")
    assert review_eval_changes.evaluate(change, reviewer, _REPO, tmp_path) == result


@pytest.mark.parametrize("failure", ["APIの失敗", "保存中断"])
def test_failed_case_keeps_other_results_and_is_the_only_one_repeated(tmp_path, monkeypatch, capsys, failure) -> None:
    changes = [review_eval_changes.Change(name, "0" * 40, "1" * 40) for name in ("first", "broken", "last")]
    norms = tmp_path / "norms"
    (norms / "agent-toolkit/skills/delegate/references").mkdir(parents=True)
    (norms / "agent-toolkit/skills/delegate/references/subagent.md").write_text("共通\n", encoding="utf-8")
    reviewed: list[str] = []
    replace = atomic_file.replace_file

    def interrupt(source, destination):
        if destination == tmp_path / "out/broken/result.json":
            raise OSError("保存中断")
        replace(source, destination)

    def prepare(change, _reviewer, _repo, directory) -> None:
        reviewed.append(change.id)
        (directory / "repo").mkdir()

    def claude(directory, *_args, **_kwargs):
        if failure == "APIの失敗" and directory.name == "broken":
            raise RuntimeError(failure)
        return {"structured_output": {"findings": [], "report": ""}, "total_cost_usd": 1.0}

    monkeypatch.setattr(review_eval_changes, "_executables", lambda _program: None)
    monkeypatch.setattr(review_eval_changes, "_prepare", prepare)
    monkeypatch.setattr(review_eval_changes, "review_prompt", lambda *_: "依頼")
    monkeypatch.setattr(review_eval_changes, "_claude", claude)
    monkeypatch.setattr(review_eval_changes, "load_changes", lambda _path: changes)
    command = ["changes", "--out", str(tmp_path / "out"), "--norms", str(norms), "--model"]

    with monkeypatch.context() as patch:
        patch.setattr(atomic_file, "replace_file", interrupt)
        assert review_eval.main([*command, "m"]) == 1
    assert not (tmp_path / "out/broken/result.json").exists()
    captured = capsys.readouterr()
    assert [json.loads(line).get("case") for line in captured.out.splitlines()] == ["first", "last", None]
    assert "broken" in captured.err and failure in captured.err

    reviewed.clear()
    failure = ""
    assert review_eval.main([*command, "m"]) == 0
    assert reviewed == ["broken"]
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["total"]["usd"] == 3.0

    assert review_eval.main([*command, "other"]) == 1
    assert reviewed == ["broken"]
    assert "別の--out" in capsys.readouterr().err

    (norms / "agent-toolkit/skills/delegate/references/subagent.md").write_text("改訂\n", encoding="utf-8")
    assert review_eval.main([*command, "m"]) == 1
    assert "別の--out" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform != "linux", reason="隔離はLinuxの名前空間を使う")
def test_unresponsive_reviewer_is_stopped(tmp_path, monkeypatch) -> None:
    if subprocess.run(["unshare", "-Urm", "true"], capture_output=True, check=False).returncode:
        pytest.skip("ユーザーの名前空間を作れない")
    monkeypatch.setattr(review_eval_changes, "_executables", lambda _program: (tmp_path, tmp_path))
    monkeypatch.setattr(review_eval_changes, "_ISOLATE", "sleep infinity & sleep infinity")
    monkeypatch.setattr(review_eval_changes, "_TIMEOUT_SECONDS", 0.1)
    with pytest.raises(RuntimeError, match="終わらない"):
        review_eval_changes._isolated(tmp_path, "review", ["claude"])
