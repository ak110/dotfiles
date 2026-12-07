import pytest

from agent_toolkit._agents_server import launch_prompts, result_contract, state
from agent_toolkit._common import task_documents

_HEAD = "0" * 40
_SESSIONS = '{"files":{"a.md":{"sessions":["0123abcd"]}},"external":{}}'
_DIRECT = '{"files":{"a.md":{"direct":[{"読者像":"実装担当","判定":"適合","根拠":"本文","証拠":"/r.md"}]}},"external":{}}'
_OMITTED = '{"files":{"a.md":{"omission":"再点検対象なし"}},"external":{}}'
_NOT_LAUNCHED = '{"files":{"a.md":{"sessions":[]}},"external":{}}（起動も直接確認もしていない）'


def _session(tmp_path):
    role = task_documents.require_role_document(launch_prompts.PLUGIN_ROOT, "exec-review")
    prompt = f"次の文書の手順を実行せよ（出所: {role}）。\n"
    return state.SessionState("exec-review", str(tmp_path), prompt=prompt)


def _message(reader: str | None, recurrence: str | None) -> str:
    lines = ["状態: completed", f"レビューHEAD: {_HEAD}", "未解決の指摘数: 0"]
    if reader is not None:
        lines.append(f"読者別探索: {reader}")
    if recurrence is not None:
        lines.append(f"再発防止観点: {recurrence}")
    lines += [f"レビュー開始時点: {_HEAD}", "前回確認版の開始時点: なし", "前回確認版HEAD: なし", "再レビュー: 不要（初回）"]
    return "\n".join(lines) + "\n"


def _reason(tmp_path, message: str) -> str | None:
    return result_contract.invalid_result_reason(_session(tmp_path), {"status": "completed", "agent_message": message})


@pytest.mark.parametrize(
    ("reader", "recurrence"),
    [
        (_SESSIONS, "確認済み（/scan.md）"),
        (_DIRECT, "確認済み（/scan.md）"),
        (_OMITTED, "該当文書なし（rg -l 終了コード1）"),
        ("文章成果物なし", "確認済み（/scan.md）"),
    ],
)
def test_performed_viewpoints_are_accepted(tmp_path, reader, recurrence):
    assert _reason(tmp_path, _message(reader, recurrence)) is None


@pytest.mark.parametrize(
    ("reader", "recurrence", "missing"),
    [
        (_NOT_LAUNCHED, "時間の都合で実施していない。", ("読者別探索", "再発防止観点")),
        (_SESSIONS, None, ("再発防止観点",)),
        (_SESSIONS, "確認済み", ("再発防止観点",)),
        (None, "確認済み（/scan.md）", ("読者別探索",)),
        ('{"files":{},"external":{}}', "確認済み（/scan.md）", ("読者別探索",)),
        ("起動していない", "確認済み（/scan.md）", ("読者別探索",)),
    ],
)
def test_skipped_viewpoints_are_rejected(tmp_path, reader, recurrence, missing):
    reason = _reason(tmp_path, _message(reader, recurrence))
    assert reason is not None
    for name in missing:
        assert name in reason
    for name in {"読者別探索", "再発防止観点"} - set(missing):
        assert name not in reason


def test_original_document_is_checked(tmp_path):
    original = tmp_path / "result.md"
    original.write_text(_message(_NOT_LAUNCHED, None), encoding="utf-8")
    assert _reason(tmp_path, f"状態: completed\n正式原本: {original}\n") is not None
    original.write_text(_message(_SESSIONS, "確認済み（/scan.md）"), encoding="utf-8")
    assert _reason(tmp_path, f"状態: completed\n正式原本: {original}\n") is None


def test_unable_to_continue_is_not_checked(tmp_path):
    message = "続行できない区分: owner_input\n続行できない理由: 観点の文書を取得できない\n"
    assert _reason(tmp_path, message) is None
