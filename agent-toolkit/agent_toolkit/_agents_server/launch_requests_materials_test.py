from __future__ import annotations

import json
import logging
import os
import pathlib
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import agent_operations, launch_requests_materials, plugin_root
from agent_toolkit._agents_server.launch_requests_continuation import continuation_prompt
from agent_toolkit._common import delivery_class, task_documents
from agent_toolkit._common.next_action import ActionableError, LaunchInputError
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import _actionable_message, _observed_input_params
from agent_toolkit._testing.git_repository import commit_all, git_output, init_repository, run_git
from agent_toolkit._testing.launch_requests_support import TaskManager

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.parametrize("length", [40, 64])
def test_prepare_exec_review_rejects_missing_full_head(tmp_path: pathlib.Path, length: int) -> None:
    repo = init_repository(tmp_path, commit_message="initial")
    missing_head = "f" * length
    document = repo / "exec-review.subagent.md"

    with pytest.raises(LaunchInputError, match="委譲先は起動していない") as error:
        launch_requests_materials.prepare_exec_review_head(document, {"対象HEAD": missing_head}, str(repo))

    assert f"git rev-parse {missing_head}" in error.value.next_action


def test_prepare_exec_review_preserves_existing_full_head(tmp_path: pathlib.Path) -> None:
    repo = init_repository(tmp_path, commit_message="initial")
    head = git_output(repo, "rev-parse", "HEAD")
    document = repo / "exec-review.subagent.md"
    inputs = {"対象HEAD": head, "round": "1"}

    assert launch_requests_materials.prepare_exec_review_head(document, inputs, str(repo)) == inputs


@pytest.mark.parametrize("failure", ["missing-cwd", "timeout", "empty"])
def test_unresolvable_review_head_is_an_undelivered_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    def timed_out(*_args: object, **_kwargs: object) -> None:
        if failure == "empty":
            pytest.fail("空の対象HEADでGitを起動した")
        raise subprocess.TimeoutExpired("git", 20)

    cwd = tmp_path / "missing" if failure == "missing-cwd" else tmp_path
    if failure != "missing-cwd":
        monkeypatch.setattr(launch_requests_materials.git_command, "run", timed_out)
    value = " " if failure == "empty" else "HEAD"
    with pytest.raises(ActionableError, match="再レビューは未配送。") as failed:
        launch_requests_materials.full_review_head(value, str(cwd), undelivered="再レビューは未配送。")
    assert isinstance(failed.value, LaunchInputError) is (failure == "empty")
    assert "git rev-parse" in failed.value.next_action


def test_rereview_with_missing_cwd_is_rejected_before_delivery(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ActionableError, match="未配送") as failed:
        continuation_prompt(
            _review_launch("WI", tmp_path),
            instruction="再レビューせよ",
            extra_params={"round": "2", "対象HEAD": "HEAD"},
            cwd=str(tmp_path / "missing"),
        )
    assert delivery_class.classify(failed.value) == delivery_class.REJECTED


def test_review_does_not_start_on_a_head_whose_commit_failed(tmp_path: pathlib.Path) -> None:
    repo = init_repository(tmp_path / "repo")
    (repo / "code").write_text("1", encoding="utf-8")
    head = commit_all(repo, "initial")
    lane = tmp_path / "lane"
    run_git(repo, "worktree", "add", "--quiet", "--detach", str(lane), head)
    (lane / "untracked").write_text("", encoding="utf-8")
    document, inputs = repo / "exec-review.subagent.md", {"対象HEAD": head}
    assert launch_requests_materials.prepare_exec_review_head(document, inputs, str(lane)) == inputs
    for tree in (lane, repo):
        (tree / "code").write_text("2", encoding="utf-8")
    with pytest.raises(LaunchInputError, match="コミットしていない変更がある"):
        launch_requests_materials.prepare_exec_review_head(document, inputs, str(lane))
    assert launch_requests_materials.prepare_exec_review_head(document, inputs, str(repo)) == inputs


@pytest.mark.parametrize(("code", "stopped"), [(0, False), (1, True), (2, False)])
def test_review_asks_the_project_whether_the_head_passed_its_check(
    tmp_path: pathlib.Path, code: int, stopped: bool, caplog: pytest.LogCaptureFixture
) -> None:
    repo = init_repository(tmp_path)
    (repo / "check.py").write_text(f"import sys\nprint('検査が失敗した', sys.argv[1])\nsys.exit({code})\n", encoding="utf-8")
    command = json.dumps([sys.executable, "check.py"])
    (repo / "pyproject.toml").write_text(f"[tool.agent-toolkit.exec-review]\nhead-check = {command}\n", encoding="utf-8")
    head = commit_all(repo, "initial")
    launch = _review_launch("WI", tmp_path)
    params = {"round": "2", "対象HEAD": head}
    if stopped:
        with pytest.raises(LaunchInputError, match=f"検査が失敗した {head}.*未配送"):
            continuation_prompt(launch, instruction="再レビューせよ", extra_params=params, cwd=str(repo))
    else:
        assert head in continuation_prompt(launch, instruction="再レビューせよ", extra_params=params, cwd=str(repo))
    warnings = [
        record.message for record in caplog.records if record.levelno == logging.WARNING and "head-check" in record.message
    ]
    if code == 2:
        assert any("returncode=2" in message and "検査が失敗した" in message for message in warnings)
    else:
        assert not warnings


def _review_launch(basis: str, tmp_path: pathlib.Path) -> str:
    role = task_documents.find_role_document(plugin_root.SERVER_PLUGIN_ROOT, "exec-review.subagent.md")
    assert role is not None
    material = "WI記録: 記録なし" if basis == "WI" else f"計画: {tmp_path / 'plan.md'}"
    return f"{task_documents.task_prompt_header(role)}\n入力:\nレビュー基準: {basis}\n{material}\n"


@pytest.mark.parametrize("basis", ["WI", "計画"])
@pytest.mark.parametrize("form", ["instruction", "prompt"])
def test_rereview_round_is_checked_without_a_review_table(tmp_path: pathlib.Path, basis: str, form: str) -> None:
    launch = _review_launch(basis, tmp_path)

    def send(value: str) -> str:
        if form == "prompt":
            return continuation_prompt(launch, prompt=f"再レビューせよ\nround: {value}")
        return continuation_prompt(launch, instruction="再レビューせよ", extra_params={"round": value})

    for value in ("not-an-int", "0", "-1", "1.5"):
        with pytest.raises(LaunchInputError, match="roundは1以上の整数") as failed:
            send(value)
        assert delivery_class.classify(failed.value) == delivery_class.REJECTED
    assert send("2") == "再レビューせよ\nround: 2"


def _reader_repository(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str, str]:
    repository = init_repository(
        tmp_path / "repo", files={"guide.md": "旧本文\n", "docs/second.md": "旧本文\n"}, commit_message="比較元"
    )
    base = git_output(repository, "rev-parse", "HEAD")
    for name in ("guide.md", "docs/second.md"):
        (repository / name).write_text("現行本文\n", encoding="utf-8")
    return repository, base, commit_all(repository, "本文を更新")


async def _delivered_reader_inputs(
    monkeypatch: pytest.MonkeyPatch, cwd: pathlib.Path, params: dict[str, str]
) -> tuple[dict[str, str], str]:
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "reader", "status": "running", "label": "reader"}))
    manager_conversation.use(monkeypatch, manager)
    await agent_operations.start(str(cwd), subagent_md_path="reader-fit-review", extra_params=params)
    manager.start.assert_awaited_once()
    prompt = manager.start.await_args.args[1]
    return task_documents.task_prompt_inputs(prompt), prompt


@pytest.mark.parametrize(
    "form",
    [
        "patch",
        "prose",
        "broken-json",
        "json-file",
        "material-list",
        "description",
        "screen-path",
        "placeholder",
        "relative-path",
        "omitted",
        "findings-prose",
    ],
)
@pytest.mark.asyncio
async def test_reader_fit_starts_with_any_wording_and_delivers_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    params = _observed_input_params("reader-fit-review.subagent.md", tmp_path)
    artifacts = [tmp_path / "guide.md", tmp_path / "second.md"]
    for path in artifacts:
        path.write_text("現行本文\n", encoding="utf-8")
    patch = tmp_path / "今回の 差分.patch"
    patch.write_text("別のバージョンの差分\n", encoding="utf-8")
    params |= {"成果物": json.dumps([str(path) for path in artifacts]), "レビュー種別": "2回目の再レビュー"}
    params.pop("比較資料", None)
    comparison = {
        "patch": str(patch),
        "prose": f"`{patch}`の「概要」と、{artifacts[0]}:1、{artifacts[1]}の冒頭を見る",
        "broken-json": '{"今回差分": ' + f"{patch.parent}",
        "json-file": json.dumps({"今回差分": str(patch)}, ensure_ascii=False),
        "material-list": json.dumps([{"比較元本文": "新規", "今回差分": "全文", "現行本文": str(artifacts[0])}]),
        "description": "設定保存節を書き直した",
        "screen-path": "画面の/settings/hostsと、/api/versionsの説明",
        "relative-path": '{"paths": ["agent-toolkit/bin/atk"]}ほか、src/lib/utils.tsと~/lib/a.md、'
        "`<対象worktree>/bin/atk`、@/lib/utils.ts、{root}/lib/x.pyの説明",
        "placeholder": f"{tmp_path}/lane-<番号>/*.mdを見る",
    }.get(form)
    if comparison is not None:
        params["比較資料"] = comparison
    if form == "findings-prose":
        params["未解決事項"] = f"{patch}（前回指摘2件。範囲はsecond.md）"

    inputs, _ = await _delivered_reader_inputs(monkeypatch, tmp_path, params)

    assert json.loads(inputs["成果物"]) == [str(path) for path in artifacts]
    assert inputs.get("比較資料") == comparison
    assert inputs["修正範囲"] == params["修正範囲"]


@pytest.mark.parametrize("form", ["range", "reversed-prose", "object", "scope-only", "head"])
@pytest.mark.asyncio
async def test_reader_fit_materials_are_built_from_two_commits(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    repository, base, head = _reader_repository(tmp_path)
    params = _observed_input_params("reader-fit-review.subagent.md", tmp_path)
    artifacts = [repository / "guide.md", repository / "docs/second.md"]
    params |= {"成果物": "\n".join(map(str, artifacts)), "修正範囲": "全文"}
    params.pop("比較資料", None)
    if form == "scope-only":
        params["修正範囲"] = f"{base[:12]}..{head[:12]}"
    else:
        params["比較資料"] = {
            "range": f"{base}..{head}",
            "reversed-prose": f"対象は{head[:10]}、比較元は{base[:10]}。1節だけを見る",
            "object": json.dumps({"repository": str(repository), "base": base, "head": head, "paths": ["guide.md"]}),
            "head": f"{base[:9]}..HEAD",
        }[form]

    inputs, prompt = await _delivered_reader_inputs(monkeypatch, repository, params)

    saved = json.loads(inputs["比較資料"])
    assert json.loads(inputs["成果物"]) == [row["現行本文"] for row in saved]
    assert len(saved) == 2
    for row in saved:
        assert pathlib.Path(row["比較元本文"]).read_text(encoding="utf-8") == "旧本文\n"
        assert pathlib.Path(row["現行本文"]).read_text(encoding="utf-8") == "現行本文\n"
        assert "-旧本文\n+現行本文\n" in pathlib.Path(row["今回差分"]).read_text(encoding="utf-8")
    assert f"（比較元: {base}、対象コミット: {head}）" in inputs["修正範囲"]
    assert ("1節だけを見る" in prompt) is (form == "reversed-prose")


@pytest.mark.parametrize("obstacle", ["uncommitted", "one-commit", "unknown-commit", "listed-commits", "commit-and-worktree"])
@pytest.mark.asyncio
async def test_reader_fit_does_not_guess_a_version(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, obstacle: str
) -> None:
    repository, base, head = _reader_repository(tmp_path)
    if obstacle == "uncommitted":
        (repository / "guide.md").write_text("未コミットの本文\n", encoding="utf-8")
    comparison = {
        "one-commit": base,
        "unknown-commit": f"{base}..{'f' * 40}",
        "listed-commits": f"commit {base[:10]}と{head[:10]}がこの文書へ加えた差分だけ",
        "commit-and-worktree": f"commit {base[:10]} の節。HEADは作業ツリー",
    }.get(obstacle, f"{base}..{head}")
    params = _observed_input_params("reader-fit-review.subagent.md", tmp_path)
    params |= {"成果物": str(repository / "guide.md"), "比較資料": comparison}

    inputs, _ = await _delivered_reader_inputs(monkeypatch, repository, params)

    assert inputs["成果物"] == str(repository / "guide.md")
    assert inputs["比較資料"] == comparison


@pytest.mark.parametrize(
    ("field", "form"),
    [
        ("成果物", "{missing}"),
        ("成果物", "作業ツリーの全文書"),
        ("比較資料", "{missing}"),
        ("比較資料", "差分は{missing}にある"),
        ("比較資料", '["{missing}"]'),
        ("未解決事項", "{missing}（2件）"),
    ],
)
@pytest.mark.asyncio
async def test_reader_fit_rejects_only_paths_that_do_not_exist(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, field: str, form: str
) -> None:
    params = _observed_input_params("reader-fit-review.subagent.md", tmp_path)
    missing = tmp_path / "missing.patch"
    params[field] = form.replace("{missing}", missing.as_posix())
    manager = TaskManager(start=AsyncMock())
    manager_conversation.use(monkeypatch, manager)

    with pytest.raises(LaunchInputError) as raised:
        await agent_operations.start(str(tmp_path), subagent_md_path="reader-fit-review", extra_params=params)

    message = _actionable_message(raised.value)
    assert field in message and "再発行" in message
    assert ("missing.patch" in message) is ("{missing}" in form)
    manager.start.assert_not_awaited()


@pytest.mark.parametrize(
    ("role", "field"),
    [
        ("external-write-review", "文面ファイル"),
        ("external-write-review", "根拠の所在"),
        ("bulk-replace-review", "差分ファイル"),
    ],
)
@pytest.mark.asyncio
async def test_start_rejects_missing_explore_materials_and_accepts_repair(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, role: str, field: str
) -> None:
    params = _observed_input_params(f"{role}.subagent.md", tmp_path)
    params[field] = str(tmp_path / "saved material.md")
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "explorer", "status": "running", "label": "explorer"}))
    manager_conversation.use(monkeypatch, manager)
    with pytest.raises(ActionableError) as raised:
        await agent_operations.start(str(tmp_path), subagent_md_path=role, extra_params=params)
    assert field in str(raised.value)
    assert "再発行" in _actionable_message(raised.value)
    manager.start.assert_not_awaited()

    pathlib.Path(params[field]).write_text("保存済み資料\n", encoding="utf-8")
    await agent_operations.start(str(tmp_path), subagent_md_path=role, extra_params=params)
    manager.start.assert_awaited_once()


@pytest.mark.parametrize("json_array", [False, True])
@pytest.mark.asyncio
async def test_start_checks_all_external_evidence_files(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, json_array: bool
) -> None:
    params = _observed_input_params("external-write-review.subagent.md", tmp_path)
    first = tmp_path / "diff.patch"
    second = tmp_path / "CI result.txt"
    third = tmp_path / "additional.txt"
    params["根拠の所在"] = (
        json.dumps([str(first), str(second), str(third)])
        if json_array
        else f"`{first}`（commit `abc123`）\n`{second}`（run ID `123`）\n`{third}`"
    )
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "review", "status": "running", "label": "review"}))
    manager_conversation.use(monkeypatch, manager)
    with pytest.raises(ActionableError) as rejected:
        await agent_operations.start(str(tmp_path), subagent_md_path="external-write-review", extra_params=params)
    assert str(second) in str(rejected.value)
    assert str(third) in str(rejected.value)
    manager.start.assert_not_awaited()

    second.write_text("成功したCIの保存結果\n", encoding="utf-8")
    third.write_text("追加の証拠\n", encoding="utf-8")
    await agent_operations.start(str(tmp_path), subagent_md_path="external-write-review", extra_params=params)
    manager.start.assert_awaited_once()


@pytest.mark.parametrize("kind", ["identifiers", "mixed", "single"])
@pytest.mark.asyncio
async def test_start_accepts_external_evidence_identifiers(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    params = _observed_input_params("external-write-review.subagent.md", tmp_path)
    evidence = tmp_path / "記録.txt"
    evidence.write_text("観測済み\n", encoding="utf-8")
    identifier = f"記録1（取得先: {evidence}）"
    items = [identifier, "GitHub Actions run 123 (ak110/dotfiles)"]
    if kind == "mixed":
        items.append(str(evidence))
    params["根拠の所在"] = identifier if kind == "single" else json.dumps(items, ensure_ascii=False)
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "review", "status": "running", "label": "review"}))
    manager_conversation.use(monkeypatch, manager)
    await agent_operations.start(str(tmp_path), subagent_md_path="external-write-review", extra_params=params)
    manager.start.assert_awaited_once()
    launched = manager.start.call_args.kwargs["startup_inputs"]["根拠の所在"]
    locator = launched if kind == "single" else json.loads(launched)[0]
    assert locator == identifier
    source = pathlib.Path(locator.removeprefix("記録1（取得先: ").removesuffix("）"))
    assert source.read_text(encoding="utf-8") == "観測済み\n"


@pytest.mark.parametrize("scope", [None, "今回の影響先: 参照元C"])
@pytest.mark.asyncio
async def test_reader_git_materials_continuation_keeps_previous_scope(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, scope: str | None
) -> None:
    params = _observed_input_params("reader-fit-review.subagent.md", tmp_path)
    repository = init_repository(tmp_path / "repo", files={"guide.md": "旧本文\n"}, commit_message="比較元")
    base = git_output(repository, "rev-parse", "HEAD")
    (repository / "guide.md").write_text("現行本文\n", encoding="utf-8")
    head = commit_all(repository, "本文を更新")
    params.update(
        {
            "成果物": str(repository / "guide.md"),
            "修正範囲": "初回の影響先: 参照元A・B",
            "未解決事項": "なし",
            "比較資料": json.dumps({"repository": str(repository), "base": base, "head": head, "paths": ["guide.md"]}),
        }
    )
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "reader", "status": "running", "label": "reader"}))
    manager_conversation.use(monkeypatch, manager)
    await agent_operations.start(str(repository), subagent_md_path="reader-fit-review", extra_params=params)
    prompt = manager.start.await_args.args[1]
    (repository / "guide.md").write_text("再修正\n", encoding="utf-8")
    rereviewed = commit_all(repository, "再修正")
    updates = {
        "成果物": str(repository / "guide.md"),
        "比較資料": json.dumps({"repository": str(repository), "base": head, "head": rereviewed, "paths": ["guide.md"]}),
        "レビュー種別": "再レビュー",
    }
    if scope is not None:
        updates["修正範囲"] = scope

    followup = continuation_prompt(prompt, instruction="対象を更新して再レビューせよ", extra_params=updates)

    several = continuation_prompt(
        prompt,
        instruction="対象を更新して再レビューせよ",
        extra_params={"成果物": f"{repository / 'guide.md'}\n{pathlib.Path(__file__)}"},
    )
    assert json.dumps([str(repository / "guide.md"), str(pathlib.Path(__file__))], ensure_ascii=False) in several

    expected = scope if scope is not None else "前回の修正範囲の影響先を引き継ぐ"
    assert f"修正範囲: {expected}（比較元: {head}、対象コミット: {rereviewed}）" in followup.splitlines()


@pytest.mark.parametrize("compared", [True, False])
@pytest.mark.asyncio
async def test_reader_rereview_without_targets_reads_the_current_text_of_the_previous_ones(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, compared: bool
) -> None:
    def sent(body: str) -> dict[str, str]:
        return task_documents.parse_named_inputs(body.splitlines()[1:])

    repository = init_repository(tmp_path / "repo", files={"guide.md": "旧\n", "other.md": "旧\n"}, commit_message="比較元")
    commits = [git_output(repository, "rev-parse", "HEAD")]
    for text in ("初回\n", "2回目\n", "3回目\n"):
        for name in ("guide.md", "other.md"):
            (repository / name).write_text(text, encoding="utf-8")
        commits.append(commit_all(repository, text.strip()))
    params = _observed_input_params("reader-fit-review.subagent.md", tmp_path)
    params.update({"成果物": str(repository / "guide.md"), "修正範囲": "全文", "未解決事項": "なし"})
    run_git(repository, "checkout", "-q", commits[1])
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "reader", "status": "running", "label": "reader"}))
    manager_conversation.use(monkeypatch, manager)
    started = {**params, "比較資料": f"{commits[0]}..{commits[1]}"}
    await agent_operations.start(str(repository), subagent_md_path="reader-fit-review", extra_params=started)
    prompt = manager.start.await_args.args[1]
    assert str(repository / "guide.md") not in task_documents.task_prompt_inputs(prompt)["成果物"]

    def rereview(older: int, followups: tuple[str, ...] = (), **updates: str) -> str:
        run_git(repository, "checkout", "-q", commits[older + 1])
        if compared:
            updates["比較資料"] = f"{commits[older]}..{commits[older + 1]}"
        instruction = "対象を更新して再レビューせよ"
        return continuation_prompt(prompt, instruction=instruction, extra_params=updates, followups=followups)

    second = rereview(1)
    (target,) = launch_requests_materials.reader_fit_targets(sent(second)["成果物"])
    assert target.endswith("guide.md") and pathlib.Path(target).read_text(encoding="utf-8") == "2回目\n"
    assert ("比較資料" in sent(second)) is compared

    replaced = rereview(1, 成果物=str(repository / "other.md"))
    third = rereview(2, (replaced, "自由な追送"))
    (target,) = launch_requests_materials.reader_fit_targets(sent(third)["成果物"])
    assert target.endswith("other.md") and pathlib.Path(target).read_text(encoding="utf-8") == "3回目\n"


def test_reader_rereview_without_any_previous_target_asks_for_it(tmp_path: pathlib.Path) -> None:
    role = task_documents.require_role_document(plugin_root.SERVER_PLUGIN_ROOT, "reader-fit-review")
    launch = f"{task_documents.task_prompt_header(role)}\n\n入力:\n種別: 人が読む文書"
    with pytest.raises(LaunchInputError, match="定型の指示に要る入力がありません: 成果物") as failed:
        continuation_prompt(launch, instruction="対象を更新して再レビューせよ", extra_params={}, cwd=str(tmp_path))
    assert "成果物=<成果物>" in failed.value.next_action


@pytest.mark.parametrize("given", [(), ("スレッド全文",), ("過去の要求",), ("スレッド全文", "過去の要求")])
@pytest.mark.asyncio
async def test_uwi_question_review_needs_past_requests_with_a_thread(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, given: tuple[str, ...]
) -> None:
    params = {"原稿": "/tmp/draft.md", "根拠の所在": "なし", **dict.fromkeys(given, "20261231-000000-000.md")}
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "review", "status": "running", "label": "review"}))
    manager_conversation.use(monkeypatch, manager)
    start = agent_operations.start(str(tmp_path), subagent_md_path="uwi-question-review", extra_params=params)
    if given == ("スレッド全文",):
        with pytest.raises(LaunchInputError, match="過去の要求") as failed:
            await start
        assert "スレッド全文=" in failed.value.next_action and "過去の要求=" in failed.value.next_action
        manager.start.assert_not_awaited()
    else:
        await start
        manager.start.assert_awaited_once()


@pytest.mark.parametrize(
    "template",
    [
        "{path}を見る",
        "{path}:12-15",
        "{path}#節",
        "{path}。",
        "記録は{path}。次を見る",
        "「{path}」",
        "{path}，{path}",
        "{path}.",
        "{path} を見る",
        "{path}(2節)",
    ],
)
def test_material_path_ends_before_japanese_punctuation(tmp_path: pathlib.Path, template: str) -> None:
    material = tmp_path / "material.md"
    material.write_text("本文\n", encoding="utf-8")

    paths = launch_requests_materials.material_paths("成果物", template.format(path=material))

    assert set(paths) == {material}


_SIMILAR_NAMES = [
    ("report.md.bak", "report.md"),
    ("report.md~", "report.md"),
    ("報告書.md", "報告"),
    ("報告の控え.md", "報告"),
    ("report final.md", "report"),
    ("report.md old.md", "report.md"),
    ("report.md 控え.txt", "report.md"),
    ("report.md の控え.md", "report.md"),
    ("report.mdの控え.md", "report.md"),
    ("report.md（控え）.md", "report.md"),
    ("report(1).md", "report"),
    ("報告（控え）.md", "報告"),
    ("設計、案.md", "設計"),
]


@pytest.mark.skipif(os.name == "nt", reason="ドライブ付きの絶対パスは、行の全体を1つの名前として読む")
@pytest.mark.parametrize("form", ["{path}", '["{path}"]', "`{path}`を見る"])
@pytest.mark.parametrize(("shown", "similar"), _SIMILAR_NAMES)
def test_a_missing_material_is_not_replaced_by_a_similar_name(
    tmp_path: pathlib.Path, shown: str, similar: str, form: str
) -> None:
    (tmp_path / similar).write_text("別の資料\n", encoding="utf-8")
    value = form.format(path=tmp_path / shown)

    for check in (launch_requests_materials.material_paths, launch_requests_materials.check_shown_paths):
        with pytest.raises(LaunchInputError) as raised:
            check("成果物", value)
        assert str(tmp_path / shown) in str(raised.value)

    (tmp_path / shown).write_text("示した資料\n", encoding="utf-8")
    assert launch_requests_materials.material_paths("成果物", value) == [tmp_path / shown]


@pytest.mark.skipif(os.name == "nt", reason="ドライブ付きの絶対パスは、行の全体を1つの名前として読む")
@pytest.mark.parametrize("form", ["{path}", '["{path}"]', "{path}を見る", "{path} を見る"])
@pytest.mark.parametrize(
    ("shown", "similar"),
    [
        ("lane-54", "lane-5"),
        ("session-123", "session-12"),
        ("plan2.md", "plan"),
        ("plans", "plan"),
        ("plan.md", "plan"),
        ("plan(1).md", "plan"),
        ("work-old", "work"),
        ("work_old", "work"),
    ],
)
def test_a_missing_material_is_not_replaced_by_a_similar_directory(
    tmp_path: pathlib.Path, shown: str, similar: str, form: str
) -> None:
    (tmp_path / similar).mkdir()
    value = form.format(path=tmp_path / shown)

    for check in (launch_requests_materials.material_paths, launch_requests_materials.check_shown_paths):
        with pytest.raises(LaunchInputError) as raised:
            check("成果物", value)
        assert str(tmp_path / shown) in str(raised.value)

    (tmp_path / shown).mkdir()
    assert launch_requests_materials.check_shown_paths("成果物", value) == [tmp_path / shown]


@pytest.mark.parametrize("continuation", [False, True])
def test_reader_materials_reject_a_missing_name_with_a_similar_file(tmp_path: pathlib.Path, continuation: bool) -> None:
    (tmp_path / "report.md").write_text("別の資料\n", encoding="utf-8")
    with pytest.raises(LaunchInputError, match=r"report\.md\.bak"):
        launch_requests_materials.prepare_reader_materials(
            {"成果物": str(tmp_path / "report.md.bak")}, continuation=continuation
        )


@pytest.mark.skipif(os.name == "nt", reason="ドライブ付きの絶対パスは、行の全体を1つの名前として読む")
@pytest.mark.parametrize(
    ("shown", "similar"),
    [
        ("報告書.md", "報告"),
        ("報告の控え.md", "報告"),
        ("報告（控え）.md", "報告"),
        ("report(1).md", "report"),
        ("report.md（控え）.md", "report.md"),
        ("report.md.bak", "report.md"),
    ],
)
def test_a_missing_name_in_prose_is_not_replaced_by_a_similar_file(tmp_path: pathlib.Path, shown: str, similar: str) -> None:
    (tmp_path / similar).write_text("別の資料\n", encoding="utf-8")
    with pytest.raises(LaunchInputError) as raised:
        launch_requests_materials.check_shown_paths("比較資料", f"{tmp_path / shown}を見る")
    assert str(tmp_path / shown) in str(raised.value)


@pytest.mark.parametrize(
    ("shown", "tail"),
    [
        ("work", "配下の差分"),
        ("work", "内のファイル"),
        ("work", "以下"),
        ("work", "直下"),
        ("work", "のdesign.md"),
        ("work", " 変更 app.py"),
        ("work", "（app.pyを含む）"),
        ("Makefile", "参照"),
        ("Makefile", "参照。app.pyも見る"),
        ("a.md", "(b.mdを参照)"),
        ("a.md", "の説明をb.mdへ移す"),
        ("a.md", " 変更 design.md"),
        ("a.md", " see b.md"),
        ("a.md", "とb.mdの差"),
        ("a.md", "、b.md"),
    ],
)
def test_prose_after_an_existing_path_is_accepted(tmp_path: pathlib.Path, shown: str, tail: str) -> None:
    (tmp_path / "work").mkdir()
    for name in ("Makefile", "a.md"):
        (tmp_path / name).write_text("本文\n", encoding="utf-8")

    assert launch_requests_materials.check_shown_paths("比較資料", f"{tmp_path / shown}{tail}") == [tmp_path / shown]
