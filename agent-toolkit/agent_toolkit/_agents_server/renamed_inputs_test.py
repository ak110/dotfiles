import pathlib
import shutil
from typing import cast

import pytest

from agent_toolkit._agents_server import launch_requests, legacy_service, plugin_root, service_rpc, service_types
from agent_toolkit._common import renamed_fields, runtime_environment, task_documents
from agent_toolkit._common.next_action import ActionableError


def _role_document(root: pathlib.Path, role: str, *, former: bool) -> pathlib.Path:
    """配布物のコピーに役割文書を置く。`former`では入力の名前を改名の前へ戻す。  pyfltr: allow-comment"""
    source = plugin_root.SERVER_PLUGIN_ROOT
    plugin = root / "agent-toolkit"
    shutil.copytree(source / ".claude-plugin", plugin / ".claude-plugin", dirs_exist_ok=True)
    original = task_documents.require_role_document(source, role)
    text = original.read_text(encoding="utf-8")
    if former:
        for name, old in renamed_fields.FORMER_NAMES.items():
            text = text.replace(name, old)
    document = plugin / original.relative_to(source)
    document.parent.mkdir(parents=True, exist_ok=True)
    document.write_text(text, encoding="utf-8")
    return document


@pytest.mark.parametrize("former_document", [False, True])
@pytest.mark.parametrize("former_input", [False, True])
def test_start_accepts_either_name_for_either_role_document(tmp_path, former_document: bool, former_input: bool) -> None:
    material = tmp_path / "資料.md"
    material.write_text("# 資料\n", encoding="utf-8")
    names = ("要求の全文", "調査の記録")
    given = {renamed_fields.FORMER_NAMES[name] if former_input else name: str(material) for name in names}
    document = _role_document(tmp_path, "wi-draft-review", former=former_document)

    prompt = launch_requests.task_document_request(
        str(document), {**given, "原稿": str(material), "引き継ぎ記録先": str(tmp_path / "handoff.md")}
    )[1]

    expected = {renamed_fields.FORMER_NAMES[name] if former_document else name for name in names}
    assert expected <= task_documents.task_prompt_inputs(prompt).keys()


@pytest.mark.parametrize("former_document", [False, True])
@pytest.mark.parametrize("former_input", [False, True])
def test_rereview_uses_the_name_the_running_reviewer_knows(tmp_path, former_document: bool, former_input: bool) -> None:
    result = tmp_path / "result.md"
    result.write_text("終了0\n", encoding="utf-8")
    launch = task_documents.task_prompt_header(_role_document(tmp_path, "exec-review", former=former_document))
    current = renamed_fields.VERIFICATION_RESULT_FILE
    old = renamed_fields.FORMER_NAMES[current]

    body = launch_requests.continuation_prompt(
        launch,
        instruction="再レビューせよ",
        extra_params={"round": "2", (old if former_input else current): str(result)},
    )

    assert body == f"再レビューせよ\nround: 2\n{old if former_document else current}: {result}"
    # 担当のプロセスは、受け取った本文を同じ検査へもう一度通す。  pyfltr: allow-comment
    assert launch_requests.continuation_prompt(launch, prompt=body) == body


def test_both_names_with_different_values_are_rejected() -> None:
    accepted = {"要求の全文"}
    assert renamed_fields.with_accepted_names({"要求原本": "/a", "要求の全文": "/a"}, accepted) == {"要求の全文": "/a"}
    with pytest.raises(ActionableError, match="違う値") as rejected:
        renamed_fields.with_accepted_names({"要求原本": "/a", "要求の全文": "/b"}, accepted)
    assert "`要求の全文`だけで" in rejected.value.next_action


def test_operation_for_a_service_before_the_rename_uses_former_names(tmp_path, monkeypatch) -> None:
    sent = []
    monkeypatch.setattr(
        service_rpc, "request_sync", lambda _target, _method, payload, **_kwargs: sent.append(payload["params"]["arguments"])
    )
    caller = runtime_environment.CallerContext({}, tmp_path)
    arguments = {"instruction": "再レビューせよ", "extra_params": {"round": "2", "検証結果のファイル": "/result.md"}}

    target = cast("service_types.GenerationTarget", {"process": "old"})
    legacy_service.call(caller, [target], "send_message", arguments)

    assert sent[0]["extra_params"] == {"round": "2", "検証結果の返却原本": "/result.md"}


@pytest.mark.parametrize("labels", [("レビュー結果のファイル",), ("正式原本",), ("レビュー結果のファイル", "正式原本")])
def test_result_file_is_read_from_either_label(labels: tuple[str, ...]) -> None:
    lines = [f"{label}: /result.md" for label in labels]
    assert renamed_fields.labeled_value(lines, renamed_fields.REVIEW_RESULT_FILE_LABELS) == "/result.md"
    different = [*lines, "レビュー結果のファイル: /other.md"]
    assert renamed_fields.labeled_value(different, renamed_fields.REVIEW_RESULT_FILE_LABELS) is None
