"""`_agents_server/launch_requests.py`の振る舞いを検証する。"""

from __future__ import annotations

import difflib

# テストでは共有状態とバックエンドの内部境界も直接検証する。
import json
import pathlib
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import launch_requests_materials, mcp_tools
from agent_toolkit._agents_server.launch_requests_continuation import continuation_prompt
from agent_toolkit._agents_server.session_errors import LaunchInputError
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.agents_server_support import _actionable_message, _observed_input_params
from agent_toolkit._testing.git_repository import commit_all, git_output, init_repository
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


@pytest.mark.parametrize("review_kind", ["初回レビュー", "再レビュー", "引き継ぎ再レビュー"])
@pytest.mark.parametrize("external", [False, True])
@pytest.mark.asyncio
async def test_start_accepts_saved_reader_materials(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, review_kind: str, external: bool
) -> None:
    params = _observed_input_params("reader-fit-review.subagent.md", tmp_path)
    current = tmp_path / ("回答 下書き.md" if external else "guide.md")
    findings = tmp_path / "findings.md"
    findings.write_text("前回指摘と応答・検証証拠\n", encoding="utf-8")
    params.update(
        {
            "成果物": str(current),
            "レビュー種別": review_kind,
            "比較資料": json.dumps(_saved_reader_materials(tmp_path, current), ensure_ascii=False),
            "未解決事項": str(findings),
        }
    )
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "reader", "status": "running", "label": "reader"}))
    monkeypatch.setattr(mcp_tools, "_MANAGER", manager)

    response = await mcp_tools.start(str(tmp_path), subagent_md_path="reader-fit-review", extra_params=params)

    assert response["session_id"] == "reader"
    manager.start.assert_awaited_once()


@pytest.mark.parametrize(
    "defect", [None, "missing", "extra", "duplicate", "unreadable", "mismatch", "new-rereview", "no-array"]
)
@pytest.mark.asyncio
async def test_public_start_reader_material_collection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, defect: str | None
) -> None:
    params = _observed_input_params("reader-fit-review.subagent.md", tmp_path)
    paths = [tmp_path / "guide.md", tmp_path / "second.md"]
    materials = [_saved_reader_materials(tmp_path, path) for path in paths]
    params["成果物"] = json.dumps([str(path) for path in paths])
    if defect == "missing":
        materials.pop()
    elif defect == "extra":
        extra = tmp_path / "extra.md"
        extra.write_text("対象外\n", encoding="utf-8")
        materials.append({**materials[0], "現行本文": str(extra)})
    elif defect == "duplicate":
        materials[1] = materials[0]
    elif defect == "unreadable":
        materials[1]["今回差分"] = str(tmp_path / "missing.patch")
    elif defect == "mismatch":
        materials[1]["現行本文"] = materials[1]["比較元本文"]
    elif defect == "new-rereview":
        params.update({"レビュー種別": "再レビュー", "未解決事項": "なし"})
        materials[1].update({"比較元本文": "新規", "今回差分": "全文"})
    params["比較資料"] = json.dumps(materials[0] if defect == "no-array" else materials, ensure_ascii=False)
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "reader", "status": "running", "label": "reader"}))
    monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
    if defect:
        with pytest.raises(ActionableError) as raised:
            await mcp_tools.start(str(tmp_path), subagent_md_path="reader-fit-review", extra_params=params)
        assert "再発行" in _actionable_message(raised.value)
        manager.start.assert_not_awaited()
    else:
        assert (await mcp_tools.start(str(tmp_path), subagent_md_path="reader-fit-review", extra_params=params))[
            "session_id"
        ] == "reader"
        manager.start.assert_awaited_once()


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.asyncio
async def test_start_accepts_new_reader_artifact_full_text(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    params = _observed_input_params("reader-fit-review.subagent.md", tmp_path)
    params["修正範囲"] = "新規文書。全文が差分"
    if not legacy:
        params["比較資料"] = json.dumps(
            {"比較元本文": "新規", "今回差分": "全文", "現行本文": str(tmp_path / "guide.md")}, ensure_ascii=False
        )
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "reader", "status": "running", "label": "reader"}))
    monkeypatch.setattr(mcp_tools, "_MANAGER", manager)

    await mcp_tools.start(str(tmp_path), subagent_md_path="reader-fit-review", extra_params=params)

    manager.start.assert_awaited_once()


def _saved_reader_materials(
    root: pathlib.Path, current: pathlib.Path, *, before_text: str = "旧本文\n", current_text: str = "現行本文\n"
) -> dict[str, str]:
    current.write_text(current_text, encoding="utf-8")
    before = root / f"{current.stem}-before.md"
    before.write_text(before_text, encoding="utf-8")
    patch = root / f"{current.stem}.patch"
    patch.write_text(
        "".join(
            difflib.unified_diff(
                before_text.splitlines(keepends=True),
                current_text.splitlines(keepends=True),
                f"a/{current.name}",
                f"b/{current.name}",
            )
        ),
        encoding="utf-8",
    )
    return {"比較元本文": str(before), "今回差分": str(patch), "現行本文": str(current)}


@pytest.mark.parametrize("defect", ["other-artifact", "scope-as-full", "stale-current", "described-findings"])
@pytest.mark.asyncio
async def test_reader_fit_start_rejects_mismatched_materials(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, defect: str
) -> None:
    params = _observed_input_params("reader-fit-review.subagent.md", tmp_path)
    current = tmp_path / "guide.md"
    materials = _saved_reader_materials(tmp_path, current, before_text="一\n二\n三\n", current_text="一\n改\n三\n")
    findings = tmp_path / "findings.md"
    findings.write_text("前回指摘\n", encoding="utf-8")
    params.update({"成果物": str(current), "レビュー種別": "再レビュー", "未解決事項": str(findings)})
    if defect == "other-artifact":
        other = _saved_reader_materials(
            tmp_path, tmp_path / "other.md", before_text="一\n二\n三\n", current_text="一\n改\n三\n"
        )
        current.write_text("一\n改\n三\n", encoding="utf-8")
        materials["今回差分"] = other["今回差分"]
    elif defect == "scope-as-full":
        pathlib.Path(materials["今回差分"]).write_text("--- a/guide.md\n+++ b/guide.md\n@@\n-二\n+改\n", encoding="utf-8")
    elif defect == "stale-current":
        current.write_text("一\n未commitの別の版\n三\n", encoding="utf-8")
    else:
        params["未解決事項"] = f"{findings}（前回指摘2件。修正範囲はsecond.md）"
    params["比較資料"] = json.dumps(materials, ensure_ascii=False)
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "unexpected", "status": "running", "label": "reader"}))
    monkeypatch.setattr(mcp_tools, "_MANAGER", manager)

    with pytest.raises(ActionableError) as raised:
        await mcp_tools.start(str(tmp_path), subagent_md_path="reader-fit-review", extra_params=params)

    message = _actionable_message(raised.value)
    assert "再発行" in message
    expected = {"other-artifact": "異なる成果物", "scope-as-full": "判定範囲差分", "stale-current": "現行本文と一致しない"}
    assert expected.get(defect, "説明は保存物へ書く") in message
    manager.start.assert_not_awaited()


@pytest.mark.parametrize("defect", ["outside-paths", "other-artifact"])
@pytest.mark.asyncio
async def test_reader_fit_start_rejects_git_scope_not_matching_paths(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, defect: str
) -> None:
    params = _observed_input_params("reader-fit-review.subagent.md", tmp_path)
    repository = init_repository(tmp_path / "repo", files={"guide.md": "旧本文\n"}, commit_message="比較元")
    base = git_output(repository, "rev-parse", "HEAD")
    (repository / "guide.md").write_text("現行本文\n", encoding="utf-8")
    head = commit_all(repository, "本文を更新")
    scope = tmp_path / "scope.diff"
    target = "other.md"
    scope.write_text(f"--- a/{target}\n+++ b/{target}\n@@\n-旧\n+新\n", encoding="utf-8")
    key = "other.md" if defect == "outside-paths" else "guide.md"
    comparison = {
        "repository": str(repository),
        "base": base,
        "head": head,
        "paths": ["guide.md"],
        "判定範囲差分": {key: str(scope)},
    }
    params.update({"成果物": str(repository / "guide.md"), "比較資料": json.dumps(comparison, ensure_ascii=False)})
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "unexpected", "status": "running", "label": "reader"}))
    monkeypatch.setattr(mcp_tools, "_MANAGER", manager)

    with pytest.raises(ActionableError) as raised:
        await mcp_tools.start(str(repository), subagent_md_path="reader-fit-review", extra_params=params)

    assert "判定範囲差分" in _actionable_message(raised.value)
    manager.start.assert_not_awaited()


@pytest.mark.parametrize("form", ["single", "scope", "collection", "legacy", "external", "git", "git-scope"])
@pytest.mark.asyncio
async def test_reader_fit_start_accepts_consistent_material_forms(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    params = _observed_input_params("reader-fit-review.subagent.md", tmp_path)
    cwd = tmp_path
    scope = tmp_path / "guide-scope.diff"
    if form in {"git", "git-scope"}:
        repository = init_repository(tmp_path / "repo", files={"guide.md": "旧本文\n"}, commit_message="比較元")
        base = git_output(repository, "rev-parse", "HEAD")
        (repository / "guide.md").write_text("現行本文\n", encoding="utf-8")
        head = commit_all(repository, "本文を更新")
        comparison: Any = {"repository": str(repository), "base": base, "head": head, "paths": ["guide.md"]}
        params["未解決事項"] = "なし"
        if form == "git-scope":
            scope.write_text("", encoding="utf-8")
            comparison["判定範囲差分"] = {"guide.md": str(scope)}
            findings = tmp_path / "findings.md"
            findings.write_text("未解決の指摘\n", encoding="utf-8")
            params["未解決事項"] = str(findings)
        params["成果物"] = str(repository / "guide.md")
        cwd = repository
    elif form == "collection":
        paths = [tmp_path / "guide.md", tmp_path / "second.md"]
        comparison = [_saved_reader_materials(tmp_path, path) for path in paths]
        params["成果物"] = json.dumps([str(path) for path in paths])
    elif form == "external":
        current = tmp_path / "回答 下書き.md"
        comparison = _saved_reader_materials(tmp_path, current)
        patch = pathlib.Path(comparison["今回差分"])
        patch.write_text(
            patch.read_text(encoding="utf-8")
            .replace(f"--- a/{current.name}", f"--- {comparison['比較元本文']}\t2026-10-19 00:00:00")
            .replace(f"+++ b/{current.name}", f"+++ {current}\t2026-10-19 00:00:00"),
            encoding="utf-8",
        )
        params["成果物"] = str(current)
    else:
        current = tmp_path / "guide.md"
        comparison = _saved_reader_materials(tmp_path, current)
        params["成果物"] = str(current)
        if form == "scope":
            scope.write_text("", encoding="utf-8")
            comparison["判定範囲差分"] = str(scope)
        if form == "legacy":
            params["修正範囲"] = json.dumps([comparison["比較元本文"], comparison["今回差分"]], ensure_ascii=False)
            comparison = None
    if comparison is not None:
        params["比較資料"] = json.dumps(comparison, ensure_ascii=False)
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "reader", "status": "running", "label": "reader"}))
    monkeypatch.setattr(mcp_tools, "_MANAGER", manager)

    response = await mcp_tools.start(str(cwd), subagent_md_path="reader-fit-review", extra_params=params)

    assert response["session_id"] == "reader"
    manager.start.assert_awaited_once()
    if form in {"git", "git-scope"}:
        prompt = manager.start.await_args.args[1]
        assert f"未解決事項: {params['未解決事項']}" in prompt.splitlines()
        updates = {key: value for key, value in params.items() if key in {"成果物", "比較資料", "修正範囲"}}
        updates["レビュー種別"] = "再レビュー"
        followup = continuation_prompt(
            prompt,
            (),
            instruction="対象を更新して再レビューせよ",
            extra_params=updates,
        )
        assert "未解決事項:" not in followup
        with pytest.raises(ActionableError, match="未解決事項"):
            continuation_prompt(
                prompt,
                (),
                instruction="対象を更新して再レビューせよ",
                extra_params={**updates, "未解決事項": "保存先ではない"},
            )
        for delivery in (prompt, followup):
            comparison_line = next(line for line in delivery.splitlines() if line.startswith("比較資料: "))
            (saved,) = json.loads(comparison_line.removeprefix("比較資料: "))
            assert pathlib.Path(saved["比較元本文"]).read_text(encoding="utf-8") == "旧本文\n"
            assert pathlib.Path(saved["現行本文"]).read_text(encoding="utf-8") == "現行本文\n"
            assert "-旧本文\n+現行本文\n" in pathlib.Path(saved["今回差分"]).read_text(encoding="utf-8")
            assert saved.get("判定範囲差分") == (str(scope) if form == "git-scope" else None)


@pytest.mark.parametrize(
    "defect",
    [
        "commit-only",
        "description-only",
        "missing-findings",
        "command-findings",
        "missing-file",
        "directory",
        "invalid-utf8",
        "missing-current",
        "new-rereview",
        "missing-key",
    ],
)
@pytest.mark.asyncio
async def test_start_rejects_reader_material_defects_before_launch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, defect: str
) -> None:
    """比較元・差分・証拠の欠落と参照不能は探索を起動せず補完を案内する。"""
    params = _observed_input_params("reader-fit-review.subagent.md", tmp_path)
    params["レビュー種別"] = "再レビュー"
    params["未解決事項"] = "なし"
    materials = {
        "比較元本文": str(tmp_path / "before.md"),
        "今回差分": str(tmp_path / "diff.patch"),
        "現行本文": str(tmp_path / "guide.md"),
    }
    if defect == "commit-only":
        materials["比較元本文"] = "abc1234"
    elif defect == "description-only":
        materials["今回差分"] = "設定保存節を修正した"
    elif defect == "missing-findings":
        del params["未解決事項"]
    elif defect == "command-findings":
        params["未解決事項"] = "git show HEAD"
    elif defect == "missing-file":
        materials["今回差分"] = str(tmp_path / "missing.patch")
    elif defect == "directory":
        materials["比較元本文"] = str(tmp_path)
    elif defect == "invalid-utf8":
        (tmp_path / "before.md").write_bytes(b"\xff")
    elif defect == "missing-current":
        params["成果物"] = str(tmp_path / "missing.md")
    elif defect == "new-rereview":
        materials.update({"比較元本文": "新規", "今回差分": "全文"})
    elif defect == "missing-key":
        del materials["比較元本文"]
    params["比較資料"] = json.dumps(materials, ensure_ascii=False)
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "unexpected", "status": "running", "label": "reader"}))
    monkeypatch.setattr(mcp_tools, "_MANAGER", manager)

    with pytest.raises(ActionableError) as raised:
        await mcp_tools.start(str(tmp_path), subagent_md_path="reader-fit-review", extra_params=params)

    message = _actionable_message(raised.value)
    assert "保存" in message and "再発行" in message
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
    monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
    with pytest.raises(ActionableError) as raised:
        await mcp_tools.start(str(tmp_path), subagent_md_path=role, extra_params=params)
    assert field in str(raised.value)
    assert "再発行" in _actionable_message(raised.value)
    manager.start.assert_not_awaited()

    pathlib.Path(params[field]).write_text("保存済み資料\n", encoding="utf-8")
    await mcp_tools.start(str(tmp_path), subagent_md_path=role, extra_params=params)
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
    monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
    with pytest.raises(ActionableError) as rejected:
        await mcp_tools.start(str(tmp_path), subagent_md_path="external-write-review", extra_params=params)
    assert str(second) in str(rejected.value)
    assert str(third) in str(rejected.value)
    assert "取得先を添えた識別子" in _actionable_message(rejected.value)
    assert "比較資料" not in _actionable_message(rejected.value)
    manager.start.assert_not_awaited()

    second.write_text("成功したCIの保存結果\n", encoding="utf-8")
    third.write_text("追加の証拠\n", encoding="utf-8")
    await mcp_tools.start(str(tmp_path), subagent_md_path="external-write-review", extra_params=params)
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
    monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
    await mcp_tools.start(str(tmp_path), subagent_md_path="external-write-review", extra_params=params)
    manager.start.assert_awaited_once()
    launched = manager.start.call_args.kwargs["startup_inputs"]["根拠の所在"]
    locator = launched if kind == "single" else json.loads(launched)[0]
    assert locator == identifier
    source = pathlib.Path(locator.removeprefix("記録1（取得先: ").removesuffix("）"))
    assert source.read_text(encoding="utf-8") == "観測済み\n"


@pytest.mark.parametrize("defect", ["no-array", "missing"])
@pytest.mark.asyncio
async def test_reader_material_rejection_shows_git_form(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, defect: str
) -> None:
    params = _observed_input_params("reader-fit-review.subagent.md", tmp_path)
    paths = [tmp_path / "guide.md", tmp_path / "second.md"]
    materials = [_saved_reader_materials(tmp_path, path) for path in paths]
    params["成果物"] = json.dumps([str(path) for path in paths])
    params["比較資料"] = json.dumps(materials[0] if defect == "no-array" else materials[:1], ensure_ascii=False)
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "reader", "status": "running", "label": "reader"}))
    monkeypatch.setattr(mcp_tools, "_MANAGER", manager)

    with pytest.raises(ActionableError) as raised:
        await mcp_tools.start(str(tmp_path), subagent_md_path="reader-fit-review", extra_params=params)

    message = _actionable_message(raised.value)
    assert '{"repository":"<作業ツリーの絶対パス>","base":"<比較元OID>","head":"<現行OID>","paths":[' in message
    manager.start.assert_not_awaited()


@pytest.mark.asyncio
async def test_comparison_saved_as_a_file_is_told_to_pass_the_json_itself(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    params = _observed_input_params("reader-fit-review.subagent.md", tmp_path)
    saved = tmp_path / "materials.json"
    saved.write_text(json.dumps(_saved_reader_materials(tmp_path, tmp_path / "guide.md")), encoding="utf-8")
    params["比較資料"] = str(saved)
    monkeypatch.setattr(mcp_tools, "_MANAGER", TaskManager(start=AsyncMock()))

    with pytest.raises(ActionableError) as raised:
        await mcp_tools.start(str(tmp_path), subagent_md_path="reader-fit-review", extra_params=params)

    message = _actionable_message(raised.value)
    assert "値にはJSON本文を直接渡し、JSON内の各項目に保存物の絶対パスを書いて" in message
    assert "絶対パスで補完" not in message


@pytest.mark.asyncio
async def test_reader_fit_start_accepts_git_form_for_multiple_artifacts(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    params = _observed_input_params("reader-fit-review.subagent.md", tmp_path)
    repository = init_repository(
        tmp_path / "repo", files={"guide.md": "旧本文\n", "docs/second.md": "旧本文\n"}, commit_message="比較元"
    )
    base = git_output(repository, "rev-parse", "HEAD")
    (repository / "guide.md").write_text("現行本文\n", encoding="utf-8")
    (repository / "docs" / "second.md").write_text("現行本文\n", encoding="utf-8")
    head = commit_all(repository, "本文を更新")
    params["成果物"] = json.dumps([str(repository / "guide.md"), str(repository / "docs" / "second.md")])
    params["比較資料"] = json.dumps(
        {"repository": str(repository), "base": base, "head": head, "paths": ["guide.md", "docs/second.md"]},
        ensure_ascii=False,
    )
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "reader", "status": "running", "label": "reader"}))
    monkeypatch.setattr(mcp_tools, "_MANAGER", manager)

    response = await mcp_tools.start(str(repository), subagent_md_path="reader-fit-review", extra_params=params)

    assert response["session_id"] == "reader"
    manager.start.assert_awaited_once()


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
    monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
    await mcp_tools.start(str(repository), subagent_md_path="reader-fit-review", extra_params=params)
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

    followup = continuation_prompt(prompt, (), instruction="対象を更新して再レビューせよ", extra_params=updates)

    expected = scope if scope is not None else "前回の修正範囲の影響先を引き継ぐ"
    assert f"修正範囲: {expected}（比較元: {head}、対象コミット: {rereviewed}）" in followup.splitlines()


@pytest.mark.parametrize("template", ["{path}。", "記録は{path}。次を見る", "「{path}」", "{path}，{path}"])
def test_material_path_ends_before_japanese_punctuation(tmp_path: pathlib.Path, template: str) -> None:
    """資料の値で絶対パスの直後に句点や鉤括弧が続いても、パスだけを読む。  pyfltr: allow-comment"""
    material = tmp_path / "material.md"
    material.write_text("本文\n", encoding="utf-8")

    paths = launch_requests_materials._material_paths("成果物", template.format(path=material))  # noqa: SLF001

    assert set(paths) == {material}
