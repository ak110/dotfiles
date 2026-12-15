import hashlib
import json
import pathlib
import re

import pytest

from agent_toolkit._atk.wi import provisional
from agent_toolkit._hooks import plugin_resources, rules_context, user_prompt_submit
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
    match = re.search(r"次の判断前に(.+?\.json)と`agent-toolkit", out)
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
    assert "次の2ファイルは依頼文の読取範囲にかかわらず読取対象" in output
    assert (
        str(plugin_resources.plugin_root() / "skills" / "work-contract" / "SKILL.md")
        in json.loads(output)["hookSpecificOutput"]["additionalContext"]
    )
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


def test_two_installations(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    first = git_repository.init_repository(
        tmp_path / "first", files={_PATH: _BODY.replace("対象: target_repo", "対象: agent-toolkit")}, commit_message="投入"
    )
    second = tmp_path / "second"
    git_repository.run_git(tmp_path, "clone", str(first), str(second))

    def observe(notes: pathlib.Path, version: str) -> str:
        plugin = tmp_path / version
        manifest = plugin / ".claude-plugin" / "plugin.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"name": "agent-toolkit", "version": version}), encoding="utf-8")
        monkeypatch.setattr(plugin_resources, "plugin_root", lambda: plugin)
        monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
        dispatch.main(
            json.dumps(
                {"session_id": notes.name, "cwd": str(notes), "tool_name": "Read", "tool_input": {"file_path": "README.md"}}
            )
        )
        return capsys.readouterr().out

    for root in (first, second):
        assert _PATH in _read(observe(root, "2.9.0.42"))["先行適用"]
    assert _read(observe(first, "3.0.0"))["解除"] == [_PATH]
    assert "AWIの先行適用" not in observe(second, "2.9.0.42")
    (first / _PATH).unlink()
    git_repository.commit_all(first, "撤回")
    git_repository.run_git(second, "pull", "--ff-only")
    assert _read(observe(second, "2.9.0.42"))["解除"] == [_PATH]
    assert "AWIの先行適用" not in observe(first, "2.9.0.42")


def test_selection(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    existing = "2026/12/20261211-212306-002.md"
    legacy = _BODY.split("###")[0].replace("github.com/example/demo", "github.com/ak110/dotfiles")
    digest = hashlib.sha256(legacy.split("---")[2].strip().encode()).hexdigest()
    monkeypatch.setattr(provisional, "_INITIAL", {pathlib.Path(existing).stem: (digest, "表題も更新する")})
    notes = git_repository.init_repository(tmp_path / "notes", files={existing: legacy, _PATH: _BODY}, commit_message="投入")
    assert set(provisional.current(notes, str(tmp_path), "2.9.0")) == {existing}
    for state in ("processing", "adopted", "hold", "rejected"):
        (notes / existing).write_text(legacy.replace("inbox", state), encoding="utf-8")
        git_repository.commit_all(notes, state)
        assert bool(provisional.current(notes, str(tmp_path), "2.9.0")) == (state in {"processing", "adopted"})
    (notes / existing).write_text(legacy + "取り消し", encoding="utf-8")
    git_repository.commit_all(notes, "既存分の本文訂正")
    assert not provisional.current(notes, str(tmp_path), "2.9.0")


@pytest.mark.parametrize(
    "body",
    [
        _BODY.replace("type: awi", "type: uwi"),
        _BODY.replace("source: add-awi-by-user", ""),
        _BODY.replace("source: add-awi-by-user", "source: human"),
        _BODY.replace("## 反映内容と反映先", "## ユーザー指摘の逐語引用"),
        _BODY.replace("### 先行適用", "~~~\n### 先行適用") + "\n~~~",
        _BODY.replace("根拠: 誤報を防ぐ", "根拠: "),
        _BODY + "\n## ユーザーコメント\n\n撤回します。",
    ],
)
def test_unselected(tmp_path: pathlib.Path, body: str) -> None:
    notes = git_repository.init_repository(
        tmp_path / "notes", files={_PATH: body.replace("対象: target_repo", "対象: agent-toolkit")}, commit_message="原稿"
    )
    assert not provisional.current(notes, "", "2.0.0")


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
