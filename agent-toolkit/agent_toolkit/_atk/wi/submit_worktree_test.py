from __future__ import annotations

import json
import pathlib
import re
from typing import Any

import pytest

from agent_toolkit._atk.wi import submit
from agent_toolkit._testing import git_repository

_REQUEST: dict[str, Any] = {
    "request_id": "request-1",
    "target_repo": "github.com/example/product",
    "source": "agent",
    "origin": {"kind": "agent", "text": "登録する確定要求の原文"},
    "requirements": ["動作を改善する"],
    "observations": ["再現した事象"],
    "evidence": ["観測の実本文"],
    "update_targets": ["新規登録する。更新対象なし"],
}


@pytest.fixture(name="state")
def _state(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    notes = tmp_path / "notes"
    git_repository.init_repository(notes)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", "{}")

    def deferred(*_args: object, **_kwargs: object) -> None:
        raise OSError("起動機能が停止している")

    monkeypatch.setattr(submit, "_launch_worker", deferred)
    return tmp_path


def _clone(path: pathlib.Path, origin: str) -> pathlib.Path:
    git_repository.init_repository(path)
    git_repository.run_git(path, "remote", "add", "origin", origin)
    return path.resolve()


def _accept_failing(*requests: dict[str, Any]) -> list[dict[str, Any]]:
    with pytest.raises(OSError):
        submit.accept_many([submit.Request.model_validate(item) for item in requests])
    return [submit.show(item["request_id"]) for item in requests]


def _launch_text(run_id: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> str:
    captured: dict[str, str] = {}

    def dispatch(args: Any) -> int:
        captured["args"] = args.args
        return 0

    monkeypatch.setattr(submit.run_skill, "dispatch", dispatch)
    monkeypatch.setattr(submit.submit_startup, "checkout", lambda _path: tmp_path / "checkout")
    assert submit._execute(run_id) == 0  # noqa: SLF001
    return captured["args"]


def _destination(launch: str) -> str:
    requests = re.search(r"add-wi担当の要求ファイル: (.*?)。", launch)
    assert requests is not None and re.search(r"全体作業契約: (.*?)。", launch) is not None
    destination = re.search(r"^投入先: (.*)$", pathlib.Path(requests.group(1)).read_text(encoding="utf-8"), re.MULTILINE)
    assert destination is not None
    return destination.group(1)


def test_cwd_main_worktree_reaches_receipt_run_and_launch_input(
    state: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """linked worktreeからの投入は主作業ツリーを受付票・実行記録・起動入力へ渡し、警告を出さない。  pyfltr: allow-comment"""
    main = _clone(state / "product", "git@github.com:example/product.git")
    (main / "a").write_text("a", encoding="utf-8")
    git_repository.commit_all(main, "初期")
    linked = state / "linked"
    git_repository.run_git(main, "worktree", "add", "-q", str(linked))
    monkeypatch.chdir(linked)

    [observed] = _accept_failing(_REQUEST)

    assert observed["receipt"]["target_worktree"] == str(main)
    assert observed["run"]["target_worktree"] == str(main)
    assert "警告" not in capsys.readouterr().err
    launch = _launch_text(observed["run"]["run_id"], monkeypatch, state)
    received = re.search(r"独立WI受付: (.*?)。", launch)
    assert received is not None and received.group(1).endswith("run.json")
    assert f"対象の作業ツリー: {main}。" in launch
    assert _destination(launch) == str(main)


def test_registered_path_wins_over_cwd(state: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    registered = _clone(state / "registered", "https://github.com/example/product")
    cwd_clone = _clone(state / "cwd", "https://github.com/example/product")
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES",
        json.dumps({"github.com/example/product": {"path": str(registered), "edit": "allow"}}),
    )
    monkeypatch.chdir(cwd_clone)

    [observed] = _accept_failing(_REQUEST)

    assert observed["receipt"]["target_worktree"] == str(registered)


def test_unresolved_target_is_accepted_with_warning_and_launch_says_unresolved(
    state: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """別リポジトリのcwdで登録も無い時は、受付を保存して警告と次の操作を出し、起動入力に未解決と示す。  pyfltr: allow-comment"""
    monkeypatch.chdir(_clone(state / "other", "https://github.com/example/other"))

    [observed] = _accept_failing(_REQUEST)

    assert observed["receipt"]["request"] == _REQUEST
    assert observed["receipt"]["target_worktree"] is None
    err = capsys.readouterr().err
    assert "github.com/example/productのローカル作業ツリーを解決できない" in err
    assert "atk config repos set github.com/example/product --path <PATH>" in err
    launch = _launch_text(observed["run"]["run_id"], monkeypatch, state)
    assert "対象の作業ツリー: 未解決（" in launch
    assert _destination(launch) == "github.com/example/product"


def test_merged_run_uses_resolved_value_and_resend_keeps_saved_value(
    state: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """合流した実行は解決できた受付票の値を写し、同じrequest_idの再受付は別のcwdでも保存値を保つ。  pyfltr: allow-comment"""
    main = _clone(state / "product", "https://github.com/example/product")
    receipts = pathlib.Path(submit._receipt_path("request-0")).parent  # noqa: SLF001
    receipts.mkdir(parents=True, exist_ok=True)
    (receipts / "request-0.json").write_text(
        json.dumps(
            {
                "request": dict(_REQUEST, request_id="request-0"),
                "target_worktree": None,
                "accepted_at": None,
                "owner": None,
                "run_id": None,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(main)

    first = _accept_failing(dict(_REQUEST, request_id="request-0"), _REQUEST)
    assert first[1]["run"]["target_worktree"] == str(main)

    monkeypatch.chdir(state)
    with pytest.raises(RuntimeError):
        submit.accept(submit.Request.model_validate(_REQUEST))
    assert submit.show("request-1")["receipt"]["target_worktree"] == str(main)


def test_legacy_run_without_value_resolves_registration_at_launch(state: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    registered = _clone(state / "registered", "https://github.com/example/product")
    monkeypatch.chdir(state)
    [observed] = _accept_failing(_REQUEST)
    run_path = pathlib.Path(observed["state_file"]).parents[1] / "runs" / observed["run"]["run_id"] / "run.json"
    run = json.loads(run_path.read_text(encoding="utf-8"))
    del run["target_worktree"]
    run_path.write_text(json.dumps(run), encoding="utf-8")
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES",
        json.dumps({"github.com/example/product": {"path": str(registered), "edit": "allow"}}),
    )

    assert f"対象の作業ツリー: {registered}。" in _launch_text(observed["run"]["run_id"], monkeypatch, state)
