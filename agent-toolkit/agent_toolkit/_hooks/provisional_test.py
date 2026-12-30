import json
import pathlib
import re

import pytest

from agent_toolkit._atk.loop_state import orchestrator_identity
from agent_toolkit._atk.wi import provisional
from agent_toolkit._common import agents_db, session_review
from agent_toolkit._hooks import rules_context, user_prompt_submit
from agent_toolkit._hooks.pretooluse import dispatch
from agent_toolkit._testing import git_repository

_PATH = "2026/12/20261213-111111-001.md"
_BODY = """---
target_repo: github.com/example/demo
type: awi
source: add-awi-by-user
state: inbox
---

# 作業

## 反映内容と反映先

### 先行適用

- 対象: target_repo
- 根拠: 誤報を防ぐ
- 指示: 集計日を書く
- 解除: agent-toolkit 3.0.0

## 完成条件

日付がある。
"""


def _read(out: str) -> dict:
    match = re.search(r"次の判断前に(.+?\.json)を読み", out)
    assert match, out
    return json.loads(pathlib.Path(match[1]).read_text(encoding="utf-8"))


def test_delivery(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    notes = git_repository.init_repository(tmp_path / "notes", files={_PATH: _BODY}, commit_message="投入")
    work = git_repository.init_repository(tmp_path / "work", origin="https://github.com/example/demo.git")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    payload = {"session_id": "policy-main", "cwd": str(work)}
    rules_context.main(json.dumps(dict(payload, hook_event_name="SessionStart", source="startup")), host="codex")
    output = capsys.readouterr().out
    assert _read(output)["先行適用"][_PATH]["rule"] == "集計日を書く"
    assert "集計日を書く" not in output
    assert "回答だけの依頼" in output
    assert "次のファイルは依頼文の読取範囲にかかわらず読取対象" in output
    rules_context.main(json.dumps(dict(payload, hook_event_name="SessionStart", source="resume")), host="codex")
    resumed = capsys.readouterr().out
    assert "全件" in resumed and _PATH in _read(resumed)["先行適用"]
    operation = dict(payload, tool_name="Read", tool_input={"file_path": "README.md"})
    dispatch.main(json.dumps(operation))
    assert "AWIの先行適用" not in capsys.readouterr().out
    child = json.dumps(dict(operation, agent_id="child"))
    dispatch.main(child)
    assert _PATH in _read(capsys.readouterr().out)["先行適用"]
    entry = notes / _PATH
    entry.write_text(_BODY.replace("集計日", "集計時刻"), encoding="utf-8")
    dispatch.main(child)
    assert "AWIの先行適用" not in capsys.readouterr().out
    git_repository.commit_all(notes, "訂正")
    dispatch.main(child)
    updated = capsys.readouterr().out
    assert "差分" in updated and _read(updated)["先行適用"][_PATH]["rule"] == "集計時刻を書く"
    user_prompt_submit.main(json.dumps(dict(payload, prompt="集計してください")))
    assert _read(capsys.readouterr().out)["先行適用"][_PATH]["rule"] == "集計時刻を書く"
    entry.unlink()
    git_repository.commit_all(notes, "撤回")
    dispatch.main(child)
    assert _read(capsys.readouterr().out)["解除"] == [_PATH]
    rules_context.main(json.dumps(dict(payload, hook_event_name="SessionStart", source="resume")), host="codex")
    assert _read(capsys.readouterr().out)["解除"] == [_PATH]


def test_adoption_releases_policy_everywhere(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = _BODY.replace("対象: target_repo", "対象: agent-toolkit")
    first = git_repository.init_repository(tmp_path / "first", files={_PATH: body}, commit_message="投入")
    second = tmp_path / "second"
    git_repository.run_git(tmp_path, "clone", str(first), str(second))

    def observe(notes: pathlib.Path) -> str:
        monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
        dispatch.main(
            json.dumps(
                {"session_id": notes.name, "cwd": str(notes), "tool_name": "Read", "tool_input": {"file_path": "README.md"}}
            )
        )
        return capsys.readouterr().out

    for root in (first, second):
        assert _PATH in _read(observe(root))["先行適用"]
    (first / _PATH).write_text(body.replace("state: inbox", "state: processing"), encoding="utf-8")
    git_repository.commit_all(first, "着手")
    assert "AWIの先行適用" not in observe(first)
    (first / _PATH).write_text(body.replace("state: inbox", "state: adopted"), encoding="utf-8")
    git_repository.commit_all(first, "採用")
    assert _read(observe(first))["解除"] == [_PATH]
    assert "AWIの先行適用" not in observe(second)
    git_repository.run_git(second, "pull", "--ff-only")
    assert _read(observe(second))["解除"] == [_PATH]


@pytest.mark.parametrize("state", ["inbox", "processing", "adopted", "hold", "rejected"])
def test_selection_follows_state(tmp_path: pathlib.Path, state: str) -> None:
    body = _BODY.replace("対象: target_repo", "対象: agent-toolkit").replace("state: inbox", f"state: {state}")
    notes = git_repository.init_repository(tmp_path / "notes", files={_PATH: body}, commit_message="投入")
    assert bool(provisional.current(notes, str(tmp_path))) == (state in {"inbox", "processing"})


@pytest.mark.parametrize(
    "body",
    [
        _BODY.replace("type: awi", "type: uwi"),
        _BODY.replace("## 反映内容と反映先", "## ユーザー発言の逐語引用"),
        _BODY.replace("### 先行適用", "~~~\n### 先行適用") + "\n~~~",
        _BODY.replace("根拠: 誤報を防ぐ", "根拠: "),
        _BODY.replace("### 先行適用", "## ユーザーコメント\n\n# 例\n\n### 先行適用"),
    ],
)
def test_unselected(tmp_path: pathlib.Path, body: str) -> None:
    notes = git_repository.init_repository(
        tmp_path / "notes", files={_PATH: body.replace("対象: target_repo", "対象: agent-toolkit")}, commit_message="原稿"
    )
    assert not provisional.current(notes, "")


def test_old_checkout_and_recovery(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = _BODY.replace("対象: target_repo", "対象: agent-toolkit")
    notes = git_repository.init_repository(tmp_path / "notes", files={_PATH: body}, commit_message="原稿")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    payload = json.dumps({"session_id": "retry", "tool_name": "Read", "tool_input": {"file_path": "README.md"}})
    dispatch.main(payload)
    assert _PATH in _read(capsys.readouterr().out)["先行適用"]
    (notes / _PATH).write_text(body.replace("集計日", "集計時刻"), encoding="utf-8")
    revised = git_repository.commit_all(notes, "訂正")
    dispatch.main(payload)
    assert _read(capsys.readouterr().out)["先行適用"][_PATH]["rule"] == "集計時刻を書く"
    git_repository.run_git(notes, "switch", "--detach", "HEAD^")
    dispatch.main(payload)
    assert "照合できません" in capsys.readouterr().out
    dispatch.main(payload)
    assert "AWIの先行適用" not in capsys.readouterr().out
    git_repository.run_git(notes, "switch", "--detach", revised)
    dispatch.main(payload)
    assert _read(capsys.readouterr().out)["先行適用"][_PATH]["rule"] == "集計時刻を書く"


@pytest.mark.parametrize("overlap", ["saved-while-matching", "matched-by-another", "withdrawn"])
def test_saves_by_other_processes_are_not_reported_as_a_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], overlap: str
) -> None:
    other = "2026/12/20261213-111111-002.md"
    body = _BODY.replace("対象: target_repo", "対象: agent-toolkit")
    notes = git_repository.init_repository(tmp_path / "notes", files={_PATH: body}, commit_message="原稿")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    payload = json.dumps({"session_id": overlap, "tool_name": "Read", "tool_input": {"file_path": "README.md"}})

    def observe() -> str:
        dispatch.main(payload)
        return capsys.readouterr().out

    def save(text: str) -> None:
        (notes / other).write_text(text, encoding="utf-8")
        git_repository.commit_all(notes, "別の担当の保存")

    assert _PATH in _read(observe())["先行適用"]
    if overlap == "withdrawn":
        save(body.replace("集計日", "締め日"))
        provisional.current(notes, "")
        git_repository.run_git(notes, "reset", "--keep", "HEAD^")
        assert "AWIの先行適用" not in observe()
        return
    read = provisional._head  # noqa: SLF001
    reads: list[str] = []

    def head(root: pathlib.Path) -> str:
        value = read(root)
        reads.append(value)
        if len(reads) == 1:
            save(body.replace("集計日", "締め日"))
            if overlap == "matched-by-another":
                provisional.current(notes, "")
        return value

    monkeypatch.setattr(provisional, "_head", head)
    delivered = observe()
    assert "照合できません" not in delivered
    assert list(_read(delivered)["先行適用"]) == [other]
    assert "AWIの先行適用" not in observe()


def test_endless_saves_keep_the_delivered_policies_and_unreadable_notes_are_reported(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = _BODY.replace("対象: target_repo", "対象: agent-toolkit")
    notes = git_repository.init_repository(tmp_path / "notes", files={_PATH: body}, commit_message="原稿")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    payload = json.dumps({"session_id": "endless", "tool_name": "Read", "tool_input": {"file_path": "README.md"}})
    dispatch.main(payload)
    assert _PATH in _read(capsys.readouterr().out)["先行適用"]
    git_repository.run_git(notes, "commit", "--quiet", "--allow-empty", "-m", "別の保存")
    read = provisional._head  # noqa: SLF001

    def head(root: pathlib.Path) -> str:
        value = read(root)
        git_repository.run_git(notes, "commit", "--quiet", "--allow-empty", "-m", "続く保存")
        return value

    with monkeypatch.context() as patched:
        patched.setattr(provisional, "_head", head)
        dispatch.main(payload)
    assert "AWIの先行適用" not in capsys.readouterr().out
    (notes / ".git" / "HEAD").write_text("壊れた参照\n", encoding="utf-8")
    dispatch.main(payload)
    assert "照合できません" in capsys.readouterr().out


def test_unchanged_head_is_checked_without_git(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    body = _BODY.replace("対象: target_repo", "対象: agent-toolkit")
    notes = git_repository.init_repository(tmp_path / "notes", files={_PATH: body}, commit_message="原稿")
    assert provisional.current(notes, "")[_PATH].rule == "集計日を書く"
    with monkeypatch.context() as patched:
        patched.setattr(provisional, "_git", lambda *_args: pytest.fail("Gitを起動した"))
        assert provisional.current(notes, "")[_PATH].rule == "集計日を書く"
    (notes / _PATH).write_text(body.replace("集計日", "集計時刻"), encoding="utf-8")
    git_repository.commit_all(notes, "訂正")
    git_repository.run_git(notes, "pack-refs", "--all")
    assert not list((notes / ".git/refs/heads").iterdir())
    assert provisional.current(notes, "")[_PATH].rule == "集計時刻を書く"


def test_blind_launch_never_receives_the_excluded_policy(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    other = "2026/12/20261213-111111-002.md"
    body = _BODY.replace("対象: target_repo", "対象: agent-toolkit")
    notes = git_repository.init_repository(
        tmp_path / "notes", files={_PATH: body, other: body.replace("集計日", "締め日")}, commit_message="投入"
    )
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("AGENT_TOOLKIT_PROVISIONAL_EXCLUDE", "20261213-111111-001.md")
    payload = {"session_id": "policy-blind", "cwd": str(notes)}
    rules_context.main(json.dumps(dict(payload, hook_event_name="SessionStart", source="startup")), host="codex")
    started = _read(capsys.readouterr().out)
    assert list(started["先行適用"]) == [other]
    entry = notes / _PATH
    entry.write_text(body.replace("集計日", "集計時刻"), encoding="utf-8")
    git_repository.commit_all(notes, "訂正")
    outputs = []
    dispatch.main(json.dumps(dict(payload, tool_name="Read", tool_input={"file_path": "README.md"})))
    outputs.append(capsys.readouterr().out)
    user_prompt_submit.main(json.dumps(dict(payload, prompt="洗い出してください")))
    outputs.append(capsys.readouterr().out)
    rules_context.main(json.dumps(dict(payload, hook_event_name="SessionStart", source="resume")), host="codex")
    resumed = capsys.readouterr().out
    assert list(_read(resumed)["先行適用"]) == [other]
    for output in [*outputs, resumed]:
        delivered = pathlib.Path(m[1]).read_text(encoding="utf-8") if (m := re.search(r"(/\S+?\.json)", output)) else ""
        assert "集計" not in output + delivered


def test_evaluation_subject_judges_only_from_the_given_documents(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = _BODY.replace("対象: target_repo", "対象: agent-toolkit")
    notes = git_repository.init_repository(tmp_path / "notes", files={_PATH: body}, commit_message="投入")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    for name, value in session_review.evaluation_subject_environment({}).items():
        monkeypatch.setenv(name, value)
    payload = {"session_id": "policy-subject", "cwd": str(notes)}
    rules_context.main(json.dumps(dict(payload, hook_event_name="SessionStart", source="startup")), host="codex")
    dispatch.main(json.dumps(dict(payload, tool_name="Read", tool_input={"file_path": "README.md"})))
    user_prompt_submit.main(json.dumps(dict(payload, prompt="方針を決めてください")))
    assert "wi-policy-" not in capsys.readouterr().out


def test_delegate_receives_policies_inline_and_never_orchestrator_policies(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    orchestrator = "2026/12/20261213-111111-002.md"
    body = _BODY.replace("対象: target_repo", "対象: agent-toolkit")
    notes = git_repository.init_repository(
        tmp_path / "notes",
        files={_PATH: body, orchestrator: _BODY.replace("対象: target_repo", "対象: process-loop").replace("集計日", "割当順")},
        commit_message="投入",
    )
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    payload = {"session_id": "policy-delegate", "cwd": str(notes)}

    def start() -> str:
        rules_context.main(json.dumps(dict(payload, hook_event_name="SessionStart", source="startup")), host="codex")
        return capsys.readouterr().out

    output = start()
    assert "集計日を書く" in output and "agent-toolkit 3.0.0" in output
    assert "誤報を防ぐ" not in output and ".json" not in output and "割当順" not in output
    everything = provisional.orchestrator_notice(notes, "")
    assert everything is not None and "集計日を書く" in everything and "割当順を書く" in everything
    (notes / _PATH).write_text(body.replace("集計日を書く", "長" * 4_000), encoding="utf-8")
    git_repository.commit_all(notes, "長文")
    assert _read(start())["先行適用"][_PATH]["rule"] == "長" * 4_000


def test_orchestrator_is_told_by_the_supervisor_until_compaction_drops_the_list(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = _BODY.replace("対象: target_repo", "対象: agent-toolkit")
    notes = git_repository.init_repository(tmp_path / "notes", files={_PATH: body}, commit_message="投入")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    monkeypatch.setenv(agents_db.AGENT_ENV, "a2-next")
    monkeypatch.setattr(orchestrator_identity, "supervisor_of_agent", {"a2-next": "supervisor"}.get)
    cwd = orchestrator_identity.orchestrator_cwd()
    cwd.mkdir(parents=True)
    payload = {"session_id": "policy-orchestrator", "cwd": str(cwd)}

    def start(source: str) -> str:
        rules_context.main(json.dumps(dict(payload, hook_event_name="SessionStart", source=source)), host="codex")
        return capsys.readouterr().out

    def submit() -> str:
        user_prompt_submit.main(json.dumps(dict(payload, prompt="伝言")))
        return capsys.readouterr().out

    assert "集計日を書く" not in start("startup") + submit()
    dispatch.main(json.dumps(dict(payload, tool_name="Read", tool_input={"file_path": "a.md"}, agent_id="child")))
    assert "集計日を書く" in capsys.readouterr().out
    assert "集計日を書く" in start("compact")
    assert "集計日を書く" not in submit()
