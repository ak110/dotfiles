from __future__ import annotations

import datetime
import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk import place, publisher
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop import supervisor_lines, supervisor_records, user_awis
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _ops  # noqa: F401
from agent_toolkit._atk.loop_state import drain
from agent_toolkit._atk.wi import frontmatter, lease_owner, user_comment, uwi_answers, uwi_thread
from agent_toolkit._common import session_state, uwi_watch
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.message_box_support import boxed, clone
from agent_toolkit._testing.wi_bodies import question_json

pytestmark = pytest.mark.cpu_limit(1.5, reason="実Gitのprivate-notesの複製とベアのリモートで、保存ごとに同期する")

_REPO = "github.com/example/foo"
_NAME = "20270115-080000-001.md"
_POLICY = """
### 先行適用

- 対象: agent-toolkit
- 根拠: ユーザーの発話「従量課金を控えて」
- 指示: 従量課金の候補を後ろへ並べる
- 解除: ユーザーが取り消した時
"""


class Notes:
    def __init__(self, tmp_path: pathlib.Path) -> None:
        self.root = clone(tmp_path, "writer")

    def save(self, body: str, *, name: str = _NAME, **meta: Any) -> None:
        self._write(
            name, frontmatter.serialize_frontmatter({"target_repo": _REPO, "type": "awi", "state": "inbox"} | meta, body)
        )

    def comment(self, text: str) -> None:
        path = self.root / _NAME[:4] / _NAME[4:6] / _NAME
        self._write(_NAME, user_comment.update_user_comment(path.read_text(encoding="utf-8"), text))

    def _write(self, name: str, text: str) -> None:
        git_repository.run_git(self.root, "pull", "--quiet", "--rebase")
        path = self.root / name[:4] / name[4:6] / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        git_repository.commit_all(self.root, name)
        git_repository.run_git(self.root, "push", "--quiet")


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path) -> Notes:
    return Notes(tmp_path)


@pytest.fixture(name="started")
def _started(tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, notes: Notes) -> sv.Supervisor:
    notes.save("\n前からある依頼\n", name="20270101-000000-001.md")
    return boxed(tmp_path, ops, monkeypatch)[0]


def _woken(supervisor: sv.Supervisor, ops: FakeOps, at: float) -> str | None:
    assert supervisor.state.orchestrator is not None
    ops.status[supervisor.state.orchestrator] = "completed"
    count = len(ops.sent)
    supervisor.step(at, "gen-1")
    return ops.sent[-1][1] if len(ops.sent) > count else None


def test_an_awi_of_the_user_wakes_once_and_each_comment_wakes_again(started: sv.Supervisor, ops: FakeOps, notes: Notes) -> None:
    assert _woken(started, ops, NOW + 10) is None, "前からあるAWIへ一斉に答えない"
    notes.save("\nリリースは22時と3時も\n")
    text = _woken(started, ops, NOW + 20)
    assert text is not None and _NAME in text and "を登録した" in text
    notes.save("\nリリースは22時と3時も\n\n## 処理結果\n\n担当の追記\n")
    assert _woken(started, ops, NOW + 30) is None, "担当の追記では起こさない"
    for offset, comment in enumerate(("急いで", "やはり明日で")):
        notes.comment(comment)
        text = _woken(started, ops, NOW + 40 + offset * 10)
        assert text is not None and _NAME in text and "にコメントした" in text
    assert _woken(started, ops, NOW + 90) is None


@pytest.mark.parametrize(
    ("meta", "wakes"),
    [
        ({"source": "intervene"}, True),
        ({"source": "process-wi"}, False),
        ({"type": "uwi"}, False),
        ({"state": "hold"}, False),
        ({"target_repo": None}, True),
    ],
    ids=["intervene", "agent", "uwi", "hold", "undecided-repository"],
)
def test_only_unread_awis_from_the_user_wake(
    started: sv.Supervisor, ops: FakeOps, notes: Notes, meta: dict[str, Any], wakes: bool
) -> None:
    notes.save("\n依頼\n", **meta)
    assert (_woken(started, ops, NOW + 10) is not None) is wakes


@pytest.mark.parametrize("meta", [{"state": "processing"}, {"detailed": True}, {"state": "adopted"}], ids=str)
def test_an_awi_someone_already_took_is_not_delivered(
    started: sv.Supervisor, ops: FakeOps, notes: Notes, meta: dict[str, Any]
) -> None:
    notes.save("\n依頼\n")
    started.step(NOW + 10, "gen-1")
    assert [item.get("awi") for item in started.state.pending] == [_NAME]
    notes.save("\n依頼\n", **meta)
    assert started.box is not None
    git_repository.run_git(started.box, "pull", "--quiet", "--rebase")
    assert _woken(started, ops, NOW + 20) is None and not started.state.pending


def test_an_awi_survives_while_a_sync_replaces_its_file(started: sv.Supervisor, ops: FakeOps, notes: Notes) -> None:
    notes.save("\n依頼\n")
    started.step(NOW + 10, "gen-1")
    assert started.box is not None
    (started.box / _NAME[:4] / _NAME[4:6] / _NAME).unlink()
    assert _NAME in (_woken(started, ops, NOW + 20) or "")


def test_former_kept_instructions_are_handed_over_once_unless_revoked(tmp_path: pathlib.Path) -> None:
    kept = [{"id": ident, "text": ident, "at": NOW} for ident in ("msg-live", "msg-gone", "msg-old")]
    pending = [{"id": "release-1", "release": "msg-gone"}, {"id": "msg-new", "text": "新", "replaces": "msg-old"}]
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"supervisor_id": "s", "kept": kept, "pending": pending}), encoding="utf-8")
    state = supervisor_records.load(tmp_path)
    assert [item["id"] for item in state.pending] == ["release-1", "msg-new", "kept-msg-live"]
    assert "先行適用を書く" in supervisor_lines.item_line(state.pending[-1])


def test_only_the_publisher_of_the_repository_wakes(
    started: sv.Supervisor, ops: FakeOps, notes: Notes, monkeypatch: pytest.MonkeyPatch
) -> None:
    here = publisher.here()
    owner = publisher.Publisher("elsewhere", here.user, here.system)
    monkeypatch.setattr(publisher, "get_publisher", lambda _repo: owner)
    notes.save("\n依頼\n")
    assert _woken(started, ops, NOW + 10) is None
    owner = here
    notes.save("\n別の依頼\n", name="20270115-080000-002.md")
    text = _woken(started, ops, NOW + 20)
    assert text is not None and "080000-002" in text and _NAME not in text


def test_a_place_waiting_to_stop_leaves_the_awi_until_it_resumes(started: sv.Supervisor, ops: FakeOps, notes: Notes) -> None:
    drain.request(started.directory, NOW, ())
    ops.remains = sv.supervisor_records.Remains(1, ("担当",))
    notes.save("\n依頼\n")
    assert _NAME not in (_woken(started, ops, NOW + 10) or "")
    drain.clear(started.directory)
    assert _NAME in (_woken(started, ops, NOW + 20) or "")


def test_instructions_of_the_user_wake_every_place_when_they_change(started: sv.Supervisor, ops: FakeOps, notes: Notes) -> None:
    body = f"\n要望\n{_POLICY}"
    notes.save(body.replace("ユーザーの発話", "担当の判断"), name="20270115-080000-003.md", source="process-wi")
    assert _woken(started, ops, NOW + 10) is None, "担当が足した方針では起こさない"
    notes.save(body, source="add-awi-by-user", detailed=True, state="processing")
    notes.save(
        "\n要望\n\n## ユーザー発言の逐語引用\n\n> 従量課金を控えて\n"
        + _POLICY.replace("### 先行適用", "## 反映内容と反映先\n\n### 先行適用"),
        source="add-awi-by-user",
        detailed=True,
    )
    text = _woken(started, ops, NOW + 20)
    assert text is not None and f"増えた: {_NAME}" in text and "従量課金の候補を後ろへ並べる" in text
    notes.save("\n要望\n", source="add-awi-by-user", detailed=True, state="adopted")
    text = _woken(started, ops, NOW + 30)
    assert text is not None and f"外れた: {_NAME}" in text


def test_a_lost_position_starts_from_the_present(started: sv.Supervisor, ops: FakeOps, notes: Notes) -> None:
    assert started.box is not None
    started.state.awis_seen = "0" * 40
    notes.save("\n依頼\n")
    assert _woken(started, ops, NOW + 10) is None
    assert started.state.awis_seen == user_awis.head(clone(started.box.parents[1], "host"))


_UWI = "20270115-090000-001.md"


class Thread:
    def __init__(self, notes: Notes) -> None:
        self.notes = notes
        question, _extra, _type = uwi_thread.question_input_from_json(question_json("どちらにしますか？", ("A", "B")))
        self.thread = uwi_thread.new_question_thread(question)
        self.submitter: str | None = "author"

    def user(self, text: str) -> str:
        post = uwi_thread.user_post(text)
        self.thread = self.thread.with_posts([*self.thread.posts, post])
        return f"uwi-{_UWI}#{post.id}"

    def agent(self, kind: str) -> None:
        self.thread = self.thread.with_posts([*self.thread.posts, uwi_thread.agent_post("返事", kind=kind)])

    def save(self, state: str, holder: place.Place | None = None) -> None:
        meta: dict[str, Any] = {"type": "uwi", "state": state, "question_type": "choice"}
        if self.submitter is not None:
            meta["submitter_session"] = self.submitter
        if holder is not None:
            now = datetime.datetime.now(datetime.UTC)
            kind = lease_owner.Kind.DELEGATE
            owner = lease_owner.Owner("a" * 32, holder.host, kind, "s", None, now, holder.user, holder.system)
            meta["owner"] = owner.to_frontmatter()
        self.notes.save(self.thread.render(), name=_UWI, **meta)


def _posts(supervisor: sv.Supervisor, at: float) -> list[str]:
    supervisor.step(at, "gen-1")
    return [item["id"] for item in supervisor.state.pending if "uwi_answered" in item]


def test_each_reply_to_a_closed_uwi_is_offered_once_without_the_watch_of_its_author(
    started: sv.Supervisor, notes: Notes
) -> None:
    uwi = Thread(notes)
    uwi.save("inbox")
    uwi.user("A")
    uwi.save("inbox")
    assert not _posts(started, NOW + 10), "一度も閉じていないUWIの回答は、投入した場所が知らせる"
    uwi.agent(uwi_thread.KIND_CLOSING)
    uwi.save("adopted")
    assert not _posts(started, NOW + 20)
    first = uwi.user("やはりBで")
    uwi.save("inbox")
    assert _posts(started, NOW + 30) == [first]
    started.state.pending = []
    uwi.save("processing", place.current())
    assert not _posts(started, NOW + 40), "同じ投稿を、着手でもう一度知らせる"
    second = uwi.user("急いで")
    uwi.save("inbox")
    assert _posts(started, NOW + 50) == [second]
    uwi.agent(uwi_thread.KIND_CLOSING)
    uwi.save("adopted")
    _posts(started, NOW + 60)
    assert not uwi_answers.tracked(session_state.read_state(started.supervisor_id), _UWI), "閉じたUWIの印が溜まる"


@pytest.mark.parametrize("watched", [False, True], ids=["made-elsewhere", "made-here"])
def test_a_post_to_a_uwi_in_progress_is_offered_only_where_its_owner_is(
    started: sv.Supervisor, ops: FakeOps, notes: Notes, watched: bool
) -> None:
    if watched:
        assert uwi_watch.add(started.supervisor_id, [_UWI])
    uwi = Thread(notes)
    uwi.save("processing", place.Place("elsewhere", "user", "Linux"))
    _posts(started, NOW + 10)
    uwi.user("別の場所の担当へ")
    uwi.save("processing", place.Place("elsewhere", "user", "Linux"))
    assert not _posts(started, NOW + 20)
    uwi.agent(uwi_thread.KIND_REPLY)
    uwi.save("processing", place.current())
    assert not _posts(started, NOW + 30)
    post = uwi.user("前提が違う")
    uwi.save("processing", place.current())
    assert _posts(started, NOW + 40) == [post]
    text = _woken(started, ops, NOW + 50)
    assert text is not None and "atk agents send-message" in text and "--role user-reply" not in text
    assert not _posts(started, NOW + 60)


def test_a_post_left_by_the_owner_elsewhere_is_offered_when_the_uwi_is_released(started: sv.Supervisor, notes: Notes) -> None:
    elsewhere = place.Place("elsewhere", "user", "Linux")
    uwi = Thread(notes)
    uwi.agent(uwi_thread.KIND_CLOSING)
    uwi.save("processing", elsewhere)
    _posts(started, NOW + 10)
    post = uwi.user("続き")
    uwi.save("processing", elsewhere)
    assert not _posts(started, NOW + 20)
    uwi.save("inbox")
    assert _posts(started, NOW + 30) == [post], "所有者の場所が知らせる前に戻した投稿を失う"
    assert _posts(started, NOW + 40) == [post]


def test_a_post_to_a_held_uwi_keeps_its_guidance_while_a_sync_replaces_the_file(
    started: sv.Supervisor, ops: FakeOps, notes: Notes, monkeypatch: pytest.MonkeyPatch
) -> None:
    uwi = Thread(notes)
    uwi.save("processing", place.current())
    _posts(started, NOW + 10)
    post = uwi.user("前提が違う")
    uwi.save("processing", place.current())
    find = user_awis.find

    def replacing(box: pathlib.Path, before: str, after: str) -> user_awis.Changes:
        changes = find(box, before, after)
        (box / _UWI[:4] / _UWI[4:6] / _UWI).unlink(missing_ok=True)
        return changes

    monkeypatch.setattr(user_awis, "find", replacing)
    assert _posts(started, NOW + 20) == [post]
    text = _woken(started, ops, NOW + 30)
    assert text is not None and "atk agents send-message" in text and "--role user-reply" not in text


def test_a_reply_to_a_report_never_closed_is_left_to_its_author(started: sv.Supervisor, notes: Notes) -> None:
    uwi = Thread(notes)
    uwi.thread = uwi_thread.Thread("報告", (uwi_thread.agent_post("報告", kind=uwi_thread.KIND_REPORT),))
    uwi.save("inbox")
    _posts(started, NOW + 10)
    uwi.user("続き")
    uwi.save("inbox")
    assert not _posts(started, NOW + 20), "投入した場所と公開担当の場所の両方が知らせる"
    uwi.submitter = None
    post = uwi.user("日次のお知らせのように、投入した会話がない報告への続き")
    uwi.save("inbox")
    assert _posts(started, NOW + 30) == [post], "投入した場所がない報告への投稿を、誰も知らせない"


def test_only_the_publisher_offers_a_reply_to_a_closed_uwi(
    started: sv.Supervisor, notes: Notes, monkeypatch: pytest.MonkeyPatch
) -> None:
    here = publisher.here()
    monkeypatch.setattr(publisher, "get_publisher", lambda _repo: publisher.Publisher("elsewhere", here.user, here.system))
    uwi = Thread(notes)
    uwi.agent(uwi_thread.KIND_CLOSING)
    uwi.save("adopted")
    _posts(started, NOW + 10)
    uwi.user("続き")
    uwi.save("inbox")
    assert not _posts(started, NOW + 20)


def test_last_handler_host_takes_priority_for_closed_uwi_reply_and_fallback_waits_5_minutes(
    started: sv.Supervisor, notes: Notes, monkeypatch: pytest.MonkeyPatch
) -> None:
    here = publisher.here()
    elsewhere = place.Place("elsewhere", here.user, here.system)
    monkeypatch.setattr(publisher, "get_publisher", lambda _repo: publisher.Publisher("elsewhere", here.user, here.system))
    uwi = Thread(notes)
    uwi.save("processing", place.current())
    uwi.agent(uwi_thread.KIND_CLOSING)
    uwi.save("adopted")
    _posts(started, NOW + 10)
    post1 = uwi.user("同じホストへの続き")
    uwi.save("inbox")
    assert _posts(started, NOW + 20) == [post1]
    assert started.box is not None
    prev = uwi_answers.last_delegate_handler(started.box, _UWI)
    assert prev is not None and prev.host == place.current().host and prev.session == "s"

    monkeypatch.setattr(publisher, "get_publisher", lambda _repo: here)
    started.state.pending = []
    uwi.save("processing", elsewhere)
    uwi.agent(uwi_thread.KIND_CLOSING)
    uwi.save("adopted")
    _posts(started, NOW + 30)
    post2 = uwi.user("別ホストで扱った続き")
    uwi.save("inbox")
    assert not _posts(started, NOW + 40)
    assert not _posts(started, NOW + 200)
    assert _posts(started, NOW + 350) == [post2]
    assert started.state.pending[-1].get("prev_host") == "elsewhere"
    assert started.state.pending[-1].get("prev_session") == "s"


@pytest.mark.parametrize(
    ("pub_host", "last_host", "expected_winner"),
    [
        ("euryale", "stheno", "euryale"),
        ("euryale", "euryale", "circe"),
        (None, "stheno", "circe"),
    ],
    ids=["publisher-distinct", "publisher-is-last", "publisher-unregistered"],
)
def test_fallback_responsible_selects_exactly_one_host_across_three_hosts(
    monkeypatch: pytest.MonkeyPatch, pub_host: str | None, last_host: str, expected_winner: str
) -> None:
    all_hosts = ("euryale", "circe", "stheno")
    remote_map = {
        "euryale": ("eco@circe.local", "ms@stheno"),
        "circe": ("aki@euryale.local", "ms@stheno"),
        "stheno": ("aki@euryale", "eco@circe"),
    }
    monkeypatch.setattr(
        publisher,
        "get_publisher",
        lambda _repo: None if pub_host is None else publisher.Publisher(pub_host, "u", "Linux"),
    )
    winners = []
    for host in all_hosts:
        monkeypatch.setattr(place, "current", lambda h=host: place.Place(h, "u", "Linux"))
        monkeypatch.setattr(user_awis.config_access, "remote_hosts", lambda h=host: remote_map[h])
        if user_awis.fallback_responsible(_REPO, last_host):
            winners.append(host)
    assert winners == [expected_winner]


def test_uwi_claimable_here_defers_for_other_hosts_and_allows_last_or_fallback_after_grace(
    notes: Notes, monkeypatch: pytest.MonkeyPatch
) -> None:
    here = place.Place("euryale", "u", "Linux")
    elsewhere = place.Place("stheno", "u", "Windows")
    monkeypatch.setattr(place, "current", lambda: here)
    monkeypatch.setattr(publisher, "get_publisher", lambda _repo: publisher.Publisher("euryale", "u", "Linux"))
    monkeypatch.setattr(user_awis.config_access, "remote_hosts", lambda: ("eco@circe", "ms@stheno"))

    uwi = Thread(notes)
    uwi.save("processing", elsewhere)
    uwi.agent(uwi_thread.KIND_CLOSING)
    uwi.save("adopted")
    uwi.user("別ホストで閉じた後の続き")
    uwi.save("inbox")
    text = (notes.root / _UWI[:4] / _UWI[4:6] / _UWI).read_text(encoding="utf-8")
    now = datetime.datetime.now(datetime.UTC)
    assert not user_awis.uwi_claimable_here(notes.root, _UWI, _REPO, text, now=now + datetime.timedelta(seconds=60))
    assert user_awis.uwi_claimable_here(notes.root, _UWI, _REPO, text, now=now + datetime.timedelta(seconds=310))

    monkeypatch.setattr(place, "current", lambda: place.Place("circe", "u", "Linux"))
    assert not user_awis.uwi_claimable_here(notes.root, _UWI, _REPO, text, now=now + datetime.timedelta(seconds=600))

    monkeypatch.setattr(place, "current", lambda: elsewhere)
    assert user_awis.uwi_claimable_here(notes.root, _UWI, _REPO, text, now=now)


def test_last_delegate_handler_for_wi_finds_report_uwi_owner(notes: Notes) -> None:
    uwi = Thread(notes)
    uwi.thread = uwi_thread.Thread(
        "報告\n\n発話の元: WI 20270115-080000-001.md", (uwi_thread.agent_post("了解", kind=uwi_thread.KIND_REPORT),)
    )
    uwi.save("processing", place.Place("circe", "u", "Linux"))
    uwi.save("adopted")
    found = uwi_answers.last_delegate_handler_for_wi(notes.root, "20270115-080000-001.md")
    assert found is not None and found.host == "circe" and found.session == "s"


def test_closed_without_closing_post_still_defers_for_other_hosts(notes: Notes, monkeypatch: pytest.MonkeyPatch) -> None:
    here = place.Place("euryale", "u", "Linux")
    elsewhere = place.Place("stheno", "u", "Windows")
    monkeypatch.setattr(place, "current", lambda: here)
    monkeypatch.setattr(publisher, "get_publisher", lambda _repo: publisher.Publisher("euryale", "u", "Linux"))
    monkeypatch.setattr(user_awis.config_access, "remote_hosts", lambda: ("eco@circe", "ms@stheno"))

    uwi = Thread(notes)
    uwi.save("processing", elsewhere)
    uwi.save("adopted")
    uwi.user("終了の投稿なしで閉じた後の続き")
    uwi.save("inbox")
    text = (notes.root / _UWI[:4] / _UWI[4:6] / _UWI).read_text(encoding="utf-8")
    now = datetime.datetime.now(datetime.UTC)
    assert not user_awis.uwi_claimable_here(notes.root, _UWI, _REPO, text, now=now + datetime.timedelta(seconds=60))
    assert user_awis.uwi_claimable_here(notes.root, _UWI, _REPO, text, now=now + datetime.timedelta(seconds=310))


def test_broken_publisher_falls_back_to_single_host_without_raising(monkeypatch: pytest.MonkeyPatch) -> None:
    all_hosts = ("euryale", "circe", "stheno")
    remote_map = {
        "euryale": ("eco@circe", "ms@stheno"),
        "circe": ("aki@euryale", "ms@stheno"),
        "stheno": ("aki@euryale", "eco@circe"),
    }

    def broken(_repo: str) -> publisher.Publisher | None:
        raise ValueError("broken publisher config")

    monkeypatch.setattr(publisher, "get_publisher", broken)
    winners = []
    for host in all_hosts:
        monkeypatch.setattr(place, "current", lambda h=host: place.Place(h, "u", "Linux"))
        monkeypatch.setattr(user_awis.config_access, "remote_hosts", lambda h=host: remote_map[h])
        if user_awis.fallback_responsible(_REPO, "stheno"):
            winners.append(host)
    assert winners == ["circe"]
