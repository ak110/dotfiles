from __future__ import annotations

import json
import pathlib
import time

import pytest

from agent_toolkit._atk import lane_result
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop import supervisor_lines, supervisor_records
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _ids, _started
from agent_toolkit._atk.loop_state import publication_scope
from agent_toolkit._common import display_time
from agent_toolkit._testing import scheduled_release_support


def test_the_next_action_of_a_worker_end_reaches_the_orchestrator(tmp_path: pathlib.Path) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    action = "後任を起動する: atk agents start --handoff-from worker-a\n応答待ち（返却から 5 秒）"
    ops.end("worker-a", status="failed", next_action=action)
    ops.end("worker-b")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    text = ops.sent[0][1]
    item = text[text.index("worker-a") : text.index("worker-b")]
    assert "後任を起動する: atk agents start --handoff-from worker-a" in item
    assert "応答待ち（返却から 5 秒）" in item
    assert "次の操作" not in text[text.index("worker-b") :], "案内の無い終了には付けない"


@pytest.fixture(name="scheduled")
def _scheduled(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = scheduled_release_support.configure(tmp_path / "scheduled")
    monkeypatch.setattr(publication_scope, "repositories", lambda: {"repo": {"path": str(repo), "process_loop": True}})


@pytest.mark.usefixtures("scheduled")
@pytest.mark.parametrize(
    ("cutoff_hour", "slot_hour"),
    [(2, 3), (7, 8), (11, 12), (16, 17), (21, 22)],
)
def test_each_release_cutoff_wakes_the_orchestrator_just_after_it_passes(
    tmp_path: pathlib.Path, cutoff_hour: int, slot_hour: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(publication_scope, "release_due_here", lambda: False)
    cutoff = time.mktime((2026, 12, 9, cutoff_hour, 0, 0, 0, 0, -1))
    ops = FakeOps(tmp_path)
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(cutoff - 60, "gen-1")
    orchestrator = supervisor.state.orchestrator
    assert orchestrator is not None
    ops.status[orchestrator] = "completed"

    supervisor.step(cutoff - 1, "gen-1")
    assert not ops.sent, "締切の前は便の締切で起こさない"

    supervisor.step(cutoff + 1, "gen-1")
    assert not ops.sent, "担当する巡回先がなければ締切の後も起こさない"
    monkeypatch.setattr(publication_scope, "release_due_here", lambda: True)
    supervisor.step(cutoff + 2, "gen-1")
    slot = time.mktime((2026, 12, 9, slot_hour, 0, 0, 0, 0, -1))
    assert len(ops.sent) == 1
    expected = f"リリースの便（{supervisor_lines.clock(slot)}）の締切（{supervisor_lines.clock(cutoff)}）を過ぎた"
    assert expected in ops.sent[0][1]
    assert "リリースするか見送りかを決め、リポジトリごとの結果か見送りの理由を記録へ残す" in ops.sent[0][1]


def test_release_cutoff_lists_only_manual_repositories_responsible_here(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_toolkit._atk import publisher

    auto_repo = scheduled_release_support.configure(tmp_path / "dotfiles")
    manual_repo = tmp_path / "pyfltr"
    manual_repo.mkdir()
    remote_repo = scheduled_release_support.configure(tmp_path / "gv")

    here = publisher.Publisher(host="euryale", user="aki", system="Linux")
    remote = publisher.Publisher(host="stheno", user="ms", system="Windows")
    repos = {
        "github.com/ak110/dotfiles": {"path": str(auto_repo), "process_loop": True},
        "github.com/ak110/pyfltr": {"path": str(manual_repo), "process_loop": True},
        "github.com/ak110/gv": {"path": str(remote_repo), "process_loop": True},
    }
    owners = {
        "github.com/ak110/dotfiles": here,
        "github.com/ak110/pyfltr": here,
        "github.com/ak110/gv": remote,
    }
    monkeypatch.setattr(publication_scope, "repositories", lambda: repos)
    monkeypatch.setattr(publisher, "here", lambda: here)
    monkeypatch.setattr(publisher, "get_publisher", lambda name: owners.get(name))

    cutoff = time.mktime((2026, 12, 9, 11, 0, 0, 0, 0, -1))
    ops = FakeOps(tmp_path)
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(cutoff - 60, "gen-1")
    orchestrator = supervisor.state.orchestrator
    assert orchestrator is not None
    ops.status[orchestrator] = "completed"

    def after_cutoff() -> bool:
        (auto_repo / "pyproject.toml").unlink()
        return True

    monkeypatch.setattr(publication_scope, "release_due_here", after_cutoff)
    supervisor.step(cutoff + 2, "gen-1")
    assert not (auto_repo / "pyproject.toml").exists()
    assert len(ops.sent) == 1
    body = ops.sent[0][1]
    assert "自動便の対象（github.com/ak110/dotfiles）は重ねて起動せず" in body
    assert "自分で判断するリポジトリ（github.com/ak110/pyfltr）" in body
    assert "github.com/ak110/gv" not in body
    assert "リポジトリごとの結果か見送りの理由を記録へ残す" in body


def _rotate(supervisor: sv.Supervisor, now: float, ops: FakeOps) -> str:
    previous = supervisor.state.orchestrator
    assert previous is not None
    ops.status[previous] = "completed"
    (supervisor.directory / "handoff.json").write_text(json.dumps({"session_id": previous}), encoding="utf-8")
    generation = supervisor.state.generation
    supervisor.step(now, "gen-1")
    assert supervisor.state.generation == generation + 1
    return previous


@pytest.mark.usefixtures("scheduled")
@pytest.mark.parametrize("lost_delivery", [False, True])
def test_a_release_cutoff_survives_a_rotation_until_its_delivery_is_confirmed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, lost_delivery: bool
) -> None:
    monkeypatch.setattr(publication_scope, "release_due_here", lambda: True)
    cutoff = time.mktime((2026, 12, 9, 11, 0, 0, 0, 0, -1))
    line = f"の締切（{supervisor_lines.clock(cutoff)}）を過ぎた"
    ops = FakeOps(tmp_path)
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(cutoff - 60, "gen-1")
    first = supervisor.state.orchestrator
    assert first is not None
    if lost_delivery:
        ops.status[first] = "completed"
        ops.replies = ["not_delivered"]
        supervisor.step(cutoff + 1, "gen-1")
        assert len(ops.wakes) == 1 and not ops.sent
    successor = _rotate(supervisor, cutoff + 10, ops)

    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    ops.status[successor] = "completed"
    supervisor.step(cutoff + 20, "gen-1")
    assert [session for session, text in ops.sent if line in text] == [successor]

    latest = _rotate(supervisor, cutoff + 30, ops)
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    ops.status[latest] = "completed"
    ops.end("worker-a", status="failed")
    supervisor.step(cutoff + 40, "gen-1")
    assert ops.sent[-1][0] == latest
    assert [session for session, text in ops.sent if line in text] == [successor], "配送を確定した締切は重ねて届けない"


@pytest.mark.usefixtures("scheduled")
@pytest.mark.parametrize(("woken_after", "delivered"), [(True, False), (False, True)])
def test_a_state_without_the_delivered_cutoff_uses_the_last_wake(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, woken_after: bool, delivered: bool
) -> None:
    monkeypatch.setattr(publication_scope, "release_due_here", lambda: True)
    cutoff = time.mktime((2026, 12, 9, 11, 0, 0, 0, 0, -1))
    ops = FakeOps(tmp_path)
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(cutoff - 60, "gen-1")
    path = supervisor.directory / "state.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    del saved["cutoff_delivered"]
    saved["last_wake_at"] = cutoff + 1 if woken_after else cutoff - 1
    path.write_text(json.dumps(saved), encoding="utf-8")
    ops.status[saved["orchestrator"]] = "completed"
    sv.Supervisor(tmp_path / "supervisor", ops).step(cutoff + 5, "gen-1")
    assert any("を過ぎた" in text for _, text in ops.sent) == delivered


def _report(tmp_path: pathlib.Path, name: str, summary: str = "計画") -> pathlib.Path:
    path = tmp_path / "lanes" / lane_result.REPORTS / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"lane_id": "lane-01", "summary": summary}, ensure_ascii=False), encoding="utf-8")
    return path


def test_short_bodies_and_the_reports_they_point_to_ride_the_wake(tmp_path: pathlib.Path) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    small, large = _report(tmp_path, "small", "短い報告"), _report(tmp_path, "large", "長い報告" * 2000)
    wrapped = '<atk-auto source="agents-notify" kind="delivery" from="delegate:x">\n- 担当の箇条書き\n報告: {}\n</atk-auto>'
    ops.notice("worker-a", text=wrapped.format(small))
    ops.end("worker-b", text=f"取り込み待ち\n報告: {large}")
    ops.end("worker-c", text="長い本文" * 2000)
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    text = ops.sent[0][1]
    assert _ids(text) == ["notice-1", "end-2", "end-3"]
    assert "    - 担当の箇条書き" in text and "atk-auto" not in text
    assert "短い報告" in text
    assert str(large) in text and "長い報告" not in text, "上限を超える報告は所在だけを示す"
    assert "長い本文" not in text and "本文 " in text[text.index("worker-c") :]
    assert all(line.startswith(("[", "- [", "  ")) for line in text.splitlines()), "担当の本文を項目の行と取り違えない"


@pytest.mark.parametrize(
    ("status", "text"),
    [
        ("completed", "取り込み待ち\n報告: {new}"),
        ("completed", "取り込み待ち\n判断が要る: 基点が古い\n報告: {known}"),
        ("completed", "判断が要る: 基点が古いので取り込み直してよいか\n報告: {known}"),
        ("completed", "気付いた改善点: 遅い\n報告: {known}"),
        ("completed", "取り込み待ち"),
        ("failed", "取り込み待ち\n報告: {known}"),
    ],
)
def test_ends_with_something_new_carry_their_whole_body(tmp_path: pathlib.Path, status: str, text: str) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    known, new = _report(tmp_path, "known"), _report(tmp_path, "new")
    ops.notice("worker-a", text=f"報告: {known}")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    ops.status[orchestrator] = "completed"
    ops.end("worker-a", status=status, text=text.format(known=known, new=new))
    supervisor.step(NOW + 20, "gen-1")
    supervisor.step(NOW + 20 + sv.DELIVERY_DEADLINE_SECONDS, "gen-1")
    assert [_ids(sent) for _, sent in ops.sent[1:]] == [["end-2"]]
    assert all(line in ops.sent[1][1] for line in text.format(known=known, new=new).splitlines()), "本文の全文を載せる"


def test_one_wake_quotes_the_same_report_once(tmp_path: pathlib.Path) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    shared, own = _report(tmp_path, "shared", "共有の報告"), _report(tmp_path, "own", "同じ回収の報告")
    ops.notice("worker-a", text=f"報告: {shared}")
    ops.end("worker-a", text=f"実装完了\n報告: {shared}")
    for session, body, notice in (
        ("worker-b", f"取り込み待ち\n報告: {own}", f"レーンの報告\n報告: {own}"),
        ("worker-c", "終わった", "長い通知" * 2000),
    ):
        ops.end(session, text=body)
        path = tmp_path / f"{session}-notices.md"
        path.write_text(notice, encoding="utf-8")
        ops.entries[-1]["row"]["notice_path"] = str(path)
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    text = ops.sent[0][1]
    assert text.count("共有の報告") == 1 and text.count("同じ回収の報告") == 1
    short, long = text[text.index("worker-b") : text.index("worker-c")], text[text.index("worker-c") :]
    assert "通知の全文" in short and "通知のファイルも読み" not in short, "全文を添えた通知は開かせない"
    assert "通知の全文" not in long and "通知のファイルも読み" in long


@pytest.mark.parametrize("key", ["queue", "publication", "operations"])
def test_large_command_outputs_explain_why_to_read_the_file(tmp_path: pathlib.Path, key: str) -> None:
    body = tmp_path / "body.md"
    counts: dict[str, int] = {
        "処理量": 4,
        "放置": 1,
        "要対応": 2,
        "未割当通常": 5,
        "未割当マージ用": 2,
    }
    previous: dict[str, int | None] = dict.fromkeys(counts, 3)
    capacity = {"使用中": 4, "上限": 6, "未割当": 40}
    item: supervisor_records.PendingItem = {
        "id": "test",
        "body": str(body),
        "queue_counts": {**counts, **capacity},
        "previous": previous,
    }
    item["periodic"] = key
    text = "x" * supervisor_lines.INLINE_LIMIT_BYTES
    body.write_text(text, encoding="utf-8")
    small = supervisor_lines.item_line(item)
    assert text in small and "要約" not in small
    body.write_text(text + "x", encoding="utf-8")
    large = supervisor_lines.item_line(item)
    if key == "queue":
        assert "使用中4、上限6、未割当40" in small and large.count("使用中4、上限6、未割当40") == 2
    assert text not in large and str(body) in large and "全文を読む" in large
    if key == "queue":
        assert "3時間の採用は今回4件" in large
        for label, value in counts.items():
            if label != "処理量":
                assert f"{label}{value}件（{value - 3:+d}）" in large
        assert "放置・要対応は前回と同数でも全文から項目ごとに処置する。" in large
        unchanged_overdue: supervisor_records.PendingItem = {
            **item,
            "queue_counts": {**counts, **capacity, "放置": 0, "要対応": 9},
            "previous": {**previous, "要対応": 9},
        }
        unchanged_line = supervisor_lines.item_line(unchanged_overdue)
        assert "要対応9件（+0）" in unchanged_line
        assert "放置・要対応は前回と同数でも全文から項目ごとに処置する。" in unchanged_line
        clean_counts: supervisor_records.PendingItem = {
            **item,
            "queue_counts": {**counts, **capacity, "放置": 0, "要対応": 0},
        }
        assert "放置・要対応は前回と同数でも" not in supervisor_lines.item_line(clean_counts)
    else:
        assert "要約（冒頭）" in large


@pytest.mark.parametrize("size", [1, 5000])
def test_queue_retains_the_last_success_even_without_delivery(tmp_path: pathlib.Path, size: int) -> None:
    ops = FakeOps(tmp_path)
    supervisor, _ = _started(tmp_path, ops)

    def finish(offset: int, actual: int | None, *, deliver: bool = True) -> str:
        st = supervisor.state
        st.periodic_runs["queue"] = {"id": f"q-{offset}", "at": NOW + offset}
        counts = {"処理量": actual, "観測時刻": int(NOW + offset + 3)}
        result = supervisor_records.CommandResult(deliver, "x" * size, queue_counts=counts)
        supervisor._finish_command("queue", result)  # noqa: SLF001
        return supervisor_lines.item_line(st.pending.pop()) if deliver else ""

    first = finish(0, None)
    assert "今回未確認" in first and "前回値なし" in first
    finish(30, 0, deliver=False)
    supervisor = sv.Supervisor(supervisor.directory, ops)
    for offset in (60, 90):
        failed = finish(offset, None)
        assert "今回未確認" in failed and "前回成功0件" in failed
        assert display_time.format_display_time(NOW + 33, seconds=True) in failed
    recovered = finish(120, 7)
    assert "今回7件" in recovered and "前回成功" not in recovered
    assert "前回成功7件" in finish(150, None)


def test_queue_baseline_changes_only_on_delivery(tmp_path: pathlib.Path) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    st = supervisor.state
    st.delivered_queue["queue"] = {"未割当通常": 5}
    st.periodic_runs["queue"] = {"id": "q", "at": NOW}
    result = supervisor_records.CommandResult(True, "長い" * 2000, queue_counts={"未割当通常": 3})
    supervisor._finish_command("queue", result)  # noqa: SLF001
    item = st.pending[-1]
    item["queued_at"] = NOW
    assert st.delivered_queue["queue"] == {"未割当通常": 5}
    assert "未割当通常3件（-2）" in supervisor_lines.item_line(item)
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + sv.DELIVERY_DEADLINE_SECONDS + 1, "gen-1")
    assert st.delivered_queue["queue"] == {"未割当通常": 3}
