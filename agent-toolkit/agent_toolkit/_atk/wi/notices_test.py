import datetime
import os
import pathlib
import subprocess
import types

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import run_skill_state
from agent_toolkit._atk.loop import periodic_commands
from agent_toolkit._atk.loop_state import drain, publication_scope, state_file
from agent_toolkit._atk.wi import add, attachments, frontmatter, layout, notices, uwi_thread
from agent_toolkit._common import session_review
from agent_toolkit._testing import git_repository

_REPO = "github.com/example/first"
_OTHER = "github.com/example/second"
_ZONE = datetime.datetime(2026, 12, 25, 12, tzinfo=datetime.UTC).astimezone().tzinfo
_YESTERDAY = datetime.datetime(2026, 12, 25, 12, tzinfo=_ZONE)
_MORNING = datetime.datetime(2026, 12, 26, 5, 10, tzinfo=_ZONE)
_MINUTE = datetime.timedelta(minutes=1)
_GIF = b"GIF89a" + bytes(20) + b";"


@pytest.fixture(name="notes")
def _notes(monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    path = pathlib.Path(os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"])
    git_repository.init_repository(path)
    monkeypatch.setenv("CLAUDECODE", "1")
    for name in (run_skill_state.RUN_ID_ENV, session_review.BATCH_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(state_file, "is_running", lambda _directory: True)
    monkeypatch.setattr(publication_scope, "publishing_place", lambda: True)
    return path


def _add(directory: pathlib.Path, body: str, *args: str, repo: str = _REPO, at: datetime.datetime = _YESTERDAY) -> int:
    directory.mkdir(exist_ok=True)
    source = directory / "body.md"
    source.write_text(body, encoding="utf-8")
    command = [
        "wi",
        "add",
        "--type=uwi",
        "--question-type=report",
        "--source=test",
        f"--target-repo={repo}",
        "--review-unavailable-reason=テストのため送信前レビューを省略",
    ]
    with pytest.raises(SystemExit) as stopped:
        atk.main([*command, *args, f"--body-file={source}"], home=directory, now=at)
    return int(stopped.value.code or 0)


def _delivered(notes: pathlib.Path) -> list[tuple[dict[str, object], uwi_thread.Thread]]:
    result = []
    for path in sorted(layout.iter_entry_paths(notes)):
        parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
        assert parsed is not None
        result.append((parsed[0], uwi_thread.parse(parsed[1])))
    return result


def _held(notes: pathlib.Path) -> list[pathlib.Path]:
    return sorted((notes / notices.DIRECTORY).glob("*.md"))


def test_notices_of_a_day_arrive_as_one(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    assert _add(tmp_path / "1", "# 報告: 調べた結果\n\n差はなかった。", "--notice=findings", at=_YESTERDAY - _MINUTE) == 0
    assert _add(tmp_path / "2", "# 報告: 並びを変えた\n\n## 変更\n\n新しい順です。\n\n### 詳細\n\n```\n# そのまま\n```") == 0
    assert (
        _add(
            tmp_path / "3",
            "# 報告: 更新してください\n\nメニューから更新します。",
            "--notice=action",
            repo=_OTHER,
            at=_YESTERDAY + _MINUTE,
        )
        == 0
    )
    assert not _delivered(notes)
    assert notices.deliver(notes, _YESTERDAY.replace(hour=23)) is None

    name = notices.deliver(notes, _MORNING)
    ((data, thread),) = _delivered(notes)
    assert name is not None and name.startswith("20261226-050000-")
    assert (data["type"], data["state"], data["question_type"], data["target_repo"]) == ("uwi", "inbox", "report", _REPO)
    assert thread.title == "報告: 12月26日のお知らせ（first、second）"
    assert thread.posts[0].body.strip() == (
        "# 行ってほしい操作\n\n## second: 更新してください\n\nメニューから更新します。\n\n"
        "# first\n\n## 並びを変えた\n\n### 変更\n\n新しい順です。\n\n#### 詳細\n\n```\n# そのまま\n```\n\n"
        "# 調べた結果など\n\n## first: 調べた結果\n\n差はなかった。"
    )
    assert not _held(notes)
    status = subprocess.run(["git", "status", "--short"], cwd=notes, capture_output=True, text=True, check=True)
    assert not status.stdout


def test_daily_decisions_follow_display_order(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    choices = "\n\n### 自ら確定した判断\n\n#### 後から変えやすい決定\n\n1. **表示**\n   - **1a（採用）**: 上\n   - **1b**: 下"
    extra = "\n\n2. **色**\n   - **2a（採用）**: 青\n   - **2b**: 赤"
    other = "\n\n```\n- 1a. 例\n```\n\n### 別の節\n\n- 1b. 原文"
    assert _add(tmp_path / "1", "# 通知: First: 結果" + choices + extra + other, "--notice=findings") == 0
    assert _add(tmp_path / "2", "# 通知: FIRSTを更新" + choices, "--notice=action") == 0
    assert _add(tmp_path / "3", "# 通知: 変更\n\n### 自ら確定した判断\n\n- 1a. 左\n- 1b. 右") == 0
    assert notices.deliver(notes, _MORNING)
    body = _delivered(notes)[0][1].posts[0].body
    assert "## FIRSTを更新" + choices in body
    assert "## 変更\n\n### 自ら確定した判断\n\n- 2a. 左\n- 2b. 右" in body
    assert "## First: 結果" + choices.replace("1", "3") + extra.replace("2", "4") + other in body


def test_daily_updates_keep_precautions_and_only_the_latest_steps(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    for index, title in enumerate(("v1.6.2", "v1.6.3", "v1.7.0")):
        text = f"# 報告: らんちゃを{title}に更新できる\n\n注意{index}\n\n## 更新手順\n\n{title}を入れる"
        assert _add(tmp_path / str(index), text, "--notice=action", at=_YESTERDAY + index * _MINUTE) == 0
    assert _add(tmp_path / "other", "# 報告: 設定を保存\n\n別の操作", "--notice=action") == 0
    assert _add(tmp_path / "app", "# 報告: 別製品をv2に更新できる\n\n## 更新手順\n\n再起動", "--notice=action") == 0
    assert notices.deliver(notes, _MORNING)
    body = _delivered(notes)[0][1].posts[0].body
    assert body.count("らんちゃ") == 1 and "v1.6." not in body
    assert "らんちゃをv1.7.0に更新できる\n\n注意0\n\n注意1\n\n注意2\n\n### 更新手順\n\nv1.7.0を入れる" in body
    assert "別の操作" in body and "別製品をv2に更新できる" in body and "再起動" in body


def test_a_day_gets_no_second_notice(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    assert _add(tmp_path / "0", "# 報告: 個別の報告\n\n本文", "--notice=now", at=_MORNING.replace(minute=0)) == 0
    _add(tmp_path / "1", "# 報告: 先に届いた分\n\n本文")
    assert notices.deliver(notes, _MORNING) is not None
    assert [data["source"] for data, _ in _delivered(notes)] == ["test", "daily-notice"]
    _add(tmp_path / "2", "# 報告: 遅れて届いた分\n\n本文")
    _add(tmp_path / "3", "# 報告: 配った後の分\n\n本文", at=_MORNING)
    assert notices.deliver(notes, _MORNING + datetime.timedelta(minutes=30)) is None
    assert notices.deliver(notes, _MORNING + datetime.timedelta(days=1)) is not None
    body = _delivered(notes)[-1][1].posts[0].body
    assert "遅れて届いた分" in body and "配った後の分" in body
    assert notices.deliver(notes, _MORNING + datetime.timedelta(days=2)) is None


def test_another_place_delivers_only_what_the_publishing_place_missed(
    notes: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(publication_scope, "publishing_place", lambda: False)
    _add(tmp_path / "1", "# 報告: 変更\n\n本文")
    assert notices.deliver(notes, _MORNING) is None
    _add(tmp_path / "2", "# 報告: 次の日の変更\n\n本文", at=_MORNING)
    assert notices.deliver(notes, _MORNING + datetime.timedelta(days=1)) is not None
    assert not _held(notes)


def test_delivery_skips_broken_notice(notes, tmp_path, capsys):
    _add(tmp_path / "1", "# 報告: 正常な変更\n\n本文")
    content = _held(notes)[0].read_text(encoding="utf-8")
    markers = ("<!-- atk-uwi-thread-end -->", "<!-- atk-uwi-post {} -->", "<!-- ユーザーはこの行以降に回答を追記する -->")
    for i, marker in enumerate(markers):
        (notes / notices.DIRECTORY / f"marker{i}.md").write_text(f"{content}\n{marker}\n", encoding="utf-8")
    broken = notes / notices.DIRECTORY / "broken.md"
    broken.write_text("---\nnotice: change\n---\n\n# 欠損", encoding="utf-8")
    filename = notices.deliver(notes, _YESTERDAY + _MINUTE, stopping=True)
    assert filename and "正常な変更" in layout.entry_path(notes, filename).read_text(encoding="utf-8")
    errors = capsys.readouterr().err
    assert len(_held(notes)) == len(markers) + 1
    assert all(path.name in errors for path in _held(notes))


def test_stopping_place_leaves_nothing_behind(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    _add(tmp_path / "1", "# 報告: 止める前の変更\n\n本文")
    assert notices.deliver(notes, _YESTERDAY + _MINUTE, stopping=True) is not None
    assert not _held(notes)
    drain.request(state_file.supervisor_directory(), _YESTERDAY.timestamp(), [])
    _add(tmp_path / "2", "# 報告: 止めている間の変更\n\n本文", at=_YESTERDAY + 2 * _MINUTE)
    assert len(_delivered(notes)) == 2 and not _held(notes)


def test_images_with_the_same_name_reach_the_reader(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    for name, repo in (("1", _REPO), ("2", _OTHER)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "after.gif").write_bytes(_GIF)
        assert _add(tmp_path / name, f"# 報告: 見た目{name}\n\n変更後: attachment:after.gif", repo=repo) == 0
    filename = notices.deliver(notes, _MORNING)
    assert filename is not None
    assert [path.name for path in attachments.paths(notes, filename)] == ["1-after.gif", "2-after.gif"]
    body = _delivered(notes)[0][1].posts[0].body
    assert "attachment:1-after.gif" in body and "attachment:2-after.gif" in body
    assert [path.name for path in (notes / "attachments").iterdir() if any(path.iterdir())] == [filename.removesuffix(".md")]


def test_images_over_the_limit_do_not_stop_the_notice(
    notes: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "1").mkdir()
    (tmp_path / "1/after.gif").write_bytes(_GIF)
    _add(tmp_path / "1", "# 報告: 見た目\n\n変更後: attachment:after.gif")
    (held,) = _held(notes)
    (original,) = attachments.paths(notes, held.name)
    (tmp_path / "2").mkdir()
    (tmp_path / "2/after.gif").write_bytes(_GIF)
    assert _add(tmp_path / "2", "# 報告: 先着\n\nattachment:after.gif", at=_YESTERDAY - _MINUTE) == 0
    monkeypatch.setitem(attachments.SCREEN_LIMITS, "item", len(_GIF))
    filename = notices.deliver(notes, _MORNING)
    assert filename is not None
    (included,) = attachments.paths(notes, filename)
    body = _delivered(notes)[0][1].posts[0].body
    assert "after.gif（容量の上限のため省略" in body
    assert f"attachment:{included.name}" in body
    assert original.relative_to(notes).as_posix() in body
    assert original.read_bytes() == included.read_bytes() == _GIF


@pytest.mark.parametrize("reason", ["now", "no-loop", "person", "run-skill"])
def test_what_cannot_wait_arrives_at_once(
    notes: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    if reason == "no-loop":
        monkeypatch.setattr(state_file, "is_running", lambda _directory: False)
    if reason == "person":
        for name in ("AI_AGENT", "CODEX_CI", "CLAUDECODE", "CURSOR_AGENT"):
            monkeypatch.delenv(name, raising=False)
    if reason == "run-skill":
        monkeypatch.setenv(run_skill_state.RUN_ID_ENV, "run-1")
    assert _add(tmp_path / "1", "# 報告: 使えなくなる\n\n本文", *(["--notice=now"] if reason == "now" else [])) == 0
    assert len(_delivered(notes)) == 1 and not _held(notes)


def test_the_periodic_job_delivers(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    _add(tmp_path / "1", "# 報告: 変更\n\n本文")
    context = periodic_commands.Context(tmp_path, "sup", 0.0, _MORNING.timestamp(), notes)
    assert not periodic_commands.execute("notices", context).handoff
    assert len(_delivered(notes)) == 1


@pytest.mark.parametrize("when", ["before", "save-start", "after"])
def test_drain_delivers_a_batch_report_once(
    notes: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    monkeypatch.setenv(session_review.BATCH_ENV, "active")

    def stop(step: str, _details: object = None) -> None:
        if step == when:
            monkeypatch.setattr(drain, "read", lambda _directory: object())
            notices.deliver(notes, _MORNING, stopping=True)

    writer = types.SimpleNamespace(record_report_step=stop)
    batch = types.SimpleNamespace(report_notes=str(notes), run_id="one")
    monkeypatch.setattr(add, "_active_batch", lambda: (writer, batch))
    stop("before")
    assert _add(tmp_path, "# 報告: 定例の振り返り\n\n追加なし。", "--notice=findings") == 0
    stop("after")
    assert len(_delivered(notes)) == 1 and not _held(notes)
    assert add.check_run_report_sync(notes, run_id="one") is None


def test_batch_report_is_committed_before_and_after_delivery(
    notes: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(session_review.BATCH_ENV, "active")
    writer = types.SimpleNamespace(record_report_step=lambda *_: None)
    batch = types.SimpleNamespace(report_notes=str(notes), run_id="one")
    monkeypatch.setattr(add, "_active_batch", lambda: (writer, batch))
    for run in ("one", "two"):
        batch.run_id = run
        assert _add(tmp_path / run, "# 報告: 定例の振り返り\n\n追加なし。", "--notice=findings") == 0
        assert add.check_run_report_sync(notes, run_id=run) is None
    assert len(_held(notes)) == 2 and not _delivered(notes)
    assert notices.deliver(notes, _MORNING)
    assert not _held(notes)
    [(data, thread)] = _delivered(notes)
    assert data["question_type"] == "report" and not thread.posts[0].choices
    for run in ("one", "two"):
        assert add.check_run_report_sync(notes, run_id=run) is None
    assert add.check_run_report_sync(notes, run_id="other") is not None
    assert add.check_run_report_sync(notes, run_id="one", weekly_slot="weekly") is not None
    [path] = layout.iter_entry_paths(notes)
    path.write_text(path.read_text("utf-8").replace("追加なし。", "変更"), "utf-8")
    assert add.check_run_report_sync(notes, run_id="one", sync_report=True) is not None
    assert git_repository.run_git(notes, "status", "--porcelain").stdout.strip()
