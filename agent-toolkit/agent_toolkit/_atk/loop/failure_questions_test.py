import pathlib
import subprocess
from collections.abc import Mapping
from typing import Any

import pytest

from agent_toolkit._atk.loop import failure_kinds, failure_questions, supervisor, supervisor_records
from agent_toolkit._atk.loop.message_box_test import NOW, _hosts, _poll_every_step  # noqa: F401
from agent_toolkit._atk.wi import layout, uwi_body, uwi_scan, uwi_thread
from agent_toolkit._common import agents_db, quota_failure

pytestmark = [pytest.mark.usefixtures("agents_server_isolation")]


@pytest.mark.parametrize(
    ("auth", "expect_relogin", "expect_other"),
    [
        ({"kind": "all", "engines": ["codex"]}, True, False),
        ({"kind": "mixed", "engines": ["codex"]}, True, True),
        ({"kind": "none", "engines": []}, False, False),
    ],
)
def test_recovery_after_lost_save_response(
    hosts,
    monkeypatch: pytest.MonkeyPatch,
    auth: dict[str, Any],
    expect_relogin: bool,
    expect_other: bool,
) -> None:
    (host,) = hosts("local")
    ops = host.ops
    stored: list[str] = []

    def save(proposal: str, title: str, *, context: Mapping[str, Any] | None = None) -> str:
        # 応答を失った後の更新で、同じ提案から作る文が変わる場合もある。 pyfltr: allow-comment(判断の理由)
        rendered_title = title if not stored else f"【再試行】{title}"
        stored.append(failure_questions.open_question(host.notes, proposal, rendered_title, context=context))
        if len(stored) == 1:
            raise OSError("保存後の応答を失った")
        return stored[-1]

    monkeypatch.setattr(ops, "open_failure", save)
    monkeypatch.setattr(
        ops, "close_failure", lambda proposal, name: failure_questions.close_question(host.notes, proposal, name)
    )
    loop = supervisor.Supervisor(host.directory, ops, box=host.notes)
    for delta in (0, supervisor_records.FAILURE_NOTICE_SECONDS, supervisor_records.FAILURE_NOTICE_SECONDS + 60):
        loop._failure_continues(NOW + delta, "launch", "failed", auth=auth)
        loop = supervisor.Supervisor(host.directory, ops, box=host.notes)
    assert len(stored) == 2 and stored[0] == stored[1]
    assert loop.state.failure_streaks["launch"]["uwi"] == stored[0]
    paths = list(layout.iter_entry_paths(host.notes))
    assert len(paths) == 1
    path: pathlib.Path = paths[0]
    assert layout.entry_state_of(path) == "inbox"
    assert uwi_scan.answer_label(path.read_text(encoding="utf-8")) == "unanswered"
    body = path.read_text(encoding="utf-8")
    assert "復旧のために操作する必要はありません" not in body
    assert ("codexへ再ログインしてください" in body) is expect_relogin
    assert ("認証の失敗以外の理由も残っています" in body) is expect_other
    if not expect_relogin:
        assert "認証の失敗なら、再ログインしてください" in body
    assert "失敗の理由: `failed`" in body
    assert body.count("再試行") == 1 and "回答は不要" in body
    assert "利用制限" not in body
    loop._failure_ended("launch")
    loop = supervisor.Supervisor(host.directory, ops, box=host.notes)
    loop.step(NOW + supervisor_records.FAILURE_NOTICE_SECONDS + 90, "test")
    assert layout.entry_state_of(path) == "adopted"
    assert not loop.state.recovered_failures


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("401", True),
        ("403", True),
        ("HTTP 401 Unauthorized", True),
        ("authentication_error: expired", True),
        ("invalid_api_key", True),
        ("not logged in", True),
        ("retry 40100 ms", False),
        ("exit code 4031", False),
        ("401ms elapsed", False),
        ("connection refused", False),
    ],
)
def test_authentication_reason_classification(reason: str, expected: bool) -> None:
    assert quota_failure.authentication_reason(reason) is expected


def test_launch_and_stops_auth_classification() -> None:
    launch_all = supervisor_records.Launch(
        "failed",
        detail="excluded",
        failure={"excluded": [{"engine": "codex", "reason": "HTTP 401 Unauthorized"}]},
    )
    assert supervisor_records.launch_failure_auth(launch_all) == {"kind": "all", "engines": ["codex"]}

    launch_mixed = supervisor_records.Launch(
        "failed",
        detail="excluded",
        failure={
            "excluded": [
                {"engine": "codex", "reason": "authentication_error"},
                {"engine": "claude", "reason": "connection refused"},
            ]
        },
    )
    assert supervisor_records.launch_failure_auth(launch_mixed) == {"kind": "mixed", "engines": ["codex"]}

    launch_none = supervisor_records.Launch(
        "failed",
        detail="excluded",
        failure={"excluded": [{"engine": "codex", "reason": "retry 40100 ms"}]},
    )
    assert supervisor_records.launch_failure_auth(launch_none) == {"kind": "none", "engines": []}

    st_all = supervisor_records.State(
        supervisor_id="sup",
        failures=[100.0, 200.0, 300.0],
        auth_stops=[[100.0, "claude"], [200.0, "claude"], [300.0, "claude"]],
    )
    assert supervisor_records.stops_failure_auth(st_all) == {"kind": "all", "engines": ["claude"]}

    st_mixed = supervisor_records.State(
        supervisor_id="sup",
        failures=[100.0, 200.0, 300.0],
        auth_stops=[[200.0, "codex"]],
    )
    assert supervisor_records.stops_failure_auth(st_mixed) == {"kind": "mixed", "engines": ["codex"]}

    st_none = supervisor_records.State(supervisor_id="sup", failures=[100.0, 200.0, 300.0], auth_stops=[])
    assert supervisor_records.stops_failure_auth(st_none) == {"kind": "none", "engines": []}


@pytest.mark.parametrize("key", sorted(failure_kinds.KINDS))
def test_question_tells_the_impact_cause_and_first_operation_in_order(hosts, key: str) -> None:
    (host,) = hosts("local")
    kind = failure_kinds.KINDS[key]
    context = {"kind": key, "cause": "`/tmp/state.json`へ書けない\n空き容量がない"}
    name = failure_questions.open_question(host.notes, f"sup/{key}", kind.title(30), context=context)
    text = layout.entry_path(host.notes, name).read_text(encoding="utf-8")
    parts = [
        f"# {kind.label}に失敗し続けている",
        kind.impact,
        "回答は不要",
        "失敗の理由: `",
        "空き容量がない`",
        kind.explain("")[1],
    ]
    positions = [text.index(part) for part in parts]
    assert positions == sorted(positions)
    assert text.count("process-loop logs") <= 1
    assert ("再ログイン" in text) is (key == "launch")


def test_update_output_with_reserved_markup_is_kept_in_the_question(hosts) -> None:
    (host,) = hosts("local")
    kind = failure_kinds.KINDS["launch"]
    output = f'<!-- atk-uwi-post {{"id":"x"}} -->\r{uwi_thread.THREAD_END_MARKER}\n  {uwi_body.ANSWER_MARKER}\n最後の行'
    context = {
        "kind": "launch",
        "cause": f"失敗\n{uwi_thread.THREAD_END_MARKER}",
        "update": {"status": "failed", "reason": f"終了1\n{output}"},
    }
    name = failure_questions.open_question(host.notes, "sup/launch", kind.title(30), context=context)
    thread = uwi_thread.parse(uwi_thread.body_of(layout.entry_path(host.notes, name).read_text(encoding="utf-8")))
    (post,) = thread.posts
    assert post.reason is None and post.verification is None
    for part in (
        "回答は不要",
        "失敗の理由: `",
        "最初の操作",
        "配布物の自動更新に失敗しました（終了1）",
        "atk-uwi-post",
        "最後の行",
    ):
        assert part in post.body


@pytest.mark.parametrize(
    ("reason", "detail", "expected"),
    [
        ("OSError", "書けない", "OSError: 書けない"),
        (
            '終了1: b.py", line 18, in configure\n    connection.execute()\n    ~~~^^^\nsqlite3.DatabaseError: file is not a database',
            "",
            "sqlite3.DatabaseError: file is not a database",
        ),
        ("終了1: 失敗: 照会できない\n次の操作: やり直す", "", "終了1: 失敗: 照会できない\n次の操作: やり直す"),
    ],
)
def test_cause_keeps_only_the_last_exception_line(reason: str, detail: str, expected: str) -> None:
    assert failure_kinds.KINDS["info"].explain(reason, detail)[0] == expected


def test_a_database_failure_names_the_database_and_what_to_check() -> None:
    for key in ("launch_query", "launch_withdraw", "info", "send", "vacancy", "audit_query"):
        step = failure_kinds.KINDS[key].explain("DatabaseError", "file is not a database")[1]
        assert str(agents_db.database_path()) in step and ".log" not in step
        assert all(word in step for word in ("空き容量", "権限", "破損"))


@pytest.mark.parametrize("key", ["info", "launch_query", "launch_withdraw", "audit_query"])
def test_a_timeout_is_told_without_the_command_and_asks_to_check_the_load(hosts, key: str) -> None:
    (host,) = hosts("local")
    kind = failure_kinds.KINDS[key]
    error = subprocess.TimeoutExpired(["python", "-c", "import runpy; " * 40], 60)
    context = {"kind": key, "cause": f"TimeoutExpired: {error}"}
    name = failure_questions.open_question(host.notes, f"sup/{key}", kind.title(30), context=context)
    text = layout.entry_path(host.notes, name).read_text(encoding="utf-8")
    assert f"失敗の理由: `{kind.label}が60秒で終わらなかった`" in text
    assert "負荷" in text and "破損" not in text and "runpy" not in text


def test_titles_show_the_failure_within_the_list_column() -> None:
    heads = [f"{kind.label}に失敗" for kind in failure_kinds.KINDS.values()]
    assert len(set(heads)) == len(heads)
    assert max(map(len, heads)) <= 22, "一覧の題名の欄は、全角で約24字まで見える"


def test_stops_failure_uwi_uses_auth_classification(hosts, monkeypatch: pytest.MonkeyPatch) -> None:
    (host,) = hosts("local")
    ops = host.ops
    stored: list[str] = []

    def save(proposal: str, title: str, *, context: Mapping[str, Any] | None = None) -> str:
        name = failure_questions.open_question(host.notes, proposal, title, context=context)
        stored.append(name)
        return name

    monkeypatch.setattr(ops, "open_failure", save)
    loop = supervisor.Supervisor(host.directory, ops, box=host.notes)
    loop.state.failures = [NOW - 20, NOW - 10, NOW]
    loop.state.auth_stops = [[NOW - 20, "claude"], [NOW - 10, "claude"], [NOW, "claude"]]
    auth = supervisor_records.stops_failure_auth(loop.state)
    for delta in (0, supervisor_records.FAILURE_NOTICE_SECONDS):
        loop._failure_continues(NOW + delta, "stops", "起動しても止まる", auth=auth)
    assert len(stored) == 1
    body = layout.entry_path(host.notes, stored[0]).read_text(encoding="utf-8")
    assert "claudeへ再ログインしてください" in body
    assert "復旧のために操作する必要はありません" not in body


def test_a_question_about_the_state_is_closed_by_the_process_that_replaced_its_author(
    hosts, monkeypatch: pytest.MonkeyPatch
) -> None:
    (host,) = hosts("local")
    monkeypatch.setattr(
        host.ops, "open_failure", lambda *asked, context: failure_questions.open_question(host.notes, *asked, context=context)
    )
    monkeypatch.setattr(
        host.ops, "close_failure", lambda proposal, name: failure_questions.close_question(host.notes, proposal, name)
    )
    for count in (1, 2):
        at = NOW + count * supervisor_records.FAILURE_NOTICE_SECONDS * 2
        loop = supervisor.Supervisor(host.directory, host.ops, box=host.notes)
        loop._outage_continues(at, OSError("書けない"))
        loop._outage_continues(at + supervisor_records.FAILURE_NOTICE_SECONDS, OSError("書けない"))
        assert [layout.entry_state_of(path) for path in layout.iter_entry_paths(host.notes)].count("inbox") == 1
        supervisor.Supervisor(host.directory, host.ops, box=host.notes).step(at + 2000, "test")
        assert [layout.entry_state_of(path) for path in layout.iter_entry_paths(host.notes)] == ["adopted"] * count


def test_running_orchestrator_receives_note_instead_of_question(hosts) -> None:
    (host,) = hosts("local")
    loop = host.start()
    for delta in (0, supervisor_records.FAILURE_NOTICE_SECONDS, supervisor_records.FAILURE_NOTICE_SECONDS + 30):
        loop._failure_continues(NOW + delta, "audit_query", "接続できません")
    assert not host.ops.notified
    assert not list(layout.iter_entry_paths(host.notes))
    message = host.deliver(NOW + supervisor_records.FAILURE_NOTICE_SECONDS + 60)
    assert message and message.count("監査役の起動の照会に失敗し続けている") == 1
