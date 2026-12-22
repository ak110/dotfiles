"""`atk wi process-loop tell`の伝言がオーケストレーターと契約へ届く振る舞い。  pyfltr: allow-comment

対象は注記・時刻・続けて守る指示・取り消し・置き換えである。

伝言は公開の`tell`でprivate-notesの共有の受付へ書き、スーパーバイザーの点検で届ける。交代は合成した状態で起こす。
"""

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
from agent_toolkit._common import message_format, runtime_inserted, state_paths
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._testing.message_box_support import boxed, clone

pytestmark = pytest.mark.cpu_limit(1.5, reason="伝言ごとに実Gitのprivate-notesの複製とbareのremoteで取得・commit・pushする")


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


def _contract(tmp_path: pathlib.Path) -> str:
    return (tmp_path / "supervisor" / "contract.md").read_text(encoding="utf-8")


def _deliver(supervisor: sv.Supervisor, ops: FakeOps, at: float) -> str:
    orchestrator = supervisor.state.orchestrator
    assert orchestrator is not None
    ops.status[orchestrator] = "completed"
    count = len(ops.sent)
    supervisor.step(at, "gen-1")
    assert len(ops.sent) == count + 1
    return ops.sent[-1][1]


def _rotate_three_times(
    supervisor: sv.Supervisor, ops: FakeOps, directory: pathlib.Path, first: str, base: float
) -> tuple[str, str, str]:
    """配布物の更新、オーケストレーターの停止、オーケストレーターの求めで3回交代する。  pyfltr: allow-comment"""
    ops.status[first] = "completed"
    supervisor.step(base + 20, "gen-2")
    ops.status[first] = "completed"
    supervisor.step(base + 20 + sv.DISTRIBUTION_QUIET_SECONDS, "gen-2")
    second = supervisor.state.orchestrator
    assert second not in (None, first)
    ops.status[second] = "failed"
    supervisor.step(base + 700, "gen-2")
    third = supervisor.state.orchestrator
    assert third not in (None, first, second)
    (directory / "handoff.json").write_text(json.dumps({"session_id": third}), encoding="utf-8")
    ops.status[third] = "completed"
    supervisor.step(base + 710, "gen-2")
    fourth = supervisor.state.orchestrator
    assert fourth not in (None, first, second, third)
    assert second is not None and third is not None and fourth is not None
    return second, third, fourth


def test_kept_instruction_reaches_every_successor_until_released(tmp_path: pathlib.Path, ops: FakeOps, tell, started) -> None:
    """続けて守る指示は、理由の違う交代を続けても後任の契約に残り、取り消しで消える。  pyfltr: allow-comment"""
    supervisor, first = started()
    code, out = tell("当面はdotfilesのWIだけを選ぶ", "--keep", "--said-at", "2026-12-07T11:19+09:00")
    assert code == 0
    kept = _id(out)
    _, out = tell("lane-02を止めて")
    once = _id(out)
    text = _deliver(supervisor, ops, NOW + 10)
    assert "当面はdotfilesのWIだけを選ぶ" in text and "続けて守る指示" in text
    assert "lane-02を止めて" in text
    assert "当面はdotfilesのWIだけを選ぶ" in _contract(tmp_path) and "lane-02を止めて" not in _contract(tmp_path)
    said = datetime.datetime.fromisoformat("2026-12-07T11:19+09:00").timestamp()
    assert f"{supervisor_lines.clock(said)}の発話" in _contract(tmp_path) and f"{supervisor_lines.clock(said)}の発話" in text  # noqa: SLF001

    base = NOW + sv.DISTRIBUTION_MIN_AGE_SECONDS
    _rotate_three_times(supervisor, ops, tmp_path / "supervisor", first, base)
    assert len(ops.contracts) >= 4
    assert all(f"[{kept}]" in contract and "当面はdotfilesのWIだけを選ぶ" in contract for contract in ops.contracts[-3:])
    assert all(once not in contract for contract in ops.contracts)

    code, _ = tell("--release", kept)
    assert code == 0
    text = _deliver(supervisor, ops, base + 720)
    assert f"[{kept}]を取り消した" in text
    assert kept not in _contract(tmp_path)
    assert tell("--release", kept)[0] == tell_cli.USAGE_ERROR, "取り消し済みのIDは拒否する"


def test_note_is_a_separate_heading_and_is_not_kept(tmp_path: pathlib.Path, ops: FakeOps, tell, started) -> None:
    supervisor, _ = started()
    tell("レビューを先に終える", "--keep", "--note", "process-wi SKILLの手順5を参照")
    text = _deliver(supervisor, ops, NOW + 10)
    instruction = next(line for line in text.splitlines() if "ユーザーの指示（/intervene経由）" in line)
    assert "process-wi SKILLの手順5" not in instruction
    assert f"{supervisor_lines.NOTE_HEADING}: process-wi SKILLの手順5を参照" in text
    assert "レビューを先に終える" in _contract(tmp_path) and "手順5" not in _contract(tmp_path)


@pytest.mark.parametrize(
    ("note", "marker"),
    [
        ("処理中のWI 20261208-102619-001.mdへ訂正を追記した", "20261208-102619-001"),
        ("CI修正のレーンを先に単独で統合して", "CI修正"),
    ],
    ids=["fact", "request"],
)
def test_a_note_only_message_arrives_under_the_note_heading_alone(
    tmp_path: pathlib.Path, ops: FakeOps, tell, started, note: str, marker: str
) -> None:
    """注記だけの伝言は、事実でも送り手の依頼でも、ユーザーの指示の見出しなしで1回だけ届き、契約に残らない。

    2026-12-08に、/interveneの会話が自分で足した訂正の所在や自分の依頼を送るため、ユーザーへ尋ねた事例の再現。
    pyfltr: allow-comment
    """
    supervisor, _ = started()
    code, out = tell("--note", note)
    assert code == 0
    ident = _id(out)
    text = _deliver(supervisor, ops, NOW + 10)
    assert f"[{ident}] {supervisor_lines.NOTE_HEADING}: {note}" in text
    assert "ユーザーの指示（/intervene経由" not in text
    assert marker not in _contract(tmp_path), "注記は契約に残さない"
    ops.end("worker-a")
    assert ident not in _deliver(supervisor, ops, NOW + 20), "注記は1回だけ届く"


@pytest.mark.parametrize(
    "extra",
    [("--keep",), ("--said-at", "2026-12-08T11:07"), ("--replace", "msg-0-x-0")],
    ids=["keep", "said-at", "replace"],
)
def test_a_note_only_message_rejects_options_for_user_instructions(
    tmp_path: pathlib.Path, tell, extra: tuple[str, ...]
) -> None:
    code, out = tell("--note", "記録の所在", *extra)
    assert code == tell_cli.USAGE_ERROR and "注記だけの伝言には--keep・--said-at・--replaceを渡さない" in out
    assert _messages(tmp_path) == 0, "拒否した時は何も書かない"


def test_release_withdraws_undelivered_and_announces_delivered_messages(
    tmp_path: pathlib.Path, ops: FakeOps, tell, started
) -> None:
    supervisor, _ = started()
    _, out = tell("lane-01を先に統合する", "--keep")
    pending = _id(out)
    assert tell("--release", pending)[0] == 0
    ops.end("worker-a")
    text = _deliver(supervisor, ops, NOW + 10)
    assert "lane-01を先に統合する" not in text and "取り消した" not in text, "未配達の伝言は配達せずに取り下げる"
    assert "有効なユーザーの指示" not in _contract(tmp_path)

    _, out = tell("lane-02を止めて")
    once = _id(out)
    _deliver(supervisor, ops, NOW + 20)
    tell("--release", once)
    assert f"[{once}]を取り消した" in _deliver(supervisor, ops, NOW + 30), "配達済みの一回限りの伝言は定型の知らせを届ける"

    before = json.dumps(supervisor.state.pending)
    code, out = tell("--release", "msg-0-x-0")
    assert code == tell_cli.USAGE_ERROR and "伝言msg-0-x-0は存在しないIDのため、何も変えなかった" in out
    code, out = tell("--replace", once, "別の文面")
    assert code == tell_cli.USAGE_ERROR and f"{once}は取り消し済みのIDのため、何も変えなかった" in out
    supervisor.step(NOW + 40, "gen-1")
    assert json.dumps(supervisor.state.pending) == before
    assert _messages(tmp_path) == 4, "拒否した時は何も書かない"


def test_agent_release_needs_reason_and_is_not_announced_as_user_withdrawal(
    tmp_path: pathlib.Path, ops: FakeOps, tell, started, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, _ = started()
    kept = _id(tell("更新は3時間に1回にする", "--keep")[1])
    _deliver(supervisor, ops, NOW + 10)
    monkeypatch.setattr(tell_cli, "is_agent_environment", lambda: True)
    code, out = tell("--release", kept)
    assert code == tell_cli.USAGE_ERROR and "取り消しに理由が無い" in out
    assert _messages(tmp_path) == 1, "拒否した時は何も書かない"

    assert tell("--release", kept, "--note", "手順へ反映したので残す指定だけを外す")[0] == 0
    text = _deliver(supervisor, ops, NOW + 20)
    assert f"[{kept}]を取り消した" in text and "手順へ反映したので残す指定だけを外す" in text
    assert "ユーザーが伝言" not in text and "担当への指示を保つ" in text
    assert kept not in _contract(tmp_path)


def test_removal_condition_is_required_from_agents_and_kept_until_release(
    tmp_path: pathlib.Path, ops: FakeOps, tell, started, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, _ = started()
    monkeypatch.setattr(tell_cli, "is_agent_environment", lambda: True)
    code, out = tell("更新は3時間に1回にする", "--keep")
    assert code == tell_cli.USAGE_ERROR and "外す条件が無い" in out
    assert tell("更新は3時間に1回にする", "--until", "手順の反映")[0] == tell_cli.USAGE_ERROR
    assert _messages(tmp_path) == 0, "拒否した時は何も書かない"

    kept = _id(tell("更新は3時間に1回にする", "--keep", "--until", "手順の反映")[1])
    assert "外す条件: 手順の反映" in _deliver(supervisor, ops, NOW + 10)
    replacement = _id(tell("更新は4時間に1回にする", "--replace", kept)[1])
    _deliver(supervisor, ops, NOW + 20)
    contract = _contract(tmp_path)
    assert f"[{replacement}]" in contract and "外す条件: 手順の反映" in contract, "置き換えは外す条件を引き継ぐ"

    undelivered = _id(tell("レビューを先に終える", "--keep", "--until", "12/20の期限")[1])
    tell("レビューを後にする", "--replace", undelivered)
    _deliver(supervisor, ops, NOW + 30)
    contract = _contract(tmp_path)
    assert "レビューを後にする\n  外す条件: 12/20の期限" in contract, "未配達の指示の置き換えも外す条件を引き継ぐ"


def test_only_the_current_orchestrator_may_release_from_a_delegated_conversation(
    tmp_path: pathlib.Path, ops: FakeOps, tell, started, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, orchestrator = started()
    kept = _id(tell("指示A", "--keep")[1])
    _deliver(supervisor, ops, NOW + 10)
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    monkeypatch.setattr(tell_cli, "is_agent_environment", lambda: True)
    monkeypatch.setattr(tell_cli.orchestrator_identity, "own_session", lambda: "worker-a")
    assert tell("--release", kept, "--note", "規範へ反映済み")[0] == tell_cli.USAGE_ERROR

    monkeypatch.setattr(tell_cli.orchestrator_identity, "own_session", lambda: orchestrator)
    assert tell("指示B", "--keep", "--until", "期限")[0] == tell_cli.USAGE_ERROR, "オーケストレーターはユーザーの指示を足せない"
    assert tell("--release", kept)[0] == tell_cli.USAGE_ERROR, "理由は省けない"
    assert tell("--release", kept, "--note", "規範へ反映済み")[0] == 0
    assert "規範へ反映済み" in _deliver(supervisor, ops, NOW + 20)
    assert kept not in _contract(tmp_path)


def test_replace_rewrites_only_the_replaced_kept_item(tmp_path: pathlib.Path, ops: FakeOps, tell, started) -> None:
    supervisor, _ = started()
    _, out = tell("指示A", "--keep")
    first = _id(out)
    _, out = tell("指示B", "--keep")
    second = _id(out)
    _deliver(supervisor, ops, NOW + 10)
    code, out = tell("指示A2", "--replace", first)
    assert code == 0
    replacement = _id(out)
    assert replacement not in (first, second)
    text = _deliver(supervisor, ops, NOW + 20)
    assert f"[{replacement}]は[{first}]を置き換える" in text and "指示A2" in text
    contract = _contract(tmp_path)
    assert f"[{replacement}]" in contract and "指示A2" in contract and first not in contract
    assert contract.index("指示A2") < contract.index("指示B"), "置き換えは同じ項目の位置で行い、他の項目は変えない"
    assert f"[{second}]" in contract


def test_delegated_conversations_cannot_tell_release_or_replace(
    tmp_path: pathlib.Path, ops: FakeOps, tell, monkeypatch: pytest.MonkeyPatch, started
) -> None:
    started()
    _, out = tell("指示A")
    sent = _id(out)
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    for argv in (("指示B", "--keep"), ("--release", sent), ("指示C", "--replace", sent)):
        code, out = tell(*argv)
        assert code == tell_cli.USAGE_ERROR and "ユーザーが起動したセッションだけ" in out
    assert _messages(tmp_path) == 1


@pytest.mark.parametrize("depth", [1, 2])
def test_releasing_an_undelivered_replacement_releases_the_replaced_kept_item(
    tmp_path: pathlib.Path, ops: FakeOps, tell, depth: int, started
) -> None:
    """未配達の置き換え（1段と2段）を取り消すと、置き換えられていた配達済みの指示も取り消す。  pyfltr: allow-comment"""
    supervisor, _ = started()
    _, out = tell("指示A", "--keep")
    original = _id(out)
    _deliver(supervisor, ops, NOW + 10)
    latest = original
    for step in range(depth):
        _, out = tell(f"指示A{step + 2}", "--replace", latest)
        latest = _id(out)
    assert tell("--release", latest)[0] == 0
    text = _deliver(supervisor, ops, NOW + 20)
    assert f"[{original}]を取り消した" in text
    assert "指示A2" not in text
    assert original not in _contract(tmp_path) and "指示A" not in _contract(tmp_path)
    assert tell("--release", original)[0] == tell_cli.USAGE_ERROR


def test_lane_reason_reaches_every_successor_until_cleared(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], started
) -> None:
    """段取りは理由の違う交代を続けても後任の契約に1件だけ残り、書き直すと置き換わり、消すと消える。  pyfltr: allow-comment"""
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

    judgment(first, "lane-reason", "--text", "Codexの枠待ち。lane-01の統合後にレーンを足す")
    with pytest.raises(ValueError, match="現在のオーケストレーター"):
        judgment("someone-else", "lane-reason", "--text", "他の会話からは記録しない")

    base = NOW + sv.DISTRIBUTION_MIN_AGE_SECONDS
    _, _, fourth = _rotate_three_times(supervisor, ops, directory, first, base)
    assert len(ops.contracts) >= 4
    for contract in ops.contracts[-3:]:
        assert sv.LANE_REASON_HEADING in contract and "Codexの枠待ち" in contract

    judgment(fourth, "lane-reason", "--text", "起動はlane-02を先にする")
    (directory / "handoff.json").write_text(json.dumps({"session_id": fourth}), encoding="utf-8")
    ops.status[fourth] = "completed"
    supervisor.step(base + 720, "gen-2")
    fifth = supervisor.state.orchestrator
    assert fifth not in (None, fourth)
    contract = ops.contracts[-1]
    assert contract.count(sv.LANE_REASON_HEADING) == 1 and "起動はlane-02を先にする" in contract
    assert "Codexの枠待ち" not in contract

    assert fifth is not None
    judgment(fifth, "lane-reason", "--clear")
    (directory / "handoff.json").write_text(json.dumps({"session_id": fifth}), encoding="utf-8")
    ops.status[fifth] = "completed"
    supervisor.step(base + 730, "gen-2")
    assert supervisor.state.orchestrator not in (None, fifth)
    assert sv.LANE_REASON_HEADING not in ops.contracts[-1]


def test_retired_directives_are_not_read_and_vanish_on_the_next_write(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, started
) -> None:
    """旧版が残した`directives`は後任の契約に載せず、次に段取りを書いた時に記録から消える。  pyfltr: allow-comment"""
    supervisor, first = started()
    directory = tmp_path / "supervisor"
    path = directory / "judgment.json"
    path.write_text(
        json.dumps({"directives": [{"id": "dir-1", "text": "旧版の判断", "at": NOW}], "directive_seq": 1}), encoding="utf-8"
    )
    monkeypatch.setattr(judgment_module, "lanes", lambda: frozenset())
    judgment_module.update_lane_reason(directory, first, "枠待ち")
    assert set(json.loads(path.read_text(encoding="utf-8"))) == {"lane_reason"}
    ops.status[first] = "failed"
    supervisor.step(NOW + 700, "gen-2")
    assert supervisor.state.orchestrator not in (None, first)
    assert "旧版の判断" not in ops.contracts[-1] and "枠待ち" in ops.contracts[-1]


def _intake() -> list[dict[str, object]]:
    path = state_paths.state_dir() / "improvement-intake.json"
    return list(json.loads(path.read_text(encoding="utf-8")).values()) if path.exists() else []


def test_worker_improvements_are_saved_unsorted_and_wait_for_the_next_reassessment(
    tmp_path: pathlib.Path, ops: FakeOps, started
) -> None:
    """担当の返却と通知の改善点は所在と原文のまま受付へ入り、件数はキューの再判定を渡す時に添える。  pyfltr: allow-comment

    コードブロックの中の標識は保存せず、同じ担当が通知と返却に残した同じ行は1件にする。
    """
    supervisor, orchestrator = started()
    ops.notice("worker-a", text="気付いた改善点: Aが遅い")
    ops.end(
        "worker-a",
        text="状態: completed\n気付いた改善点: Aが遅い\n- 気付いた改善点: Bが無い\n```text\n気付いた改善点: 例\n```\n",
    )
    text = _deliver(supervisor, ops, NOW + 5)
    assert "improvement-intake" not in text, "1件ごとの扱いの案内を添えない"
    rows = _intake()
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
    """読めない間は段取りを書き換えず、後任の契約に読めなかったと示し、次に読めれば元の段取りを渡す。  pyfltr: allow-comment"""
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
    second = supervisor.state.orchestrator
    assert second not in (None, first)
    assert "`judgment.json`を読めなかった" in ops.contracts[-1]
    assert "別名へ移して" not in ops.contracts[-1]
    assert "壊れていない" not in ops.contracts[-1]
    ops.status[second] = "failed"
    supervisor.step(NOW + 1400, "gen-2")
    assert supervisor.state.orchestrator not in (None, first, second)
    assert "公開は検収後" in ops.contracts[-1]


def test_broken_lane_reason_record_is_kept_and_the_contract_asks_to_move_it_aside(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, started
) -> None:
    """壊れた記録は書き換えでも拒否されるため、後任へ退避を先に案内し、記録を変えない。  pyfltr: allow-comment"""
    supervisor, first = started()
    directory = tmp_path / "supervisor"
    monkeypatch.setattr(judgment_module, "lanes", lambda: frozenset())
    path = directory / "judgment.json"
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError, match="読み取れない"):
        judgment_module.update_lane_reason(directory, first, "")
    ops.status[first] = "failed"
    supervisor.step(NOW + 700, "gen-2")
    assert supervisor.state.orchestrator not in (None, first)
    contract = ops.contracts[-1]
    assert "`judgment.json`の内容が壊れていて読めない" in contract
    assert f"`{path}`を同じディレクトリの別名へ移して" in contract
    assert path.read_text(encoding="utf-8") == "{broken"
    path.rename(directory / "judgment.json.broken")
    judgment_module.update_lane_reason(directory, supervisor.state.orchestrator, "退避の後に書き直した段取り")
    reason = judgment_module.lane_reason(directory)
    assert reason is not None and reason["text"] == "退避の後に書き直した段取り"


@pytest.mark.parametrize("path", ["turn_end", "in_turn"])
def test_user_and_note_only_messages_carry_the_receipt_step_on_both_delivery_paths(
    tmp_path: pathlib.Path, ops: FakeOps, tell, started, path: str
) -> None:
    """ユーザーの指示と注記だけの伝言には受領時の操作の行が付き、担当のturn終了には付かない。

    通常の配送（turnの区切り）と実行中の追送（期限を超えた割り込み）の両方で同じ文面が届く。
    2026-12-14に、是正の伝言を判断の置き換えだけで処理済みにし、交代で是正が消えた事例による。
    pyfltr: allow-comment
    """
    supervisor, orchestrator = started()
    tell("なんでこのタイミングでMR作ってるの？")
    tell("--note", "時機外のMR。保留してbugfixで原因と再発防止まで進めて")
    ops.end("worker-a")
    if path == "turn_end":
        text = _deliver(supervisor, ops, NOW + 10)
    else:
        supervisor.step(NOW + 10, "gen-1")
        assert not ops.sent, "期限前はturnの途中へ割り込まない"
        ops.replies.append("steered")
        supervisor.step(NOW + 10 + supervisor_records.DELIVERY_DEADLINE_SECONDS, "gen-1")
        assert len(ops.sent) == 1
        text = ops.sent[-1][1]
        assert supervisor.state.orchestrator == orchestrator
    assert text.count(supervisor_lines.RECEIPT_LINE.strip()) == 2
    blocks = text.split("\n- [")
    end_block = next(block for block in blocks if "worker-a" in block)
    assert "受領時の操作" not in end_block


@pytest.mark.parametrize("change", ["release", "replaces"])
def test_a_change_to_an_unconfirmed_instruction_is_delivered(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """送信の応答を失い、受理を確かめている間の取り消しと置き換えは、届いた指示の後に届ける。  pyfltr: allow-comment"""
    supervisor, orchestrator, notes = boxed(tmp_path, ops, monkeypatch)
    ident = f"msg-{message_box.post(notes, {'at': NOW, 'text': '本番のデータを整理する', 'keep': True}).stem}"
    ops.status[orchestrator] = "completed"
    ops.replies = ["lost_response"]
    ops.hidden_wake_receipts = True
    supervisor.step(NOW + 100, "gen-1")
    assert ident in ops.sent[-1][1]
    request: message_box.Message = {"at": NOW, "release": ident, "note": "やめる"}
    if change == "replaces":
        request = {"at": NOW, "replaces": ident, "text": "消さない"}
    message_box.post(notes, request, target=ident)
    supervisor.step(NOW + 200, "gen-1")
    ops.hidden_wake_receipts = False
    for offset in range(3):
        ops.status[orchestrator] = "completed"
        supervisor.step(NOW + 300 + offset * 700, "gen-1")
    delivered = "".join(text for _, text in ops.sent[1:])
    assert ("やめる" if change == "release" else "消さない") in delivered
    assert [row["text"] for row in supervisor.state.kept] == ([] if change == "release" else ["消さない"])


@pytest.mark.parametrize("change", ["release", "replaces"])
@pytest.mark.parametrize("original", ["first", "last", "not_delivered"])
@pytest.mark.parametrize("via", ["direct", "unsent", "unseen"])
def test_a_changed_instruction_never_returns_whichever_receipt_settles_first(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, change: str, original: str, via: str
) -> None:
    """変えた後の古い指示は、受理がどの順で確定しても、一覧へ戻らず、送り直されない。  pyfltr: allow-comment

    `unsent`は、まだ送っていない置き換えを挟んで変える。`unseen`は、その置き換えと変更を1回の点検で受け取る。
    """
    supervisor, orchestrator, notes = boxed(tmp_path, ops, monkeypatch)
    oldest = f"msg-{message_box.post(notes, {'at': NOW, 'text': '最初の指示', 'keep': True}).stem}"
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 100, "gen-1")
    assert [row["text"] for row in supervisor.state.kept] == ["最初の指示"]
    ident = (
        f"msg-{message_box.post(notes, {'at': NOW, 'replaces': oldest, 'text': '本番のデータを整理する'}, target=oldest).stem}"
    )

    settled: dict[str, supervisor_records.WakeResult] = {}
    waiting = supervisor_records.WakeResult.UNCONFIRMED
    monkeypatch.setattr(ops, "wake_status", lambda _session, delivery: settled.get(delivery, waiting))
    ops.replies = ["lost_response"]
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 200, "gen-1")
    first = ops.wakes[-1][1]
    assert ident in ops.sent[-1][1]
    if via != "direct":
        middle: message_box.Message = {"at": NOW, "replaces": ident, "text": "途中の指示"}
        ident = f"msg-{message_box.post(notes, middle, target=ident).stem}"
    if via == "unsent":
        ops.status[orchestrator] = "running"
        supervisor.step(NOW + 270, "gen-1")
        assert ident in {item["id"] for item in supervisor.state.pending}
    request: message_box.Message = {"at": NOW, "release": ident, "note": "やめる"}
    if change == "replaces":
        request = {"at": NOW, "replaces": ident, "text": "消さない"}
    message_box.post(notes, request, target=ident)
    if original == "first":
        settled[first] = supervisor_records.WakeResult.ACCEPTED
    for offset in range(4):
        if offset == 2:
            settled.setdefault(first, supervisor_records.WakeResult.ACCEPTED)
            if original == "not_delivered":
                settled[first] = supervisor_records.WakeResult.RETRY
        ops.status[orchestrator] = "completed"
        supervisor.step(NOW + 300 + offset * 700, "gen-1")
    assert not supervisor.state.wake_attempts and not supervisor.state.pending
    assert sum("本番のデータを整理する" in text for _, text in ops.sent) == 1
    assert "途中の指示" not in "".join(text for _, text in ops.sent)
    assert ("やめる" if change == "release" else "消さない") in "".join(text for _, text in ops.sent)
    assert [row["text"] for row in supervisor.state.kept] == ([] if change == "release" else ["消さない"])


def test_the_release_condition_survives_replacing_an_instruction_known_only_from_the_contract(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """受付に記録の無い指示の外す条件は、続けて置き換えても残る。  pyfltr: allow-comment"""
    supervisor, orchestrator, notes = boxed(tmp_path, ops, monkeypatch)
    target = "msg-1-legacy-1"
    supervisor.state.kept = [{"id": target, "text": "古い指示", "at": NOW, "until": "条件X"}]
    for offset, text in enumerate(["1回目", "2回目"]):
        request: message_box.Message = {"at": NOW, "replaces": target, "text": text}
        target = f"msg-{message_box.post(notes, request, target=target, known=[target]).stem}"
        ops.status[orchestrator] = "completed"
        supervisor.step(NOW + 100 + offset * 700, "gen-1")
    assert [(row["text"], row.get("until")) for row in supervisor.state.kept] == [("2回目", "条件X")]


def test_a_replacement_saved_by_an_older_version_keeps_the_release_condition(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧版が保存した未配達の置き換えは、置き換える指示の外す条件を引き継ぐ。  pyfltr: allow-comment"""
    supervisor, orchestrator, _ = boxed(tmp_path, ops, monkeypatch)
    supervisor.state.kept = [{"id": "msg-a", "text": "古い指示", "at": NOW, "until": "条件X"}]
    supervisor.state.pending.append({"id": "msg-b", "text": "新しい指示", "replaces": "msg-a", "keep": True})
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 100, "gen-1")
    assert [(row["text"], row.get("until")) for row in supervisor.state.kept] == [("新しい指示", "条件X")]
