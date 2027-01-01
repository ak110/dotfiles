from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import re

import pytest

from agent_toolkit._atk.loop import cli, message_box, periodic, runner, supervisor_lines, supervisor_records, tell_cli
from agent_toolkit._atk.loop import judgment as judgment_module
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _ops  # noqa: F401
from agent_toolkit._common import agents_db, message_format, runtime_inserted, state_paths
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._testing import agent_rows
from agent_toolkit._testing.message_box_support import boxed, clone, put_former

pytestmark = pytest.mark.cpu_limit(
    1.5, reason="伝言ごとに実Gitのprivate-notesの複製とベアのリモートで取得・コミット・プッシュする"
)


@pytest.fixture(name="tell")
def _tell(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    monkeypatch.setattr(runner, "root", lambda: tmp_path / "supervisor")
    monkeypatch.setenv(_private_notes.PRIVATE_NOTES_ENV, str(clone(tmp_path, "host")))
    for name in (
        "AGENT_TOOLKIT_DELEGATED_SESSION",
        "AGENT_TOOLKIT_OWNER_SESSION",
        *tell_cli.delegated_session.CURRENT_CONVERSATION_ENVS,
    ):
        monkeypatch.delenv(name, raising=False)
    parser = argparse.ArgumentParser(exit_on_error=False)
    tell_cli.build_tell_parser(parser)

    def tell(*argv: str) -> tuple[int, str]:
        code = tell_cli.cmd_tell(parser.parse_args(list(argv)), tmp_path)
        captured = capsys.readouterr()
        return code, captured.out + captured.err

    return tell


def _id(out: str) -> str:
    found = re.search(r"伝言(msg-\S+?)を受け付けた", out)
    assert found, out
    return found.group(1)


@pytest.fixture(name="started")
def _started_fixture(tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch):
    def start() -> tuple[sv.Supervisor, str]:
        supervisor, orchestrator, _ = boxed(tmp_path, ops, monkeypatch)
        return supervisor, orchestrator

    return start


def _messages(tmp_path: pathlib.Path) -> int:
    return len(message_box.read_messages(clone(tmp_path, "host")))


def _deliver(supervisor: sv.Supervisor, ops: FakeOps, at: float) -> str:
    orchestrator = supervisor.state.orchestrator
    assert orchestrator is not None
    ops.status[orchestrator] = "completed"
    count = len(ops.sent)
    supervisor.step(at, "gen-1")
    assert len(ops.sent) == count + 1
    return ops.sent[-1][1]


def _rotate_three_times(supervisor: sv.Supervisor, ops: FakeOps, directory: pathlib.Path, first: str, base: float) -> None:
    ops.status[first] = "completed"
    supervisor.step(base + 20, "gen-2")
    ops.status[first] = "completed"
    supervisor.step(base + 20 + sv.DISTRIBUTION_QUIET_SECONDS, "gen-2")
    assert supervisor.state.generation == 2
    ops.status[first] = "failed"
    supervisor.step(base + 700, "gen-2")
    assert supervisor.state.generation == 3
    (directory / "handoff.json").write_text(json.dumps({"session_id": first}), encoding="utf-8")
    ops.status[first] = "completed"
    supervisor.step(base + 710, "gen-2")
    assert supervisor.state.generation == 4 and supervisor.state.orchestrator == first


@pytest.mark.parametrize(
    ("note", "marker"),
    [
        ("処理中のWI 20261208-102619-001.mdへ訂正を追記した", "20261208-102619-001"),
        ("CI修正のレーンを先に単独で取り込んで", "CI修正"),
    ],
    ids=["fact", "request"],
)
def test_a_note_only_message_arrives_under_the_note_heading_alone(
    tmp_path: pathlib.Path, ops: FakeOps, tell, started, note: str, marker: str
) -> None:
    supervisor, _ = started()
    code, out = tell("--note", note)
    assert code == 0
    ident = _id(out)
    text = _deliver(supervisor, ops, NOW + 10)
    assert f"[{ident}] {supervisor_lines.NOTE_HEADING}: {note}" in text
    assert "ユーザーの指示（/intervene経由" not in text
    ops.end("worker-a")
    assert ident not in _deliver(supervisor, ops, NOW + 20), "注記は1回だけ届く"


def test_release_withdraws_undelivered_and_announces_delivered_messages(
    tmp_path: pathlib.Path, ops: FakeOps, tell, started
) -> None:
    supervisor, _ = started()
    _, out = tell("--note", "lane-01を先に取り込む")
    pending = _id(out)
    assert tell("--release", pending)[0] == 0
    ops.end("worker-a")
    text = _deliver(supervisor, ops, NOW + 10)
    assert "lane-01を先に取り込む" not in text and "取り消した" not in text, "未配達の伝言は配達せずに取り下げる"

    _, out = tell("--note", "lane-02を止めて")
    once = _id(out)
    _deliver(supervisor, ops, NOW + 20)
    tell("--release", once)
    assert f"[{once}]を取り消した" in _deliver(supervisor, ops, NOW + 30), "配達済みの一回限りの伝言は定型の知らせを届ける"

    before = json.dumps(supervisor.state.pending)
    code, out = tell("--release", "msg-0-x-0")
    assert code == tell_cli.USAGE_ERROR and "伝言msg-0-x-0は存在しないIDのため、何も変えなかった" in out
    code, out = tell("--release", once)
    assert code == tell_cli.USAGE_ERROR and f"{once}は取り消し済みのIDのため、何も変えなかった" in out
    supervisor.step(NOW + 40, "gen-1")
    assert json.dumps(supervisor.state.pending) == before
    assert _messages(tmp_path) == 4, "拒否した時は何も書かない"


def test_agent_release_needs_reason_and_is_not_announced_as_user_withdrawal(
    tmp_path: pathlib.Path, ops: FakeOps, tell, started, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, _ = started()
    kept = _id(tell("--note", "更新は3時間に1回にする")[1])
    _deliver(supervisor, ops, NOW + 10)
    monkeypatch.setattr(tell_cli, "is_agent_environment", lambda: True)
    code, out = tell("--release", kept)
    assert code == tell_cli.USAGE_ERROR and "取り消しに理由が無い" in out
    assert _messages(tmp_path) == 1, "拒否した時は何も書かない"

    assert tell("--release", kept, "--note", "手順へ反映したので残す指定だけを外す")[0] == 0
    text = _deliver(supervisor, ops, NOW + 20)
    assert f"[{kept}]を取り消した" in text and "手順へ反映したので残す指定だけを外す" in text
    assert "ユーザーが伝言" not in text and "担当への指示を保つ" in text


def test_only_the_current_orchestrator_may_release_from_a_delegated_conversation(
    tmp_path: pathlib.Path, ops: FakeOps, tell, started, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, orchestrator = started()
    kept = _id(tell("--note", "指示A")[1])
    _deliver(supervisor, ops, NOW + 10)
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    monkeypatch.setattr(tell_cli, "is_agent_environment", lambda: True)
    monkeypatch.setattr(tell_cli.orchestrator_identity, "own_session", lambda: "worker-a")
    assert tell("--release", kept, "--note", "規範へ反映済み")[0] == tell_cli.USAGE_ERROR

    monkeypatch.setattr(tell_cli.orchestrator_identity, "own_session", lambda: orchestrator)
    assert tell("--note", "依頼B")[0] == tell_cli.USAGE_ERROR, "自分の場所へは送れない"
    assert tell("--release", kept)[0] == tell_cli.USAGE_ERROR, "理由は省けない"
    assert tell("--release", kept, "--note", "規範へ反映済み")[0] == 0
    assert "規範へ反映済み" in _deliver(supervisor, ops, NOW + 20)


def test_delegated_conversations_cannot_tell_release_or_replace(
    tmp_path: pathlib.Path, ops: FakeOps, tell, monkeypatch: pytest.MonkeyPatch, started
) -> None:
    started()
    _, out = tell("--note", "指示A")
    sent = _id(out)
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    for argv in (("--note", "依頼B"), ("--release", sent)):
        code, out = tell(*argv)
        assert code == tell_cli.USAGE_ERROR and "委譲元へ伝え" in out
    assert _messages(tmp_path) == 1


def test_lane_reason_reaches_every_successor_until_cleared(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], started
) -> None:
    directory = tmp_path / "supervisor"
    monkeypatch.setattr(runner, "root", lambda: directory)
    monkeypatch.setattr(judgment_module, "lanes", lambda: frozenset({"lane-01"}))
    supervisor, first = started()
    parser = argparse.ArgumentParser(exit_on_error=False)
    cli.build_judgment_parser(parser)

    def judgment(session: str, *argv: str) -> str:
        monkeypatch.setattr(tell_cli.orchestrator_identity, "own_session", lambda: session)
        assert cli.cmd_judgment(parser.parse_args(list(argv))) == 0
        return capsys.readouterr().out

    judgment(first, "lane-reason", "--text", "Codexの枠待ち。lane-01の取り込み後にレーンを足す")
    with pytest.raises(ValueError, match="現在のオーケストレーター"):
        judgment("someone-else", "lane-reason", "--text", "他の会話からは記録しない")

    base = NOW + sv.DISTRIBUTION_MIN_AGE_SECONDS
    _rotate_three_times(supervisor, ops, directory, first, base)
    assert len(ops.prompts) >= 4
    for contract in ops.prompts[-3:]:
        assert sv.LANE_REASON_HEADING in contract and "Codexの枠待ち" in contract

    judgment(first, "lane-reason", "--text", "起動はlane-02を先にする")
    (directory / "handoff.json").write_text(json.dumps({"session_id": first}), encoding="utf-8")
    ops.status[first] = "completed"
    supervisor.step(base + 720, "gen-2")
    assert supervisor.state.generation == 5
    contract = ops.prompts[-1]
    assert contract.count(sv.LANE_REASON_HEADING) == 1 and "起動はlane-02を先にする" in contract
    assert "Codexの枠待ち" not in contract

    judgment(first, "lane-reason", "--clear")
    (directory / "handoff.json").write_text(json.dumps({"session_id": first}), encoding="utf-8")
    ops.status[first] = "completed"
    supervisor.step(base + 730, "gen-2")
    assert supervisor.state.generation == 6
    assert sv.LANE_REASON_HEADING not in ops.prompts[-1]


def test_a_part_of_the_lane_reason_is_replaced_without_touching_the_others(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], started
) -> None:
    directory = tmp_path / "supervisor"
    monkeypatch.setattr(runner, "root", lambda: directory)
    monkeypatch.setattr(judgment_module, "lanes", lambda: frozenset())
    _supervisor, first = started()
    monkeypatch.setattr(tell_cli.orchestrator_identity, "own_session", lambda: first)
    parser = argparse.ArgumentParser(exit_on_error=False)
    cli.build_judgment_parser(parser)

    def write(*argv: str) -> tuple[str, str]:
        assert cli.cmd_judgment(parser.parse_args(["lane-reason", *argv])) == 0
        captured = capsys.readouterr()
        reason = judgment_module.lane_reason(directory)
        return "" if reason is None else reason["text"], captured.out + captured.err

    write("--text", "旧形式の段取り")
    assert "名前のない段取りが残り" in write("--part", "調査", "--text", "読了: 0dd39a28e4")[1]
    assert write("--clear", "--part", "")[0] == "【調査】\n読了: 0dd39a28e4"
    write("--part", "割り当て", "--text", "lane-01を先にする")
    write("--part", "調査", "--text", "読了: 5774997b62")
    text, output = write("--part", "割り当て", "--text", "lane-02を先にする")
    assert text == "【調査】\n読了: 5774997b62\n\n【割り当て】\nlane-02を先にする"
    assert "「割り当て」を更新した（残る部分は2件）" in output and "調査" not in output
    kept, output = write("--clear", "--part", "割当て")
    assert kept == text and "「割当て」という部分はなく、何も消していない" in output and "成功" not in output
    assert "【調査】" in write("--show", "調査")[1] and "割り当て" not in write("--show", "調査")[1]
    assert "ある部分: 調査、割り当て" in write("--show", "公開")[1]
    assert write("--show", "")[0] == text
    assert write("--clear", "--part", "割り当て")[0] == "【調査】\n読了: 5774997b62"
    assert write("--text", "全体を書き直す")[0] == "全体を書き直す"
    assert write("--clear")[0] == ""


def test_progress_of_a_running_agent_is_reported_without_losing_the_record(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], started
) -> None:
    directory = tmp_path / "supervisor"
    monkeypatch.setattr(runner, "root", lambda: directory)
    monkeypatch.setattr(judgment_module, "lanes", lambda: frozenset())
    _supervisor, first = started()
    monkeypatch.setattr(tell_cli.orchestrator_identity, "own_session", lambda: first)
    parser = argparse.ArgumentParser(exit_on_error=False)
    cli.build_judgment_parser(parser)
    running, ended = "a2-0d1e2f30-0000-4000-8000-000000000001", "a2-0d1e2f31-0000-4000-8000-000000000002"
    for agent_id in (running, ended):
        agent_rows.start(agent_id, first)
    agent_rows.finish(ended)
    with agents_db.connect() as connection:
        agents_db.update(connection, running, row={"turn_seq": 1, "label": "survey-gv"})

    def warned(text: str) -> bool:
        assert cli.cmd_judgment(parser.parse_args(["lane-reason", "--part", "調査", "--text", text])) == 0
        reason = judgment_module.lane_reason(directory)
        assert reason is not None and reason["parts"] == {"調査": text}
        return running in capsys.readouterr().err

    assert warned(f"反証の担当{running}が実行中")
    assert warned("反証の担当a2-0d1e2f30が実行中")
    assert not warned(f"{ended}へ続きを送る。survey-gvの返却の後に起票を頼む")
    assert warned("publication-gmscripts(02e847a)とsurvey-gv(a37281a)が実行中(完了時にレーンも回収)。未割当なし")
    assert not warned("survey-gv-2が実行中")
    assert warned("16:40にagyで survey-gv・survey-docs を起動。返却後は範囲と読み残しを記録する")
    assert warned("17:0x起動: survey-gv(無駄の調査)。記録は/tmp/survey-gv.md")
    assert not warned("survey-gvが返ったら、残りの2件を起動する")
    assert not warned("survey-gvの返却の後に起票を頼む。eco@circeのオーケストレーターが処理中のWIは割り当てない")
    with agents_db.connect() as connection:
        agents_db.update(connection, running, row={"turn_seq": 1, "label": "lane-51-exec"})
    assert warned("dotfiles lane-51(358・357)は担当が処理中")
    assert not warned("dotfiles lane-51-execの返却の後に残りを割り当てる")


def test_old_parts_and_ended_references_are_shown_without_losing_the_record(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], started
) -> None:
    directory, notes = tmp_path / "supervisor", tmp_path / "notes"
    monkeypatch.setattr(runner, "root", lambda: directory)
    monkeypatch.setattr(judgment_module, "lanes", lambda: frozenset())
    monkeypatch.setattr(cli.private_notes, "default_private_notes", lambda *_: notes)
    clock = NOW
    monkeypatch.setattr(judgment_module.time, "time", lambda: clock)
    supervisor, first = started()
    monkeypatch.setattr(tell_cli.orchestrator_identity, "own_session", lambda: first)
    parser = argparse.ArgumentParser(exit_on_error=False)
    cli.build_judgment_parser(parser)

    def write(part: str, text: str) -> str:
        assert cli.cmd_judgment(parser.parse_args(["lane-reason", "--part", part, "--text", text])) == 0
        return capsys.readouterr().err

    path = directory / "judgment.json"
    old = {"text": "【公開】\n【公開】\n検収を待つ", "at": NOW - 3600, "lanes": [], "parts": {"公開": "【公開】\n検収を待つ"}}
    path.write_text(json.dumps({"lane_reason": old}), encoding="utf-8")
    month = notes / "2026" / "12"
    month.mkdir(parents=True)
    for name, state in (("20261230-000000-001.md", "adopted"), ("20261230-000000-002.md", "processing")):
        (month / name).write_text(f"---\ntype: awi\nstate: {state}\n---\n\n本文\n", encoding="utf-8")
    running, ended = "a2-0d1e2f30-0000-4000-8000-000000000001", "a2-0d1e2f31-0000-4000-8000-000000000002"
    for agent_id in (running, ended):
        agent_rows.start(agent_id, first)
    with agents_db.connect() as connection:
        agents_db.update(connection, ended, state="closed")

    assert "終わった" not in write("割り当て", f"【割り当て】\n20261230-000000-002と{running}を待つ")
    warning = write("調査: 起動", "20261230-000000-001.mdと20261230-000000-002.md、a2-0d1e2f31の続き")
    assert "終わったWIか担当がある: 20261230-000000-001.md、a2-0d1e2f31\n" in warning
    reason = judgment_module.lane_reason(directory)
    assert reason is not None and "part_at" in reason
    assert reason["text"].count("【割り当て】") == reason["text"].count("【公開】") == 1
    assert reason["part_at"] == {"公開": NOW - 3600, "割り当て": NOW, "調査: 起動": NOW}

    clock = NOW + 23 * 3600
    prompt = supervisor._boot_prompt()  # noqa: SLF001
    assert "書き直していない部分: 公開（24時間前）。" in prompt
    write("公開", "検収を終えた")
    clock = NOW + 30 * 3600
    stale_prompt = supervisor._boot_prompt()  # noqa: SLF001
    assert "書き直していない部分: 割り当て（30時間前）、調査: 起動（30時間前）。" in stale_prompt

    supervisor.box = notes
    assert "終わったWIか担当を指す部分: 調査: 起動（20261230-000000-001.md・a2-0d1e2f31）。" in supervisor._boot_prompt()  # noqa: SLF001
    write("公開", "20261230-000000-001.mdの取り込みを待つ")
    assert (
        "終わったWIか担当を指す部分: 公開（20261230-000000-001.md）、調査: 起動（20261230-000000-001.md・a2-0d1e2f31）。"
        in supervisor._boot_prompt()
    )  # noqa: SLF001

    month = notes / "2027" / "01"
    month.mkdir(parents=True)
    for name, state in (("20270110-101010-003.md", "adopted"), ("20270112-101010-004.md", "processing")):
        (month / name).write_text(f"---\ntype: awi\nstate: {state}\n---\n\n本文\n", encoding="utf-8")
    write("公開", "101010-004・999999-999を待つ")
    write("起票", f"101010-003を足した。{running}に頼んだ")
    assert "調査: 起動（20261230-000000-001.md・a2-0d1e2f31）、起票（101010-003）。" in supervisor._boot_prompt()  # noqa: SLF001
    agent_rows.finish(running)
    prompt = supervisor._boot_prompt()  # noqa: SLF001
    assert (
        f"割り当て（{running}）、調査: 起動（20261230-000000-001.md・a2-0d1e2f31）、起票（101010-003・{running}）。" in prompt
        and "公開（" not in prompt
    )


def test_every_lane_reason_part_reaches_the_successor_in_full_and_survey_db_does_not_pollute_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, started
) -> None:
    directory = tmp_path / "supervisor"
    monkeypatch.setattr(judgment_module, "lanes", lambda: frozenset())
    supervisor, first = started()
    with agents_db.connect() as connection:
        for number in range(30):
            agent_id = f"a2-111111{number:02d}-0000-4000-8000-000000000001"
            stamp = f"2027-01-01T12:{number:02d}:00+09:00"
            row = {
                "session_id": agent_id,
                "label": f"survey-topic{number}-1200",
                "task_role": "improvement-survey.subagent.md",
                "cwd": "/home/aki/dotfiles",
                "created_at": stamp,
                "updated_at": stamp,
                "status": "completed",
                "turn_seq": 1,
            }
            connection.execute(
                "INSERT INTO agents(id, state, launcher, parent_id, conv_id, owner_root, owner_writer, cwd, caller, plugin_root, created_at, updated_at, row) "
                "VALUES (?, 'done', ?, NULL, NULL, ?, ?, '/home/aki/dotfiles', ?, '/plugin', ?, ?, ?)",
                (agent_id, first, first, first, first, stamp, stamp, json.dumps(row, ensure_ascii=False)),
            )
            message = f"起票・追記したWI: 0件\n読んだ範囲と基点: 調査範囲{number}\n読み残し: なし\n記録: /tmp/s{number}.md"
            connection.execute(
                "INSERT INTO messages(agent_id, kind, turn_seq, created_at, consumed_at, body, response) "
                "VALUES (?, 'result', 1, ?, ?, ?, NULL)",
                (agent_id, stamp, stamp, json.dumps({"agent_message": message}, ensure_ascii=False)),
            )
    judgment_module.update_lane_reason(directory, first, "lane-01を先にする", part="割り当て")
    judgment_module.update_lane_reason(directory, first, "待たせる理由A", part="調査:確認")
    prompt = supervisor._boot_prompt()  # noqa: SLF001
    saved = (directory / "judgment.json").read_text(encoding="utf-8")
    assert "【割り当て】\nlane-01を先にする" in prompt
    assert "【調査:確認】\n待たせる理由A" in prompt
    assert "調査範囲0" not in prompt and "調査範囲0" not in saved
    assert "--show <名前>" not in prompt and len(prompt) < 1500


def test_retired_directives_are_not_read_and_vanish_on_the_next_write(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, started
) -> None:
    supervisor, first = started()
    directory = tmp_path / "supervisor"
    path = directory / "judgment.json"
    path.write_text(
        json.dumps({"directives": [{"id": "dir-1", "text": "旧バージョンの判断", "at": NOW}], "directive_seq": 1}),
        encoding="utf-8",
    )
    monkeypatch.setattr(judgment_module, "lanes", lambda: frozenset())
    judgment_module.update_lane_reason(directory, first, "枠待ち")
    assert set(json.loads(path.read_text(encoding="utf-8"))) == {"lane_reason"}
    ops.status[first] = "failed"
    supervisor.step(NOW + 700, "gen-2")
    assert supervisor.state.generation == 2
    assert "旧バージョンの判断" not in ops.prompts[-1] and "枠待ち" in ops.prompts[-1]


def _intake() -> list[dict[str, object]]:
    path = state_paths.state_dir() / "improvement-intake.json"
    return list(json.loads(path.read_text(encoding="utf-8")).values()) if path.exists() else []


def test_worker_improvements_are_saved_unsorted_and_wait_for_the_next_reassessment(
    tmp_path: pathlib.Path, ops: FakeOps, started
) -> None:
    supervisor, orchestrator = started()
    ops.notice("worker-a", text="気付いた改善点: Aが遅い")
    ops.end(
        "worker-a",
        text="状態: completed\n気付いた改善点: Aが遅い\n- 気付いた改善点: Bが無い\n```text\n気付いた改善点: 例\n```\n",
    )
    text = _deliver(supervisor, ops, NOW + 5)
    assert text.count("improvement-intake -- decide") == 1, "処置の案内を受付IDごとに繰り返す"
    saved = json.loads((state_paths.state_dir() / "improvement-intake.json").read_text(encoding="utf-8"))
    first, second = saved
    assert re.findall(r"改善点の受付ID.*?: (.+)", text) == [first, f"{first} {second}"]
    rows = list(saved.values())
    assert [("Aが遅い" in str(row), "Bが無い" in str(row)) for row in rows] == [(True, False), (False, True)]
    for row in rows:
        report = row["report"]
        assert isinstance(report, dict) and "decision" not in row
        assert report.keys() == {"observation", "origin", "evidence"} and report["origin"] == "worker-a"
        assert report["observation"] in pathlib.Path(report["evidence"]).read_text(encoding="utf-8")

    ops.results["queue"] = supervisor_records.CommandResult(True, "候補がある")
    ops.status[orchestrator] = "completed"
    due = NOW + periodic.INTERVAL_SECONDS
    supervisor.step(due, "gen-1")
    supervisor.step(due + 30, "gen-1")
    text = _deliver(supervisor, ops, due + 30 + supervisor_records.DELIVERY_DEADLINE_SECONDS)
    assert "未仕分けの改善点が2件ある" in text and "候補がある" in text


def _hold(name: str, at: float) -> None:
    path = state_paths.state_dir() / "improvement-intake.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    review_at = datetime.datetime.fromtimestamp(at, datetime.UTC).isoformat()
    rows[name] = {
        "report": {"observation": name},
        "decision": {"status": "waiting", "reason": "待つ", "reconsideration": {"kind": "time", "at": review_at}},
    }
    path.write_text(json.dumps(rows), encoding="utf-8")


def test_held_improvements_are_offered_once_when_their_review_time_comes(ops: FakeOps, started) -> None:
    supervisor, orchestrator = started()
    interval = periodic.INTERVAL_SECONDS

    def offered(index: int) -> list[str]:
        at, count = NOW + index * interval, len(ops.sent)
        periodic.record(supervisor.directory, orchestrator, list(periodic.KEYS), at=at)
        periodic.record_command(supervisor.directory, "queue", at - interval)
        for offset in (0, 30, 30 + supervisor_records.DELIVERY_DEADLINE_SECONDS):
            ops.status[orchestrator] = "completed"
            supervisor.step(at + offset, "gen-1")
        return re.findall(r"迎えた改善点の保留が(\d+)件", "".join(text for _, text in ops.sent[count:]))

    _hold("a", NOW + 2 * interval)
    assert not offered(1), "見直し時刻の前に知らせる"
    assert offered(2) == ["1"], "未仕分けがなく、キューの再判定にも渡すものがなくても知らせる"
    assert not offered(3), "変わらない保留を繰り返し知らせる"
    _hold("b", NOW)
    assert offered(4) == ["2"], "増えた保留を知らせない"
    _hold("a", NOW + 5 * interval - 60)
    assert offered(5) == ["2"], "保留し直して再び時刻を迎えた項目を知らせない"
    assert not offered(6)


def test_a_lane_on_an_ending_quota_is_told_once_per_quota_window(ops: FakeOps, started) -> None:
    supervisor, orchestrator = started()
    interval = periodic.INTERVAL_SECONDS
    reset = NOW + 20 * interval

    def told(index: int, *rows: tuple[str, float]) -> list[str]:
        at, count = NOW + index * interval, len(ops.sent)
        periodic.record(supervisor.directory, orchestrator, list(periodic.KEYS), at=at)
        periodic.record_command(supervisor.directory, "queue", at - interval)
        expiring = [
            supervisor_records.Expiring(
                lane=lane, title=lane, agent="w", engine="codex", resets_at=resets_at, text="14:30ごろに尽きる見込み"
            )
            for lane, resets_at in rows
        ]
        ops.results["queue"] = supervisor_records.CommandResult(False, expiring=expiring)
        for offset in (0, 30, 30 + supervisor_records.DELIVERY_DEADLINE_SECONDS):
            ops.status[orchestrator] = "completed"
            supervisor.step(at + offset, "gen-1")
        return re.findall(r"- (\S+)（担当 w）: 14:30ごろに", "".join(text for _, text in ops.sent[count:]))

    assert told(1, ("a", reset)) == ["a"]
    assert not told(2, ("a", reset + 1)), "解除予定が揺れただけで繰り返す"
    assert not told(3)
    assert told(4, ("a", reset), ("b", reset)) == ["b"], "見込みが一度消えたレーンを知らせ直す"
    assert told(21, ("a", reset + 7 * 86400)) == ["a"], "次の週の枠で知らせない"


def _delivery(body: str, sender: str = "worker-a") -> str:
    return message_format.auto_message(body, source="agents-notify", kind="delivery", attributes={"from": f"delegate:{sender}"})


def test_delivered_improvement_is_saved_before_end_and_keeps_first_source(
    tmp_path: pathlib.Path, ops: FakeOps, started
) -> None:
    supervisor, _ = started()
    line = "気付いた改善点: 最初の通知"
    nested = message_format.auto_message("気付いた改善点: 内部", source="test", kind="notice")
    examples = _delivery("気付いた改善点: 例1") + "\n\n" + _delivery("気付いた改善点: 例2")
    opening = examples.splitlines()[0]
    notice = _delivery(f"{examples}\n> 気付いた改善点: 引用\n```\n{examples}\n{opening}\n```\n{line}\n{nested}")
    assert not runtime_inserted.reported_improvement_lines(_delivery(line))
    ops.notice("worker-a", text=notice)
    _deliver(supervisor, ops, NOW + 5)
    (first,) = _intake()
    report = first["report"]
    assert isinstance(report, dict) and report["observation"] == line and report["origin"] == "worker-a"
    assert pathlib.Path(report["evidence"]).read_text(encoding="utf-8") == notice

    ops.end("worker-a", text=line + "\n" + _delivery("気付いた改善点: 終了本文内の例"))
    path = tmp_path / "notices.md"
    first_notice = _delivery(f'~~~\n{opening}\n~~~\n{line}\n<atk-auto source="test" kind="notice">例</atk-auto>')
    path.write_text(first_notice + "\n\n" + _delivery("気付いた改善点: 同時通知"), encoding="utf-8")
    ops.entries[-1]["row"]["notice_path"] = str(path)
    ops.notice("worker-a", text=_delivery("気付いた改善点: 別の担当", "worker-b"))
    _deliver(supervisor, ops, NOW + 10)
    original, second = _intake()
    assert original == first
    assert isinstance(second["report"], dict) and second["report"]["observation"] == "気付いた改善点: 同時通知"


def test_only_improvements_that_could_not_be_saved_are_handed_over(tmp_path: pathlib.Path, ops: FakeOps, started) -> None:
    supervisor, _ = started()
    path = state_paths.state_dir() / "improvement-intake.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{broken", encoding="utf-8")
    ops.notice("worker-a", text=_delivery("気付いた改善点: Cが重い"))
    ops.notice("worker-b", text="CIが失敗した")
    items = re.split(r"^(?=- \[)", _deliver(supervisor, ops, NOW + 5), flags=re.MULTILINE)[1:]
    assert ["改善点1件を受付へ保存できなかった" in item for item in items] == [True, False]
    assert path.read_text(encoding="utf-8") == "{broken", "読めない受付を書き換えない"


def test_lane_reason_recovers_after_read_error(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, started
) -> None:
    supervisor, first = started()
    directory = tmp_path / "supervisor"
    monkeypatch.setattr(judgment_module, "lanes", lambda: frozenset())
    judgment_module.update_lane_reason(directory, first, "公開は検収後")
    path = directory / "judgment.json"
    original = path.read_bytes()
    read = pathlib.Path.read_text
    failures = 0

    def transient(file: pathlib.Path, *args, **kwargs) -> str:
        nonlocal failures
        if file == path and failures < 2:
            failures += 1
            raise OSError("一時的な読み取りエラー")
        return read(file, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", transient)
    with pytest.raises(ValueError, match="読み取れない"):
        judgment_module.update_lane_reason(directory, first, "原本を置き換えない")
    assert path.read_bytes() == original
    ops.status[first] = "failed"
    supervisor.step(NOW + 700, "gen-2")
    assert supervisor.state.generation == 2
    assert "`judgment.json`を読めなかった" in ops.prompts[-1]
    assert "別名へ移して" not in ops.prompts[-1]
    assert "壊れていない" not in ops.prompts[-1]
    ops.status[first] = "failed"
    supervisor.step(NOW + 1400, "gen-2")
    assert supervisor.state.generation == 3
    assert "公開は検収後" in ops.prompts[-1]


def test_broken_lane_reason_record_is_kept_and_the_contract_asks_to_move_it_aside(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, started
) -> None:
    supervisor, first = started()
    directory = tmp_path / "supervisor"
    monkeypatch.setattr(judgment_module, "lanes", lambda: frozenset())
    path = directory / "judgment.json"
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError, match="読み取れない"):
        judgment_module.update_lane_reason(directory, first, "")
    ops.status[first] = "failed"
    supervisor.step(NOW + 700, "gen-2")
    assert supervisor.state.generation == 2
    contract = ops.prompts[-1]
    assert "`judgment.json`の内容が壊れていて読めない" in contract
    assert f"`{path}`を同じディレクトリの別名へ移して" in contract
    assert path.read_text(encoding="utf-8") == "{broken"
    path.rename(directory / "judgment.json.broken")
    judgment_module.update_lane_reason(directory, first, "退避の後に書き直した段取り")
    reason = judgment_module.lane_reason(directory)
    assert reason is not None and reason["text"] == "退避の後に書き直した段取り"


@pytest.mark.parametrize("path", ["turn_end", "in_turn"])
def test_user_and_note_only_messages_carry_the_receipt_step_on_both_delivery_paths(
    tmp_path: pathlib.Path, ops: FakeOps, tell, started, path: str
) -> None:
    supervisor, orchestrator = started()
    tell("--note", "なんでこのタイミングでMR作ってるの？")
    tell("--note", "時機外のMR。保留してbugfixで原因と再発防止まで進めて")
    ops.end("worker-a")
    if path == "turn_end":
        text = _deliver(supervisor, ops, NOW + 10)
    else:
        supervisor.step(NOW + 10, "gen-1")
        assert not ops.sent, "期限前はターンの途中へ割り込まない"
        supervisor.step(NOW + 10 + supervisor_records.DELIVERY_DEADLINE_SECONDS, "gen-1")
        assert len(ops.sent) == 1
        text = ops.sent[-1][1]
        assert supervisor.state.orchestrator == orchestrator
    assert text.count("受領時の操作: ") == 2
    blocks = text.split("\n- [")
    end_block = next(block for block in blocks if "worker-a" in block)
    assert "受領時の操作" not in end_block


@pytest.mark.parametrize("change", ["release", "replaces"])
def test_a_change_to_a_waiting_instruction_is_delivered(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    supervisor, orchestrator, notes = boxed(tmp_path, ops, monkeypatch)
    ident = put_former(notes, {"text": "本番のデータを整理する"})
    ops.status[orchestrator] = "completed"
    ops.replies = ["reserved"]
    supervisor.step(NOW + 100, "gen-1")
    assert ident in ops.wakes[-1][2]
    request = {"release": ident, "note": "やめる"}
    if change == "replaces":
        request = {"replaces": ident, "text": "消さない"}
    put_former(notes, request, ident)
    supervisor.step(NOW + 200, "gen-1")
    ops.settle(supervisor_records.Delivery.ACCEPTED)
    for offset in range(3):
        ops.status[orchestrator] = "completed"
        supervisor.step(NOW + 300 + offset * 700, "gen-1")
    delivered = "".join(text for _, text in ops.sent[1:])
    assert ("やめる" if change == "release" else "消さない") in delivered


@pytest.mark.parametrize("change", ["release", "replaces"])
@pytest.mark.parametrize("original", ["accepted", "not_delivered", "unconfirmed"])
@pytest.mark.parametrize("via", ["direct", "unsent", "unseen"])
def test_a_changed_instruction_never_returns_however_the_waiting_message_ends(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, change: str, original: str, via: str
) -> None:
    supervisor, orchestrator, notes = boxed(tmp_path, ops, monkeypatch)
    oldest = put_former(notes, {"text": "最初の指示"})
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 100, "gen-1")
    ident = put_former(notes, {"replaces": oldest, "text": "本番のデータを整理する"}, oldest)

    ops.replies = ["reserved"]
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 200, "gen-1")
    assert ident in ops.wakes[-1][2]
    if via != "direct":
        ident = put_former(notes, {"replaces": ident, "text": "途中の指示"}, ident)
    if via == "unsent":
        ops.status[orchestrator] = "running"
        supervisor.step(NOW + 270, "gen-1")
        assert ident in {item["id"] for item in supervisor.state.pending}
    request = {"release": ident, "note": "やめる"}
    if change == "replaces":
        request = {"replaces": ident, "text": "消さない"}
    put_former(notes, request, ident)
    for offset in range(4):
        if offset == 1:
            ops.settle(supervisor_records.Delivery(original))
        ops.status[orchestrator] = "completed"
        supervisor.step(NOW + 300 + offset * 100, "gen-1")
    assert not supervisor.state.wake_attempts and not supervisor.state.pending
    assert sum("本番のデータを整理する" in text for _, _, text in ops.wakes) == 1
    assert "途中の指示" not in "".join(text for _, text in ops.sent)
    assert ("やめる" if change == "release" else "消さない") in "".join(text for _, text in ops.sent)


@pytest.mark.parametrize(
    "argv",
    [
        ("lane-01を先に取り込む",),
        ("当面は止める", "--keep", "--until", "解除"),
        ("--replace", "msg-1-x-1", "別の文面"),
        ("--keep",),
    ],
    ids=["text", "keep", "replace", "flag-only"],
)
def test_an_instruction_of_the_user_is_pointed_to_the_awi(tmp_path: pathlib.Path, tell, argv: tuple[str, ...]) -> None:
    code, out = tell(*argv)
    assert code == tell_cli.USAGE_ERROR and "atk wi add --body-file" in out
    assert _messages(tmp_path) == 0


def test_a_kept_instruction_of_the_previous_version_is_handed_over_once(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    directory = tmp_path / "supervisor"
    supervisor = sv.Supervisor(directory, ops)
    supervisor.step(NOW, "gen-1")
    saved = json.loads((directory / "state.json").read_text(encoding="utf-8"))
    saved["kept"] = [{"id": "msg-1", "text": "従量課金を控える", "at": NOW, "until": "月末"}]
    (directory / "state.json").write_text(json.dumps(saved), encoding="utf-8")
    (directory / "contract.md").write_text("前のバージョンの契約", encoding="utf-8")
    again = sv.Supervisor(directory, ops)
    text = _deliver(again, ops, NOW + 10)
    assert "従量課金を控える" in text and "外す条件: 月末" in text and "先行適用を書く" in text
    assert not (directory / "contract.md").exists()
    later = sv.Supervisor(directory, ops)
    assert not later.state.pending
