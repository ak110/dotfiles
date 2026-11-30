from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest
from agent_toolkit._atk import config_settings, run_script
from agent_toolkit._testing import git_repository

_PLUGIN = "github.com/example/dotfiles"
_TAGGED = "github.com/example/utility"
_SINCE = "2026-11-28T00:00:00Z"
_UNTIL = "2026-11-30T00:00:00Z"
_ADOPTED = "2026-11-27T00:00:00Z"


def _write(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _commit(repo: Path, body: dict[str, str]) -> str:
    for path, text in body.items():
        _write(repo / path, text)
    return git_repository.commit_all(repo, "fixture")


def _marketplace(version: str) -> str:
    return json.dumps(
        {"plugins": [{"name": "agent-toolkit", "version": version}, {"name": "agent-basics", "version": "7.0.0"}]}
    )


def _wi(queue: Path, number: int, repo: str, base: str, *commits: str) -> Path:
    path = queue / "2026" / "11" / f"20261127-120000-{number:03d}.md"
    _write(
        path,
        "---\n"
        f"target_repo: {repo}\ntype: awi\nstate: adopted\neffect_check: pending\ntarget_commit: {base}\n"
        "---\n\n# 試験項目\n\n## 処理結果\n\n"
        f"- 処理日時: {_ADOPTED}\n" + "".join(f"- 対応commit: {oid}\n" for oid in commits),
    )
    return path


def _msg(moment: str, text: str) -> dict:
    return {
        "timestamp": moment,
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": text}],
        },
    }


def _tool(moment: str, name: str, arguments: dict, call_id: str) -> dict:
    return {
        "timestamp": moment,
        "type": "response_item",
        "payload": {
            "type": "function_call",
            "name": name,
            "arguments": json.dumps(arguments),
            "call_id": call_id,
        },
    }


def test_reads_effect_candidates_without_changing_the_queue_or_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, utility, queue = (tmp_path / name for name in ("dotfiles", "utility", "private-notes"))
    for path in (repo, utility):
        git_repository.init_repository(path, initial_branch="main")
    manifest = ".claude-plugin/marketplace.json"
    mod = "agent-toolkit/changed.py"
    base = _commit(repo, {manifest: _marketplace("1.0.0"), mod: "before"})
    fixed = _commit(repo, {mod: "after", "agent-toolkit/unread.py": "other", "docs/development/notes.md": "record"})
    tests_only = _commit(repo, {"agent-toolkit/changed_test.py": "test"})
    public = _commit(repo, {manifest: _marketplace("1.1.0")})
    git_repository.git_output(repo, "update-ref", "refs/remotes/origin/main", public)
    git_repository.git_output(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    unpublished = _commit(repo, {mod: "another change"})
    old = _commit(utility, {"tool.py": "before"})
    git_repository.git_output(utility, "tag", "v1.0.0")
    newer = _commit(utility, {"tool.py": "after"})
    git_repository.git_output(utility, "tag", "v1.1.0")
    git_repository.git_output(utility, "switch", "--quiet", "--detach", old)
    git_repository.git_output(utility, "tag", "v9.0.0")
    files = [
        _wi(queue, 1, _PLUGIN, base, unpublished),
        _wi(queue, 2, _PLUGIN, base, fixed),
        _wi(queue, 3, _PLUGIN, base),
        _wi(queue, 4, _TAGGED, old, newer),
        _wi(queue, 5, _PLUGIN, base, "0123456789abcdef0123456789abcdef01234567"),
        _wi(queue, 6, _PLUGIN, base, tests_only),
    ]
    before = {path: path.read_bytes() for path in files}
    monkeypatch.setattr(
        config_settings,
        "repository_settings",
        lambda **_: {_PLUGIN: {"path": str(repo)}, _TAGGED: {"path": str(utility)}},
    )
    record = tmp_path / "rollout-fixture.jsonl"
    event_time = "2026-11-29T00:00:00Z"
    retention = _msg("2026-11-27T00:00:00Z", "agent-basics plugin root: /installed/agent-basics/7.0.0")
    new_plugin = _msg(event_time, "agent-toolkit plugin root: /installed/agent-toolkit/1.1.0")
    plugin_read = _tool(event_time, "Read", {"file_path": "/installed/agent-toolkit/1.1.0/changed.py"}, "read")

    def collect(*events: dict) -> tuple[list[str], dict[str, dict]]:
        _write(record, "".join(json.dumps(event) + "\n" for event in events))
        args = ["--", "--since", _SINCE, "--until", _UNTIL, "--private-notes", str(queue), "--record", str(record)]
        assert run_script.dispatch(argparse.Namespace(script_name="effect-candidates", script_args=args)) == 0
        output = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert sum(output[-1]["counts"].values()) == len(files)
        return [item["name"] for item in output[:-1]], {item["name"]: item for item in output[:-1]}

    ordered, found = collect(retention, new_plugin, plugin_read)
    assert ordered[0] == files[1].name, {name: (item["state"], item["reason"]) for name, item in found.items()}
    assert [(found[path.name]["state"], found[path.name]["reason"]) for path in files] == [
        ("配布未確認", "未公開: agent-toolkit"),
        ("観測可能", "稼働中の適用候補あり"),
        ("記録不明", "対応commit不明"),
        ("記録不明", f"実行時の版不明: repo:{_TAGGED}"),
        ("記録不明", "対応commitを宛先の履歴で解決できない"),
        ("記録不明", "配布物を変えない変更（試験・開発記録のみ）"),
    ]
    assert found[files[1].name]["candidates"][0]["location"].endswith(":3")
    assert collect(retention, new_plugin)[1][files[1].name]["state"] == "適用機会待ち"
    assert collect(new_plugin)[1][files[1].name]["reason"] == "期間外の記録"
    assert collect(retention)[1][files[1].name]["state"] == "記録不明"

    for observed in ("1.0.0", "9.0.0"):
        operation = _tool(event_time, "exec_command", {"cmd": "utility --version"}, "version")
        result = {
            "timestamp": event_time,
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "version",
                "output": f"utility {observed}",
            },
        }
        classified = collect(retention, operation, result)[1][files[3].name]
        assert (classified["state"], classified["reason"]) == ("配布未確認", f"旧版稼働: repo:{_TAGGED}")

    assert {path: path.read_bytes() for path in files} == before
    assert (
        git_repository.git_output(repo, "status", "--porcelain")
        == git_repository.git_output(utility, "status", "--porcelain")
        == ""
    )
