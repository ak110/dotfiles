from __future__ import annotations

import argparse
import datetime
import json
import subprocess
from pathlib import Path

import pytest
from agent_toolkit._atk import config_settings, run_script
from agent_toolkit._testing import git_repository
from effect_candidate_classification import Change, Observation, Release, classify
from effect_candidate_queue import _delivered
from effect_release_evidence import History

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


def _claude_user(moment: str, content: str | list) -> dict:
    return {"timestamp": moment, "type": "user", "message": {"role": "user", "content": content}}


def _claude_hook(moment: str, text: str) -> dict:
    return {
        "timestamp": moment,
        "type": "attachment",
        "attachment": {"type": "hook_additional_context", "content": [text], "hookEvent": "SessionStart"},
    }


def _claude_read(moment: str, path: str) -> dict:
    return {
        "timestamp": moment,
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "read", "name": "Read", "input": {"file_path": path}}],
        },
    }


def test_resolves_each_queue_repository_and_reports_unavailable_history_once(tmp_path, monkeypatch, capsys):
    first, second = tmp_path / "first", tmp_path / "second"
    queue = tmp_path / "private-notes"
    for number, (root, key) in enumerate(((first, _PLUGIN), (second, _TAGGED)), start=1):
        git_repository.init_repository(root, initial_branch="main", origin=f"https://{key}.git")
        revision = _commit(root, {"main.py": "changed"})
        git_repository.run_git(root, "tag", "v1.0.0")
        _wi(queue, number, key, revision, revision)
    record = tmp_path / "session.jsonl"
    moment = "2026-11-29T00:00:00Z"
    events = [_claude_user(_ADOPTED, "期間の開始より前の記録")]
    for name in ("dotfiles", "utility"):
        events.extend(
            (
                _tool(moment, "exec_command", {"cmd": f"{name} --version"}, name),
                {
                    "timestamp": moment,
                    "type": "response_item",
                    "payload": {"type": "function_call_output", "call_id": name, "output": f"{name} 1.0.0"},
                },
            )
        )
    _write(record, "".join(json.dumps(event) + "\n" for event in events))
    args = ["--", "--since", _SINCE, "--until", _UNTIL, "--private-notes", str(queue), "--record", str(record)]

    def invoke(*extra: str, code: int = 0):
        assert run_script.dispatch(argparse.Namespace(script_name="effect-candidates", script_args=[*args, *extra])) == code
        output = capsys.readouterr()
        return [json.loads(line) for line in output.out.splitlines()], output.err

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        config_settings, "repository_settings", lambda **_: {_PLUGIN: {"path": str(first)}, _TAGGED: {"path": str(second)}}
    )
    expected, error = invoke()
    assert not error and len(expected) == 3 and expected[-1]["counts"]["記録不明"] == 0
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_: {_PLUGIN: {}, _TAGGED: {}})
    monkeypatch.chdir(second)
    assert invoke("--worktree", "../first") == (expected, "")
    duplicated, error = invoke("--worktree", "../first", "--worktree", str(first), code=2)
    assert not duplicated and "同じ宛先に複数の--worktree" in error

    third = "github.com/example/unavailable"
    for number in (3, 4):
        _wi(queue, number, third, "1" * 40, "1" * 40)
    actual, guidance = invoke("--worktree", "../first")
    assert len(actual) == 5 and actual[-1]["counts"]["記録不明"] == 2
    assert guidance.count(third) == 1 and "--worktree" in guidance
    assert sum(row.get("reason") == "宛先の作業ツリーの場所が不明" for row in actual) == 2
    original = History.tags

    def tags(history):
        if history.path == first:
            raise subprocess.CalledProcessError(9, ["git"], stderr=b"fatal: unreadable history")
        return original(history)

    monkeypatch.setattr(History, "tags", tags)
    actual, diagnostics = invoke("--worktree", "../first")
    assert actual[-1]["counts"]["記録不明"] == 3
    assert diagnostics.count(_PLUGIN) == 1 and str(first) in diagnostics and "fatal: unreadable history" in diagnostics
    assert not any(_PLUGIN in line and "--worktree" in line for line in diagnostics.splitlines())


def test_reads_runtime_versions_from_claude_code_records(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, queue = tmp_path / "dotfiles", tmp_path / "private-notes"
    git_repository.init_repository(repo, initial_branch="main")
    manifest = ".claude-plugin/marketplace.json"
    base = _commit(repo, {manifest: _marketplace("1.0.0"), "agent-toolkit/changed.py": "before"})
    fixed = _commit(repo, {"agent-toolkit/changed.py": "after"})
    public = _commit(repo, {manifest: _marketplace("1.1.0")})
    git_repository.git_output(repo, "update-ref", "refs/remotes/origin/main", public)
    git_repository.git_output(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    item = _wi(queue, 1, _PLUGIN, base, fixed)
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_: {_PLUGIN: {"path": str(repo)}})
    record = tmp_path / "session.jsonl"
    root = "/cache/agents-server-plugin-root-shared-abc/1.1.0"
    notice = f'<atk-auto kind="cli-runtime">\n起動部分: {root}/scripts/atk\n</atk-auto>'
    retention = _claude_user("2026-11-27T00:00:00Z", "agent-basics plugin root: /installed/agent-basics/7.0.0")
    read = _claude_read("2026-11-29T00:01:00Z", f"{root}/changed.py")

    def classify_record(*events: dict) -> tuple[str, str]:
        _write(record, "".join(json.dumps(event) + "\n" for event in events))
        args = ["--", "--since", _SINCE, "--until", _UNTIL, "--private-notes", str(queue), "--record", str(record)]
        assert run_script.dispatch(argparse.Namespace(script_name="effect-candidates", script_args=args)) == 0
        found = json.loads(capsys.readouterr().out.splitlines()[0])
        assert found["name"] == item.name
        return found["state"], found["reason"]

    observable = ("観測可能", "稼働中の適用候補あり")
    text_block = [{"type": "text", "text": notice}]
    assert classify_record(retention, _claude_user("2026-11-29T00:00:00Z", notice), read) == observable
    assert classify_record(retention, _claude_user("2026-11-29T00:00:00Z", text_block), read) == observable
    assert classify_record(retention, _claude_hook("2026-11-29T00:00:00Z", notice), read) == observable
    shown_in_tool_result = [{"type": "tool_result", "tool_use_id": "grep", "content": notice}]
    assert classify_record(retention, _claude_user("2026-11-29T00:00:00Z", shown_in_tool_result), read) == (
        "記録不明",
        "実行時のバージョンが不明: agent-toolkit",
    )


@pytest.mark.parametrize(
    ("suffix", "observable"),
    [
        ("\nagent-basics plugin version: 7.1.0", True),
        ("", False),
        ('\n</atk-auto>\n<atk-auto kind="other">\nagent-basics plugin version: 7.1.0', False),
    ],
)
def test_unversioned_agent_basics_record_uses_version_only_in_same_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], suffix: str, *, observable: bool
) -> None:
    repo, queue = tmp_path / "dotfiles", tmp_path / "private-notes"
    git_repository.init_repository(repo, initial_branch="main")
    manifest = ".claude-plugin/marketplace.json"
    skill = "agent-basics/skills/example/SKILL.md"
    base = _commit(repo, {manifest: _marketplace("1.0.0"), skill: "before"})
    fixed = _commit(repo, {skill: "after"})
    public = _commit(repo, {manifest: _marketplace("1.0.0").replace("7.0.0", "7.1.0")})
    git_repository.git_output(repo, "update-ref", "refs/remotes/origin/main", public)
    git_repository.git_output(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    item = _wi(queue, 1, _PLUGIN, base, fixed)
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_: {_PLUGIN: {"path": str(repo)}})
    record = tmp_path / "session.jsonl"
    root = "/installed/.local-plugin-marketplace/agent-basics"
    moment = "2026-11-29T00:00:00Z"
    announcement = (
        '<atk-auto kind="cli-runtime">\n'
        "起動部分: /cache/agent-toolkit/1.0.0/scripts/atk\n"
        f"agent-basics plugin root: {root}{suffix}\n</atk-auto>"
    )
    events = [
        _claude_hook(_ADOPTED, "起動部分: /cache/agent-toolkit/1.0.0/scripts/atk"),
        _claude_hook(moment, announcement),
        _claude_read(moment, f"{root}/skills/example/SKILL.md"),
    ]
    _write(record, "".join(json.dumps(event) + "\n" for event in events))
    args = ["--", "--since", _SINCE, "--until", _UNTIL, "--private-notes", str(queue), "--record", str(record)]
    assert run_script.dispatch(argparse.Namespace(script_name="effect-candidates", script_args=args)) == 0
    found = json.loads(capsys.readouterr().out.splitlines()[0])
    assert found["name"] == item.name
    assert (found["state"], found["reason"]) == (
        ("観測可能", "稼働中の適用候補あり") if observable else ("記録不明", "実行時のバージョンが不明: agent-basics")
    )


def test_development_versions_resolve_to_the_commit_with_that_ancestor_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, queue = tmp_path / "dotfiles", tmp_path / "private-notes"
    git_repository.init_repository(repo, initial_branch="main")
    manifest = ".claude-plugin/marketplace.json"
    base = _commit(repo, {manifest: _marketplace("1.0.0"), "agent-toolkit/changed.py": "before"})
    fixed = _commit(repo, {"agent-toolkit/changed.py": "after"})
    public = _commit(repo, {manifest: _marketplace("1.1.0")})
    git_repository.git_output(repo, "update-ref", "refs/remotes/origin/main", public)
    git_repository.git_output(repo, "update-ref", "refs/remotes/origin/develop", public)
    git_repository.git_output(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    item = _wi(queue, 1, _PLUGIN, base, fixed)
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_: {_PLUGIN: {"path": str(repo)}})
    record = tmp_path / "session.jsonl"
    retention = _claude_user("2026-11-27T00:00:00Z", "agent-basics plugin root: /installed/agent-basics/7.0.0")

    def classify_version(version: str) -> tuple[str, str]:
        root = f"/cache/agents-server-plugin-root-shared-abc/{version}"
        notice = f'<atk-auto kind="cli-runtime">\n起動部分: {root}/scripts/atk\n</atk-auto>'
        events = (
            retention,
            _claude_user("2026-11-29T00:00:00Z", notice),
            _claude_read("2026-11-29T00:01:00Z", f"{root}/changed.py"),
        )
        _write(record, "".join(json.dumps(event) + "\n" for event in events))
        args = ["--", "--since", _SINCE, "--until", _UNTIL, "--private-notes", str(queue), "--record", str(record)]
        assert run_script.dispatch(argparse.Namespace(script_name="effect-candidates", script_args=args)) == 0
        found = json.loads(capsys.readouterr().out.splitlines()[0])
        assert found["name"] == item.name
        return found["state"], found["reason"]

    # 祖先数2は修正commit、1は修正前のbaseを指す。公開版の番号（9.9.9）は照合に使わない。pyfltr: allow-comment
    assert classify_version("9.9.9.2") == ("観測可能", "稼働中の適用候補あり")
    assert classify_version("1.0.0.3") == ("観測可能", "稼働中の適用候補あり")
    assert classify_version("1.1.0.1") == (
        "配布未確認",
        "対応commitを含む公開バージョンまたは開発commitでの稼働を確認できない: agent-toolkit",
    )
    assert classify_version("1.1.0.99") == ("記録不明", "実行時のバージョンが不明: agent-toolkit")


def test_development_commit_count_shared_by_merged_branches_is_not_resolved(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git_repository.init_repository(repo, initial_branch="main")
    root = _commit(repo, {"a.txt": "root"})
    git_repository.git_output(repo, "switch", "--quiet", "-c", "side")
    side = _commit(repo, {"b.txt": "side"})
    git_repository.git_output(repo, "switch", "--quiet", "main")
    main = _commit(repo, {"c.txt": "main"})
    git_repository.git_output(repo, "merge", "--quiet", "--no-edit", "side")
    merged = git_repository.git_output(repo, "rev-parse", "HEAD").strip()
    git_repository.git_output(repo, "update-ref", "refs/remotes/origin/develop", merged)
    found = History(repo).development_commits([1, 2, 4])
    # 枝のside・mainはどちらも祖先数2で一意に定まらない。pyfltr: allow-comment
    assert {side, main}.isdisjoint(found.values())
    assert found == {1: root, 4: merged}


@pytest.mark.parametrize(
    ("path", "delivered"),
    [
        ("agent-toolkit/scripts/test_runner.sh", True),
        ("agent-toolkit/scripts/runner.py", True),
        ("agent-toolkit/scripts/test_runner.py", False),
        ("agent-toolkit/scripts/runner_test.py", False),
        ("agent-toolkit/conftest.py", False),
        ("docs/development/notes.md", False),
    ],
)
def test_only_test_modules_and_development_records_are_undelivered(path: str, delivered: bool) -> None:
    assert _delivered(path) is delivered


def test_newer_version_without_the_change_is_not_treated_as_running_it() -> None:
    moment = datetime.datetime(2026, 11, 29, tzinfo=datetime.UTC)
    published = Release("1.1.0", "with-fix", moment)
    unrelated = Release("2.0.0", "without-fix", moment)
    releases = {"repo:utility": (Release("1.0.0", "before", moment), published, unrelated)}

    def run(version: str) -> tuple[str, str, tuple[Release, ...]]:
        seen = {"repo:utility": (Observation(moment, version, "repo:utility", "record:1", "tool.py"),)}
        result = classify(
            "item",
            moment - datetime.timedelta(days=1),
            [Change("repo:utility", frozenset({"fix"}), frozenset({"tool.py"}))],
            releases,
            seen,
            retains_period=True,
            includes=lambda commit, release: commit == "fix" and release == "with-fix",
        )
        return result.state, result.reason, result.releases

    assert run("2.0.0") == (
        "配布未確認",
        "対応commitを含む公開バージョンまたは開発commitでの稼働を確認できない: repo:utility",
        (published,),
    )
    assert run("1.1.0") == ("観測可能", "稼働中の適用候補あり", (published,))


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
        ("記録不明", f"実行時のバージョンが不明: repo:{_TAGGED}"),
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
        assert (classified["state"], classified["reason"]) == (
            "配布未確認",
            f"対応commitを含む公開バージョンまたは開発commitでの稼働を確認できない: repo:{_TAGGED}",
        )

    assert {path: path.read_bytes() for path in files} == before
    assert (
        git_repository.git_output(repo, "status", "--porcelain")
        == git_repository.git_output(utility, "status", "--porcelain")
        == ""
    )
