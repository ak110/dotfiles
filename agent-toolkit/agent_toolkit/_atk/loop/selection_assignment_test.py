import datetime
import json
import pathlib
import re
import time

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import codex_global_resets, config, lane_records, worktree_usage
from agent_toolkit._atk.loop import periodic, runner, selection, surplus
from agent_toolkit._atk.loop.selection_test import Run, _assignment_repo, _change, _judge, _line, _name, _next, _wis
from agent_toolkit._atk.loop.selection_test import _notes as _notes
from agent_toolkit._atk.loop.selection_test import _run as _run
from agent_toolkit._atk.loop.surplus_test import _observe
from agent_toolkit._atk.loop_state import drain
from agent_toolkit._atk.wi import assignments, listing_candidates
from agent_toolkit._common import antigravity_cli, usage_observation, usage_settings
from agent_toolkit._plan import selection as plan_selection
from agent_toolkit._testing import git_repository
from agent_toolkit.atk_test import _write_awi_file


def test_the_shown_command_assigns_the_oldest_repository_and_then_the_next(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _assignment_repo(tmp_path, notes, monkeypatch)
    second = git_repository.init_repository(
        tmp_path / "bar",
        origin="https://github.com/example/bar.git",
        files={"README.md": "bar"},
    )
    git_repository.commit_all(second, "first")
    settings = {str(path): {"edit": "allow", "path": str(path), "process_loop": True} for path in (first, second)}
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps(settings))
    old, other, new = map(_name, range(1, 4))
    _write_awi_file(notes, old)
    _write_awi_file(notes, other, target_repo="github.com/example/bar")
    _write_awi_file(notes, new)

    argv = _next(run("candidates"))
    assert _wis(argv) == [old, new] and str(first) in argv
    with pytest.raises(SystemExit) as result:
        atk.main(argv, home=tmp_path)
    assert result.value.code == 0, capsys.readouterr().err
    capsys.readouterr()

    argv = _next(run("candidates"))
    assert _wis(argv) == [other] and str(second) in argv

    _write_awi_file(notes, added := _name(4), body="# 続き")
    _change(notes, added, "type: awi\n", f"type: awi\ndepends_on: [{old}]\npriority: high\n")
    table = run("candidates")
    argv = _next(table)
    assert "lane-01へ足す" in _line(table, added) and _wis(argv) == [old, new, added]
    with pytest.raises(SystemExit) as result:
        atk.main(argv, home=tmp_path)
    assert result.value.code == 0, capsys.readouterr().err


@pytest.mark.parametrize(
    ("phase", "editing", "joins"),
    [
        ("prepared", False, False),
        ("merging", False, False),
        ("verified", False, False),
        ("git-integrated", False, False),
        ("finalized", True, False),
        ("finalized", False, True),
    ],
)
def test_the_shown_command_succeeds_while_a_lane_is_integrating_or_being_edited(
    phase: str,
    editing: bool,
    joins: bool,
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _assignment_repo(tmp_path, notes, monkeypatch)
    monkeypatch.setattr(listing_candidates.RepositorySnapshot, "lane_limit", 2)

    def assign() -> list[str]:
        argv = _next(run("candidates"))
        with pytest.raises(SystemExit) as result:
            atk.main(argv, home=tmp_path)
        assert result.value.code == 0, capsys.readouterr().err
        capsys.readouterr()
        return _wis(argv)

    done, left, added = map(_name, range(1, 4))
    _write_awi_file(notes, done)
    _write_awi_file(notes, left)
    assert assign() == [done, left]
    path = pathlib.Path(lane_records.list_resources()["records"][0]["record_path"])
    record = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(
        json.dumps({**record, "integration": {"phase": phase}, "processed_wis": [done] if phase == "finalized" else []}),
        encoding="utf-8",
    )
    if editing:
        (pathlib.Path(record["worktree"]) / "README.md").write_text("editing", encoding="utf-8")
    (repo / "README.md").write_text("other lane", encoding="utf-8")
    git_repository.commit_all(repo, "other lane")

    _write_awi_file(notes, added)
    assert assign() == ([done, left, added] if joins else [added])


@pytest.mark.parametrize("limit", [1, 2])
@pytest.mark.parametrize("phase", [None, "verified"])
def test_a_lane_under_submission_is_offered_only_after_it_ends(
    phase: str | None,
    limit: int,
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assignment_repo(tmp_path, notes, monkeypatch)
    monkeypatch.setattr(listing_candidates.RepositorySnapshot, "lane_limit", limit)

    def create(argv: list[str]) -> None:
        with pytest.raises(SystemExit) as result:
            atk.main(argv, home=tmp_path)
        assert result.value.code == 0, capsys.readouterr().err
        capsys.readouterr()

    running, following, other = map(_name, range(1, 4))
    _write_awi_file(notes, running)
    create(_next(run("candidates")))
    _write_awi_file(notes, following)
    _change(notes, following, "type: awi\n", f"type: awi\ndepends_on: [{running}]\n")
    _write_awi_file(notes, other)
    path = pathlib.Path(lane_records.list_resources()["records"][0]["record_path"])
    saved = path.read_text(encoding="utf-8")
    if phase is not None:
        path.write_text(json.dumps({**json.loads(saved), "integration": {"phase": phase}}), encoding="utf-8")

    with lane_records.lane_locked(path, operation=lane_records.SUBMITTING):
        started = assignments.submitting_since(path)
        table = run("candidates", "--all")
        assert f"lane-01は取り込みの検証中（{started}に開始）" in table and f"終わった後に足すWI: {following}" in table
        assert "ほかに追加を受けられるレーン" not in table
        if limit == 1:
            assert "## 次の割り当て: なし（今始められるものがない" in table and "atk lane create " not in table
        else:
            assert _wis(_next(table)) == [other]
            create(_next(table))
        holder = json.loads(path.with_suffix(".lock").read_text(encoding="utf-8"))
    path.write_text(saved, encoding="utf-8")

    for left in ({"pid": 2**22 + 1}, {"started": "2020-01-01T00:00:00+09:00"}):
        path.with_suffix(".lock").write_text(" " + json.dumps(holder | left), encoding="utf-8")
        table = run("candidates")
        assert "検証中" not in table, "強制終了した取り込みの記録が残っても、足せるレーンとして示す"
    assert _wis(argv := _next(table)) == [running, following]
    create(argv)


@pytest.mark.parametrize(
    ("limit", "accepting", "place"),
    [(2, True, "lane-01へ足す"), (2, False, "新しいレーン"), (1, True, "lane-01へ足す"), (1, False, None)],
)
def test_status_reports_the_same_next_assignment_as_the_table(
    limit: int,
    accepting: bool,
    place: str | None,
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _assignment_repo(tmp_path, notes, monkeypatch)
    monkeypatch.setattr(listing_candidates.RepositorySnapshot, "lane_limit", limit)
    git_repository.init_repository(notes, initial_branch="main")

    def atk_output(*argv: str) -> str:
        with pytest.raises(SystemExit) as result:
            atk.main(list(argv), home=tmp_path)
        captured = capsys.readouterr()
        assert result.value.code == 0, captured.err
        return captured.out

    running, added = _name(1), _name(2)
    _write_awi_file(notes, running)
    git_repository.commit_all(notes, "running")
    atk_output(*_next(run("candidates")))
    if not accepting:
        path = pathlib.Path(lane_records.list_resources()["records"][0]["record_path"])
        record = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**record, "integration": {"phase": "prepared"}}), encoding="utf-8")
    _write_awi_file(notes, added)
    git_repository.commit_all(notes, "added")

    found = [row for row in json.loads(atk_output("status", "--json"))["attention"] if row["kind"] == "next_assignment"]

    table = run("candidates")
    if place is None:
        assert not found and "## 次の割り当て: なし（どの対象も、レーンが上限で" in table
    else:
        assert found == [{"kind": "next_assignment", "target": "github.com/example/foo", "wis": [added], "place": place}]
        assert f"## 次の割り当て: github.com/example/fooの1件、{place}\n" in table


@pytest.mark.parametrize(
    ("running", "blocked", "shown", "reported"),
    [
        (surplus.TARGET - 1, None, True, True),
        (surplus.TARGET, None, True, False),
        (0, "assignment", True, False),
        (0, "draining", False, False),
        (0, "low", True, True),
        (0, "low_and_full", True, True),
        (0, "normal_and_full", True, False),
    ],
)
def test_surplus_quota_is_shown_with_its_condition_but_wakes_only_when_no_ordinary_wi_remains(
    running: int,
    blocked: str | None,
    shown: bool,
    reported: bool,
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    item = surplus.Surplus("claude", 86, time.time() + 86400, running)
    monkeypatch.setattr(surplus, "find", lambda _supervisor, *, idle: [item] if idle else [])
    if blocked in {"assignment", "normal_and_full"}:
        _write_awi_file(notes, _name(1))
    if blocked in {"low", "low_and_full"}:
        _write_awi_file(notes, _name(1), source="agent\npriority: low")
    if blocked in {"low_and_full", "normal_and_full"}:
        monkeypatch.setattr(selection.selection_lanes, "full", lambda _snapshot: True)
    git_repository.init_repository(notes, initial_branch="main")
    git_repository.commit_all(notes, "queue")
    if blocked == "draining":
        monkeypatch.setattr(drain, "read", lambda _directory: drain.Drain(time.time()))

    for text in (run("candidates"), run("status", "--local")):
        lines = [line for line in text.splitlines() if "約86%の見込み" in line]
        assert len(lines) == shown
        assert all(f"担当は{running}人" in line and "通常のWI（`low`を除く）を全部割り当てた後" in line for line in lines)

    with pytest.raises(SystemExit):
        atk.main(["status", "--json"], home=tmp_path)
    found = [row for row in json.loads(capsys.readouterr().out)["attention"] if row["kind"] == "surplus_idle"]
    assert [row["engine"] for row in found] == (["claude"] if reported else [])


@pytest.mark.usefixtures("subscription_only_backend")
@pytest.mark.parametrize(("ordinary", "draining"), [(False, False), (True, False), (True, True)])
def test_codex_improvements_run_alongside_ordinary_wis_even_with_a_low_reset_probability(
    ordinary: bool,
    draining: bool,
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setattr(plan_selection, "host_lane_cap", lambda cpu_count=None: 6)
    usage_settings.record_metadata("codex", {"account": "fixture", "contract": "pro"})
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_k: [("codex", "gpt-6.3-astra", "medium")])
    _observe("codex", "codex:primary", 11, elapsed=0.1, contract="pro")
    forecast = {"generated_at": datetime.datetime.now(datetime.UTC).isoformat(), "next_24_hours": {"probability": 0.23}}
    monkeypatch.setattr(codex_global_resets, "read", lambda **_options: forecast)
    if ordinary:
        _write_awi_file(notes, _name(1))
    git_repository.init_repository(notes, initial_branch="main")
    git_repository.commit_all(notes, "queue")
    if draining:
        monkeypatch.setattr(drain, "read", lambda _directory: drain.Drain(time.time()))

    table = run("candidates")
    assert ("6人になるまで" in table) != draining
    status = run("status", "--local")
    assert ("残り89%" in status) != draining
    assert "全部割り当てた後" not in table + status, "Codexは通常のWIの有無によらず始める"
    assert ("--subscription-only codex" in table) != draining
    if ordinary and not draining:
        assert table.index("## 次の割り当て") < table.index("残り89%")
        assert _wis(_next(table)) == [_name(1)], "通常のWIの割り当ては変えない"
    with pytest.raises(SystemExit):
        atk.main(["status", "--json"], home=tmp_path)
    found = [row["engine"] for row in json.loads(capsys.readouterr().out)["attention"] if row["kind"] == "surplus_idle"]
    assert found == ([] if draining else ["codex"])


@pytest.mark.usefixtures("subscription_only_backend")
def test_gemini_recent_slowdown_shows_in_table_and_status_without_surplus_idle(
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_k: [("agy", "gemini-4-neon", "medium")])
    now = time.time()
    resets_at = now + 6.4 * 3600
    group = "gemini-neon,gemini-helium"
    usage_observation.observe(
        [
            usage_observation.QuotaWindow(
                "agy",
                antigravity_cli.USAGE_ACCOUNT,
                "gemini-weekly",
                91.8,
                resets_at,
                now - 4200,
                duration_seconds=7 * 86400,
                group=group,
            ),
            usage_observation.QuotaWindow(
                "agy",
                antigravity_cli.USAGE_ACCOUNT,
                "gemini-weekly",
                92.0,
                resets_at,
                now - 60,
                duration_seconds=7 * 86400,
                group=group,
            ),
            usage_observation.QuotaWindow(
                "agy",
                antigravity_cli.USAGE_ACCOUNT,
                "gemini-5h",
                65.0,
                now + 3600,
                now - 60,
                duration_seconds=18000.0,
                group=group,
            ),
        ]
    )
    git_repository.init_repository(notes, initial_branch="main")
    git_repository.commit_all(notes, "queue")

    table = run("candidates")
    assert "直近の速さだと" in table and "--subscription-only agy" in table
    status = run("status", "--local")
    assert "直近の速さだと" in status and "余る見込みの枠: なし" not in status
    assert "全部割り当てた後" in table and "全部割り当てた後" in status
    with pytest.raises(SystemExit):
        atk.main(["status", "--json"], home=tmp_path)
    found = [row["engine"] for row in json.loads(capsys.readouterr().out)["attention"] if row["kind"] == "surplus_idle"]
    assert found == [], "一時的な減速だけで待機中のオーケストレーターを起こさない"

    usage_observation.observe(
        [
            usage_observation.QuotaWindow(
                "agy",
                antigravity_cli.USAGE_ACCOUNT,
                "gemini-weekly",
                94.5,
                resets_at,
                now,
                duration_seconds=7 * 86400,
                group=group,
            )
        ]
    )
    assert "--subscription-only agy" not in run("candidates")
    assert "余る見込みの枠: なし" in run("status", "--local")


def test_a_wi_entrusted_to_another_place_returns_at_the_next_check_and_stays(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run
) -> None:
    head, following, urgent, waiting = map(_name, range(1, 5))
    for name in (head, following, urgent, waiting):
        _write_awi_file(notes, name)
    _change(notes, urgent, "type: awi\n", "type: awi\npriority: high\n")
    _change(notes, waiting, "type: awi\n", f"type: awi\ndepends_on: [{head}]\n")
    run("candidates")
    entrust = f"{selection.ENTRUST}: ak@far"
    refused = _judge(run, tmp_path, {urgent: entrust}, code=2)
    assert "priority: high" in refused
    assert "この場所で扱う" in refused.splitlines()[-1] and "candidatesを出し直し" not in refused
    both = _judge(run, tmp_path, {urgent: entrust, _name(9): "順番待ち"}, code=2).splitlines()[-1]
    assert "この場所で扱う" in both and "candidatesを出し直し" in both

    _judge(run, tmp_path, {head: entrust})
    table = run("candidates")
    assert _wis(_next(table)) == [urgent, following], "任せたWIと、それを待つWIは割り当てから外す"
    assert "別の場所に任せたもの（次のキューの再判定まで） 1件" in table
    _judge(run, tmp_path, {head: entrust})
    assert "先行の終了を待つ" in _judge(run, tmp_path, {waiting: entrust}, code=2)

    (runner.root() / periodic.FILE).write_text(json.dumps({"queue": {"at": time.time() + 1}}), encoding="utf-8")
    table = run("candidates")
    assert _wis(_next(table)) == [urgent, head, waiting, following]
    assert "前に1回任せた" in _judge(run, tmp_path, {head: f"{entrust}（2回目）"}, code=2)


def test_an_entrusted_wi_returns_when_the_judgment_is_withdrawn(tmp_path: pathlib.Path, notes: pathlib.Path, run: Run) -> None:
    _write_awi_file(notes, _name(1))
    run("candidates")
    _judge(run, tmp_path, {_name(1): f"{selection.ENTRUST}: ak@far"})
    _judge(run, tmp_path, {_name(1): ""})
    assert _wis(_next(run("candidates"))) == [_name(1)]
    assert "前に1回任せた" in _judge(run, tmp_path, {_name(1): f"{selection.ENTRUST}: ak@far"}, code=2)


def test_surplus_improvements_stay_out_of_the_ordinary_assignment(
    notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    ordinary, surplus = _name(1), _name(2)
    for name in (ordinary, surplus):
        _write_awi_file(notes, name, body=f"# 表題{name}\n\n本文")
    before = run("candidates", "--all")
    assert surplus in before[: before.index("## 割り当ての列")], "印がなければ通常の列に入る前提"
    _change(notes, surplus, "type: awi\n", "type: awi\nsource: surplus-improvement\npriority: low\n")
    table = run("candidates", "--all", session="second")
    following, queue, separate = (
        table[table.index(start) : table.index(end) if end else None]
        for start, end in (("## 次の割り当て", "## 割り当ての列"), ("## 割り当ての列", "## 余った"), ("## 余った", None))
    )
    assert ordinary in following and ordinary in queue
    assert surplus not in following + queue and surplus in separate


@pytest.mark.parametrize("waiting", [False, True])
@pytest.mark.parametrize(
    "metadata", ["source: surplus-improvement\npriority: low\n", "source: agent\npriority: low\n", "source: agent\n"]
)
@pytest.mark.parametrize("limited", [True, False])
def test_ordinary_wis_never_join_a_lane_for_surplus_quota(
    limited: bool,
    metadata: str,
    waiting: bool,
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _assignment_repo(tmp_path, notes, monkeypatch)
    monkeypatch.setattr(listing_candidates.RepositorySnapshot, "lane_limit", 1)
    improvement, ordinary = _name(1), _name(2)
    _write_awi_file(notes, improvement)
    _change(notes, improvement, "type: awi\n", f"type: awi\n{metadata}")
    branch = git_repository.run_git(repo, "branch", "--show-current").stdout.strip()
    create = ["lane", "create", "--repo", str(repo), "--base-branch", branch]
    option = ["--subscription-only", "claude"] if limited else []
    with pytest.raises(SystemExit) as result:
        atk.main([*create, "--lane", "lane-01", "--wi", improvement, *option], home=tmp_path)
    assert result.value.code == 0, capsys.readouterr().err
    capsys.readouterr()
    if waiting:
        _change(notes, improvement, "type: awi\n", 'type: awi\ncooldown_until: "2099-01-01T00:00:00+09:00"\n')
    _write_awi_file(notes, ordinary)

    table = run("candidates")

    assert _wis(_next(table)) == ([ordinary] if limited else [improvement, ordinary])
    assert ("新しいレーン" in table) == limited
    assert "ほかに追加を受けられるレーン" not in table
    with pytest.raises(SystemExit) as result:
        atk.main(_next(table), home=tmp_path)
    assert result.value.code == 0, capsys.readouterr().err
    shown = {row["record"]["display_lane"] for row in lane_records.list_resources()["records"]}
    assert shown == ({"lane-01", "improvement-lane-01"} if limited else {"lane-01"})


@pytest.mark.parametrize("limited", [False, True])
def test_a_lane_under_submission_is_shown_when_only_surplus_work_remains(
    limited: bool,
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _assignment_repo(tmp_path, notes, monkeypatch)
    running, improvement = _name(1), _name(2)
    _write_awi_file(notes, running)
    branch = git_repository.run_git(repo, "branch", "--show-current").stdout.strip()
    option = ["--subscription-only", "claude"] if limited else []
    with pytest.raises(SystemExit) as result:
        atk.main(
            ["lane", "create", "--repo", str(repo), "--base-branch", branch, "--lane", "lane-01", "--wi", running, *option],
            home=tmp_path,
        )
    assert result.value.code == 0, capsys.readouterr().err
    capsys.readouterr()
    _write_awi_file(notes, improvement)
    _change(notes, improvement, "type: awi\n", "type: awi\nsource: surplus-improvement\n")
    path = pathlib.Path(lane_records.list_resources()["records"][0]["record_path"])
    title = "improvement-lane-01" if limited else "lane-01"

    with lane_records.lane_locked(path, operation=lane_records.SUBMITTING):
        table = run("candidates", "--all")
        assert "## 次の割り当て: なし（割り当てられるWIがない）" in table
        assert f"{title}は取り込みの検証中（{assignments.submitting_since(path)}に開始）" in table
        assert "今足せる余り枠のレーン" not in table

    table = run("candidates", "--all")
    assert "検証中" not in table
    shown = re.search(r"今足せる余り枠のレーン: improvement-lane-01（claude、`--lane (\S+)`）\n", table)
    assert (shown is not None) == limited
    assert improvement in table
    if shown is not None:
        create = ["lane", "create", "--repo", str(repo), "--base-branch", branch, "--lane", shown[1], *option]
        with pytest.raises(SystemExit) as result:
            atk.main([*create, "--wi", running, "--wi", improvement], home=tmp_path)
        output = capsys.readouterr()
        assert result.value.code == 0, output.err
        assert json.loads(output.out)["reused"]
        records = [row["record"] for row in lane_records.list_resources()["records"]]
        assert [(record["record_path"], record["wis"]) for record in records] == [(str(path), [running, improvement])]


def test_another_open_lane_is_shown_with_the_value_that_reuses_it(
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _assignment_repo(tmp_path, notes, monkeypatch)
    monkeypatch.setattr(listing_candidates.RepositorySnapshot, "lane_limit", 2)
    branch = git_repository.run_git(repo, "branch", "--show-current").stdout.strip()

    def create(lane: str, *wis: str) -> dict:
        options = [value for wi in wis for value in ("--wi", wi)]
        with pytest.raises(SystemExit) as result:
            atk.main(["lane", "create", "--repo", str(repo), "--base-branch", branch, "--lane", lane, *options], home=tmp_path)
        output = capsys.readouterr()
        assert result.value.code == 0, output.err
        return json.loads(output.out)

    first, second, added = map(_name, range(1, 4))
    created = {}
    for name in (first, second):
        _write_awi_file(notes, name)
        record = create(f"lane-{name.removesuffix('.md')}", name)
        created[record["display_lane"]] = name
    _write_awi_file(notes, added)

    shown = re.search(r"ほかに追加を受けられるレーン: (lane-\d+)（`--lane (\S+)`）\n", run("candidates"))

    assert shown is not None
    reused = create(shown[2], created[shown[1]], added)
    assert reused["reused"] and reused["display_lane"] == shown[1]
    assert len(lane_records.list_resources()["records"]) == 2


@pytest.mark.parametrize("limit", [2, 3])
@pytest.mark.parametrize(
    ("idle", "creator", "joins"),
    [
        ("cooldown", "sup", True),
        ("cooldown_and_adopted", "sup", True),
        ("cooldown", "talk", False),
        ("processing_elsewhere", "sup", False),
        ("returned_locally", "sup", True),
        ("handed", "sup", False),
    ],
)
def test_an_idle_lane_with_only_waiting_wis_takes_the_next_ones(
    idle: str,
    creator: str,
    joins: bool,
    limit: int,
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _assignment_repo(tmp_path, notes, monkeypatch)
    monkeypatch.setattr(worktree_usage, "_external_process_paths", lambda **_kwargs: iter(()))
    monkeypatch.setattr(listing_candidates.RepositorySnapshot, "lane_limit", limit)
    git_repository.init_repository(notes, initial_branch="main")
    branch = git_repository.run_git(repo, "branch", "--show-current").stdout.strip()

    def atk_output(*argv: str) -> str:
        with pytest.raises(SystemExit) as result:
            atk.main(list(argv), home=tmp_path)
        captured = capsys.readouterr()
        assert result.value.code == 0, captured.err
        return captured.out

    def create(session: str, lane: str, *wis: str) -> None:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
        options = [value for wi in wis for value in ("--wi", wi)]
        atk_output("lane", "create", "--repo", str(repo), "--base-branch", branch, "--lane", lane, *options)

    target = ("--target-repo", "github.com/example/foo")
    waiting, finished, busy, busier, added = map(_name, range(1, 6))
    for name in (waiting, finished, busy, busier):
        _write_awi_file(notes, name)
    git_repository.commit_all(notes, "queue")
    create(creator, "lane-01", waiting, finished)
    create("sup", "lane-02", busy, busier)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", creator)
    if idle != "returned_locally":
        # 別ホストで差し戻すと、手元にはレーンの割当が残る。 pyfltr: allow-comment(判断の理由)
        monkeypatch.setattr(assignments, "record_returns", lambda _names, _at: [])
    atk_output("wi", "return-to-inbox", waiting, finished, *target)
    if idle in {"processing_elsewhere", "returned_locally"}:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "talk")
        atk_output("wi", "start-processing", waiting, *target)
    else:
        if idle == "cooldown_and_adopted":
            atk_output("wi", "adopt", finished, "--note", "済み", *target)
        mark = "merge_branch: handoff/x\n" if idle == "handed" else ""
        for name in (waiting, *(() if idle == "cooldown_and_adopted" else (finished,))):
            _change(notes, name, "type: awi\n", f'type: awi\n{mark}cooldown_until: "2099-01-01T00:00:00+09:00"\n')
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sup")
    _write_awi_file(notes, added)
    git_repository.commit_all(notes, "added")

    table = run("candidates")
    argv = _next(table)
    place = "lane-01へ足す" if joins else "lane-02へ足す"
    expected = [finished, added] if idle == "returned_locally" else [added]
    assert f"## 次の割り当て: github.com/example/fooの{len(expected)}件、{place}\n" in table
    found = [row for row in json.loads(atk_output("status", "--json"))["attention"] if row["kind"] == "next_assignment"]
    assert [(row["wis"], row["place"]) for row in found] == [(expected, place)]
    atk_output(*argv)
    lanes = {row["record"]["display_lane"]: row["record"]["wis"] for row in lane_records.list_resources()["records"]}
    assert set(expected) <= set(lanes["lane-01" if joins else "lane-02"])
