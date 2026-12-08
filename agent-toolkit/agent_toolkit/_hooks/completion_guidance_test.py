"""WIの保存・更新と保留解除の後に届く完了報告の案内を、hookの入出力で確かめる。 pyfltr: allow-comment"""

import json
import os
import pathlib

import pytest

from agent_toolkit._hooks import posttooluse, termination_evidence, user_prompt_submit

_SESSION = "completion-guidance"
_NAME = "20261201-010203-001.md"
_ATK = "/plugin/scripts/atk"
_FULL_POINTS = (
    "工程3",
    "工程5",
    "- 未処理の是正:",
    "agent-toolkit:report-to-user/SKILL.md",
    "作業完了報告のフォーマット",
    "send_to_user_preflight",
    'kind: "completion"',
    "atk agents-exit-session --after-completion",
)


def _save_awi(source: str, *, state: str = "inbox", name: str = _NAME, merge_branch: bool = True) -> None:
    root = pathlib.Path(os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"]) / name[:4] / name[4:6]
    root.mkdir(parents=True, exist_ok=True)
    branch = "merge_branch: fix/example\n" if merge_branch else ""
    (root / name).write_text(
        f"---\ntarget_repo: github.com/example/repo\ntype: awi\nstate: {state}\nsource: {source}\n{branch}---\n\n# 件名\n",
        encoding="utf-8",
    )


def _prompt(text: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert user_prompt_submit.main(json.dumps({"session_id": _SESSION, "cwd": "/", "prompt": text})) == 0
    capsys.readouterr()


def _post(  # noqa: PLR0913 -- hookの入力の各欄をキーワードで変える
    command: str,
    capsys: pytest.CaptureFixture[str],
    *,
    event: str = "PostToolUse",
    tool_use_id: str = "unhold",
    stdout: str = "",
    **extra,
) -> str:
    payload = {
        "session_id": _SESSION,
        "cwd": "/",
        "hook_event_name": event,
        "tool_name": "Bash",
        "tool_use_id": tool_use_id,
        "tool_input": {"command": command},
        "tool_response": {"stdout": stdout, "stderr": "", "interrupted": False},
        **extra,
    }
    assert posttooluse.main(json.dumps(payload)) == 0
    output = capsys.readouterr().out
    return json.loads(output).get("hookSpecificOutput", {}).get("additionalContext", "") if output else ""


@pytest.mark.parametrize(
    ("launch", "source"),
    [
        ("/atk-mode implement 直して", "implement"),
        ("/agent-toolkit:atk-mode implement 直して", "implement"),
        ("/implement 直して", "implement"),
        # implementが既存の詳細化済みAWIをマージ用へ更新した場合も、sourceによらず案内する。 pyfltr: allow-comment
        ("/atk-mode implement 直して", "process-wi"),
    ],
)
def test_notice_after_returning_merge_awi(capsys, launch, source):
    _prompt(launch, capsys)
    _prompt("方針はそれで合っている", capsys)
    # implementの手順が使う起草のスキルを起動しても、ユーザーが名指しした作業は替わらない。 pyfltr: allow-comment
    termination_evidence.observe_tool(
        json.dumps(
            {
                "session_id": _SESSION,
                "cwd": "/",
                "tool_name": "Skill",
                "tool_use_id": "skill",
                "tool_input": {"skill": "agent-toolkit:add-awi-by-user"},
            }
        ),
        after=True,
    )
    _save_awi(source)
    context = _post(f"{_ATK} wi return-to-inbox {_NAME}", capsys)
    assert 'kind="notice"' in context
    assert "完了で終える場合は" in context
    for point in _FULL_POINTS + (_NAME,):
        assert point in context
    # 2回目以降は要点の1行にし、同じ呼び出しの再観測では重ねない。 pyfltr: allow-comment
    again = _post(f"{_ATK} wi return-to-inbox {_NAME}", capsys, tool_use_id="again")
    assert "完了で終える場合は、先の案内どおり" in again
    assert "工程3" not in again
    assert _NAME in again
    assert "完了で終える場合は" not in _post(f"{_ATK} wi return-to-inbox {_NAME}", capsys, tool_use_id="again")


@pytest.mark.parametrize(
    ("prompts", "source", "command", "extra"),
    [
        pytest.param(["/atk-mode implement 直して"], "implement", f"{_ATK} wi hold {_NAME}", {}, id="other-subcommand"),
        pytest.param(["/atk-mode implement 直して"], "implement", f"{_ATK} wi return-to-inbox --help", {}, id="help"),
        pytest.param(
            ["/atk-mode implement 直して"],
            "implement",
            f"{_ATK} wi return-to-inbox {_NAME}",
            {"event": "PostToolUseFailure"},
            id="failed",
        ),
        pytest.param(
            ["/atk-mode implement 直して"],
            "implement",
            f"{_ATK} wi return-to-inbox {_NAME}",
            {"agent_id": "child"},
            id="subagent",
        ),
        pytest.param(
            ["/atk-mode implement 直して"], "implement", f"{_ATK} wi return-to-inbox {_NAME}", {"turn_id": "turn"}, id="codex"
        ),
        pytest.param(["/atk-mode process-wi"], "implement", f"{_ATK} wi return-to-inbox {_NAME}", {}, id="process-wi"),
        pytest.param(["/atk-mode process-loop"], "implement", f"{_ATK} wi return-to-inbox {_NAME}", {}, id="process-loop"),
        pytest.param(
            ["/atk-mode implement 直して", "/atk-mode intervene"],
            "implement",
            f"{_ATK} wi return-to-inbox {_NAME}",
            {},
            id="replaced-by-later-launch",
        ),
        pytest.param(
            ["/implement 直して", "/intervene"],
            "implement",
            f"{_ATK} wi return-to-inbox {_NAME}",
            {},
            id="replaced-by-later-direct-launch",
        ),
        pytest.param(["キューへ戻して"], "implement", f"{_ATK} wi return-to-inbox {_NAME}", {}, id="unknown-work"),
    ],
)
def test_no_notice_outside_implement_completion(capsys, prompts, source, command, extra):
    for text in prompts:
        _prompt(text, capsys)
    _save_awi(source)
    assert "完了で終える場合は" not in _post(command, capsys, **extra)


def test_no_notice_when_awi_remains_on_hold(capsys):
    _prompt("/atk-mode implement 直して", capsys)
    _save_awi("implement", state="hold")
    assert "完了で終える場合は" not in _post(f"{_ATK} wi return-to-inbox {_NAME}", capsys)


@pytest.mark.parametrize("source", ["implement", "process-wi"])
def test_no_notice_for_awi_without_merge_branch(capsys, source):
    _prompt("/atk-mode implement 直して", capsys)
    _save_awi(source, merge_branch=False)
    assert "完了で終える場合は" not in _post(f"{_ATK} wi return-to-inbox {_NAME}", capsys)


def _added(*names: str) -> str:
    lines = "".join(f"  ~/private-notes/2026/12/{name}\n    state: inbox\n" for name in names)
    return f"成功: {len(names)}件をinboxへ投入した\n{lines}"


@pytest.mark.parametrize(
    ("launch", "template", "add"),
    [
        ("/atk-mode add-awi-by-user 直して", f"{_ATK} wi add --body-file /tmp/draft.md", True),
        ("/add-awi-by-user 直して", f"{_ATK} wi add --hold --body-file /tmp/a.md --target-repo r", True),
        ("/atk-mode add-awi-by-user 直して", f"{_ATK} wi edit {{name}} --body-file /tmp/draft.md", False),
        ("/atk-mode process-user-comments", f"{_ATK} wi edit --body-file /tmp/draft.md {{name}}", False),
        ("/process-user-comments", f"{_ATK} wi return-to-inbox {{name}}", False),
        ("/atk-mode process-user-comments", f"cd /repo && {_ATK} wi edit {{name}} --body-file /tmp/d.md", False),
    ],
)
def test_notice_after_saving_wi(capsys, launch, template, add):
    _prompt(launch, capsys)

    def save(name: str, tool_use_id: str) -> str:
        return _post(
            template.format(name=name), capsys, tool_use_id=tool_use_id, stdout=_added(name) if add else f"成功: {name}\n"
        )

    context = save(_NAME, "save")
    assert 'kind="notice"' in context
    assert "完了で終える場合は" in context
    for point in _FULL_POINTS + (_NAME,):
        assert point in context
    # 保存を重ねる会話では、以後の保存ごとに対象を添えた要点の1行を届ける。 pyfltr: allow-comment
    for index, name in enumerate(("20261201-010203-002.md", "20261201-010203-003.md")):
        again = save(name, f"save-{index}")
        assert "完了で終える場合は、先の案内どおり" in again
        for point in ("未処理の是正", "作業完了報告のフォーマット", "send_to_user_preflight", 'kind: "completion"', name):
            assert point in again
        assert "atk agents-exit-session --after-completion" in again
        assert "工程3" not in again
    # 同じ対象の同じ文面は、共通の重複抑止で重ねない。 pyfltr: allow-comment
    assert "完了で終える場合は" not in save("20261201-010203-003.md", "save-repeat")


def test_add_without_listed_names_still_guides(capsys):
    _prompt("/atk-mode add-awi-by-user 直して", capsys)
    context = _post(f"{_ATK} wi add --body-file /tmp/d.md", capsys, stdout="成功: 予期しない出力\n")
    for point in _FULL_POINTS:
        assert point in context


def test_notice_after_add_followed_by_plain_answer(capsys):
    # 2026-12-06の会話と同じ並び: 起動、保存の成功、その後に通常の回答で報告した。 pyfltr: allow-comment
    _prompt("/atk-mode add-awi-by-user 完了報告の書式を直して", capsys)
    _prompt("その方針でお願い", capsys)
    context = _post(f"{_ATK} wi add --body-file /tmp/draft.md", capsys, tool_use_id="add", stdout=_added(_NAME))
    for point in _FULL_POINTS + (_NAME,):
        assert point in context


@pytest.mark.parametrize(
    ("prompts", "command", "extra"),
    [
        pytest.param(["/atk-mode add-awi-by-user 直して"], f"{_ATK} wi add --dry-run --body-file /tmp/d.md", {}, id="dry-run"),
        pytest.param(["/atk-mode process-user-comments"], f"{_ATK} wi edit --dry-run {_NAME}", {}, id="edit-dry-run"),
        pytest.param(["/atk-mode add-awi-by-user 直して"], f"{_ATK} wi add --help", {}, id="help"),
        pytest.param(["/atk-mode add-awi-by-user 直して"], f"{_ATK} wi show {_NAME}", {}, id="read-only"),
        pytest.param(["/atk-mode add-awi-by-user 直して"], f"{_ATK} wi hold {_NAME}", {}, id="hold"),
        pytest.param(
            ["/atk-mode add-awi-by-user 直して"],
            f"{_ATK} wi add --body-file /tmp/d.md",
            {"event": "PostToolUseFailure"},
            id="failed",
        ),
        pytest.param(
            ["/atk-mode add-awi-by-user 直して"], f"{_ATK} wi add --body-file /tmp/d.md", {"agent_id": "child"}, id="subagent"
        ),
        pytest.param(["/atk-mode process-user-comments"], f"{_ATK} wi edit {_NAME}", {"turn_id": "turn"}, id="codex"),
        pytest.param(["/atk-mode process-wi"], f"{_ATK} wi add --body-file /tmp/d.md", {}, id="process-wi"),
        pytest.param(["/atk-mode review-session"], f"{_ATK} wi add --body-file /tmp/d.md", {}, id="other-work"),
        pytest.param(["WIにして"], f"{_ATK} wi add --body-file /tmp/d.md", {}, id="unknown-work"),
        # implementの会話の起草・更新は保留解除まで案内しない。 pyfltr: allow-comment
        pytest.param(["/atk-mode implement 直して"], f"{_ATK} wi add --body-file /tmp/d.md", {}, id="implement-add"),
        pytest.param(["/atk-mode implement 直して"], f"{_ATK} wi edit {_NAME}", {}, id="implement-edit"),
    ],
)
def test_no_notice_outside_saving_works(capsys, prompts, command, extra):
    for text in prompts:
        _prompt(text, capsys)
    assert "完了で終える場合は" not in _post(command, capsys, **extra)
