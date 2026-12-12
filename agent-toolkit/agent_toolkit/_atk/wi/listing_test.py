# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

import datetime
import json
import pathlib
import subprocess

import pytest
from _pytest.capture import CaptureResult

from agent_toolkit import atk
from agent_toolkit._atk import config as _config
from agent_toolkit._atk.wi import frontmatter as _wi_frontmatter
from agent_toolkit._atk.wi import lease as _wi_lease
from agent_toolkit._atk.wi import listing as _wi_listing
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._atk.wi.layout import entry_path
from agent_toolkit._common import display_time
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing.atk_support import _make_subprocess_fake
from agent_toolkit._testing.wi_entry_files import write_awi, write_uwi
from agent_toolkit._testing.wi_listing_support import _clear_agent_environment as _clear_agent_environment
from agent_toolkit.atk_test import _setup_notes, _write_awi_file, _write_uwi_file


def _run_wi(capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path, code: int, argv: list[str]) -> CaptureResult[str]:
    with pytest.raises(SystemExit) as exc_info:
        atk.main(argv, home=tmp_path)
    assert exc_info.value.code == code
    return capsys.readouterr()


@pytest.fixture(autouse=True)
def _git_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))


@pytest.mark.parametrize("source", ["run-skill", None])
@pytest.mark.parametrize("state", ["inbox", "processing"])
def test_candidates_include_answered_uwi_regardless_of_source(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    source: str | None,
    state: str,
) -> None:
    notes = _setup_notes(tmp_path)
    for name, answer in (("approval.md", "はい"), ("report.md", "確認済み"), ("unanswered.md", "")):
        write_uwi(notes, name, answer=answer, source=source, state=state)
    for name in ("report.md", "unanswered.md"):
        report = notes / "2026/10" / name
        report.write_text(
            report.read_text(encoding="utf-8").replace("type: uwi\n", "type: uwi\nrun_skill_report: true\n"),
            encoding="utf-8",
        )
    write_uwi(notes, "held.md", answer="はい", source=source, state="hold")
    write_awi(notes, "dependent.md", depends_on=("approval.md",))
    repositories = (_config.ConfiguredRepository("github.com/example/repo", tmp_path, tmp_path / ".git"),)

    with pytest.raises(SystemExit) as exc_info:
        atk.main(
            [
                "wi",
                "show",
                "--all",
                "--type=uwi",
                "--answered=yes",
                "--status=processable",
                "--skip-pull",
                "--target-repo=github.com/example/repo",
            ],
            home=tmp_path,
        )

    assert exc_info.value.code == 0
    output = capsys.readouterr()
    assert not output.err
    acquired = {}
    for block in output.out.split("\n### ")[1:]:
        heading, _, text = block.partition("\n")
        parsed = parse_frontmatter(text)
        assert parsed is not None
        acquired[heading.split()[0]] = parsed
    assert set(acquired) == {"approval.md", "report.md"}
    assert "はい" in acquired["approval.md"][1]
    assert "確認済み" in acquired["report.md"][1]
    assert acquired["report.md"][0]["run_skill_report"] == "true"

    snapshot = _wi_listing.configured_repo_snapshot(notes, repositories)[0]

    assert {entry[0].name for entry in snapshot.candidates} == {"approval.md", "dependent.md", "report.md"}
    assert {record["filename"] for record in snapshot.candidate_records()} == {"approval.md", "dependent.md", "report.md"}


class TestListEmpty:
    def test_empty_inbox(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _setup_notes(tmp_path)

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "list"])
        assert captured.out == ""


class TestListSingle:
    def test_cooldown_and_invalid_cooldown_display_stable_reasons(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """期限待ちと不正期限を安定した理由で表示し、旧確認キーがあっても期限の理由を保つ。 pyfltr: allow-comment"""
        notes = _setup_notes(tmp_path)
        pending = _write_awi_file(notes, "pending.md")
        invalid = _write_awi_file(notes, "invalid.md")
        legacy = _write_awi_file(notes, "legacy-confirmation.md")
        legacy.write_text(
            legacy.read_text(encoding="utf-8").replace(
                "type: awi\n", "type: awi\nconfirmation: required\ncooldown_until: '2999-01-01T00:00:00+00:00'\n"
            ),
            encoding="utf-8",
        )
        pending.write_text(
            pending.read_text(encoding="utf-8").replace(
                "type: awi\n",
                "type: awi\ncooldown_until: '2999-01-01T00:00:00+00:00'\n",
            ),
            encoding="utf-8",
        )
        invalid.write_text(
            invalid.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ncooldown_until: bad\n"),
            encoding="utf-8",
        )

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list", "--skip-pull"], home=tmp_path, now=datetime.datetime.now(datetime.UTC))

        assert exc_info.value.code == 0
        output = capsys.readouterr().out
        assert (
            output.count(
                "blocked_reason=cooldown-until "
                f"cooldown_until={display_time.local_iso('2999-01-01T00:00:00+00:00')} cooldown_reason=未記録"
            )
            == 2
        )
        assert "legacy-confirmation.md" in output
        assert "blocked_reason=invalid-cooldown" in output

    def test_cooldown_basis_and_processing_owner_are_listed_beside_their_state(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """冷却中の項目は期限と根拠（理由か再確認の回数）を、処理中の項目は所有者と判定と経過を、本文を開かずに一覧で読める。

        pyfltr: allow-comment
        """
        notes = _setup_notes(tmp_path)

        def write(name: str, old: str, new: str) -> None:
            path = _write_awi_file(notes, name)
            path.write_text(path.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")

        write(
            "cooling.md",
            "type: awi\n",
            "type: awi\ncooldown_until: '2999-01-01T00:00:00+00:00'\ncooldown_reason: 上流の公開待ち\n",
        )
        write("recheck.md", "type: awi\n", "type: awi\ncooldown_until: '2999-01-01T00:00:00+00:00'\ncooldown_recheck: 2\n")
        acquired = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=26)
        owner = _wi_lease.Owner("a" * 32, "elsewhere", _wi_lease.Kind.CONVERSATION, "s-1", None, acquired)
        frontmatter = "".join(
            f"  {key}: '{value}'\n" for key, value in owner.to_frontmatter().items() if isinstance(value, str)
        )
        write("owned.md", "state: inbox\n", f"state: processing\nowner:\n{frontmatter}")
        write("unowned.md", "state: inbox\n", "state: processing\n")
        write("held.md", "state: inbox\n", "state: hold\n")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list", "--skip-pull", "--no-jsonl", "--state=all"], home=tmp_path)
        assert exc_info.value.code == 0
        lines = {
            line.split(":", 1)[0]: line
            for line in capsys.readouterr().out.splitlines()
            if line.endswith(".md") or ".md:" in line
        }
        assert (
            f"cooldown_until={display_time.local_iso('2999-01-01T00:00:00+00:00')} cooldown_reason=上流の公開待ち"
            in lines["cooling.md"]
        )
        assert f"cooldown_until={display_time.local_iso('2999-01-01T00:00:00+00:00')} cooldown_recheck=2" in lines["recheck.md"]
        assert "cooldown_reason" not in lines["recheck.md"]
        assert " owner=conversation@elsewhere owner_status=other_host elapsed=1d2h " in lines["owned.md"]
        assert " owner=未記録" in lines["unowned.md"]
        assert "owner=" not in lines["held.md"] and "held_" not in lines["held.md"]

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list", "--skip-pull", "--jsonl", "--state=all"], home=tmp_path)
        assert exc_info.value.code == 0
        records = {record["filename"]: record for record in map(json.loads, capsys.readouterr().out.splitlines())}
        assert records["cooling.md"]["cooldown_until"] == display_time.local_iso("2999-01-01T00:00:00+00:00")
        assert records["cooling.md"]["cooldown_reason"] == "上流の公開待ち"
        assert records["cooling.md"]["cooldown_recheck"] is None
        assert records["recheck.md"]["cooldown_recheck"] == 2
        assert records["recheck.md"]["cooldown_reason"] is None
        described = records["owned.md"]["owner"]
        assert described == {
            "kind": "conversation",
            "host": "elsewhere",
            "status": "other_host",
            "session": "s-1",
            "acquired": acquired.astimezone().isoformat(timespec="seconds"),
            "elapsed_seconds": described["elapsed_seconds"],
        }
        assert 26 * 3600 <= described["elapsed_seconds"] < 27 * 3600
        assert records["unowned.md"]["owner"] is None and records["cooling.md"]["owner"] is None
        assert all("hold_record" not in record for record in records.values())

    def test_unfinished_item_with_missing_plan_file_is_listed_as_normal_awi(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """廃止した計画ファイル付きの型の未終了項目は、計画ファイルが無くても待機理由なしで着手可能と表示する。"""
        notes = _setup_notes(tmp_path)
        entry = _write_awi_file(notes, "plan.md")
        entry.write_text(
            entry.read_text(encoding="utf-8").replace(
                "type: awi\n",
                "type: awi\nplan_file: $(atk config get private_notes)/plans/2026/08/30-working-plan-a1b2.md\n",
            ),
            encoding="utf-8",
        )

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list", "--skip-pull"], home=tmp_path)

        assert exc_info.value.code == 0
        output = capsys.readouterr().out
        assert "missing-plan-file" not in output
        assert "inbox/plan/ready" in output


class TestListMalformedFrontmatter:
    @pytest.mark.parametrize(
        ("content", "label", "expected_exit"),
        [
            ("本文のみ\n", "frontmatterなし", 0),
            ("---\ncreated: 2024\n本文\n", "閉じ区切りなし", 0),
            ("---\nstate: inbox\ncreated: 2024\n---\n\n本文\n", "target_repo欠落", 2),
        ],
    )
    def test_malformed_frontmatter_falls_back_to_unknown(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        content: str,
        label: str,
        expected_exit: int,
    ) -> None:
        del label
        notes = _setup_notes(tmp_path)
        path = entry_path(notes, "malformed.md", fallback_date=datetime.date(2026, 10, 1))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list", "--skip-pull"], home=tmp_path)

        assert exc_info.value.code == expected_exit
        captured = capsys.readouterr()
        if expected_exit == 0:
            assert captured.out.startswith("# unknown\n")
            assert "[inbox/frontmatter-broken/blocked]" in captured.out
            assert "blocked_reason=frontmatter-broken" not in captured.out
            assert not captured.err
        else:
            assert not captured.out
            # 終了コード2で打ち切るため、失敗行と次の操作で返す。
            assert "失敗: frontmatterのtypeが不正または欠落" in captured.err
            assert "atk wi edit" in captured.err.split("\n次の操作: ", 1)[1]

    @pytest.mark.parametrize("content", ["本文のみ\n", "---\ncreated: 2024\n本文\n"])
    def test_malformed_frontmatter_json_type_is_null(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        content: str,
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = entry_path(notes, "malformed.md", fallback_date=datetime.date(2026, 10, 1))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list", "--jsonl"], home=tmp_path)

        assert exc_info.value.code == 0
        record = json.loads(capsys.readouterr().out)
        assert record["type"] is None
        assert record["blocked_reason"] == "frontmatter-broken"


class TestListMultipleRepos:
    def test_multiple_repos_grouped(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo")
        _write_awi_file(notes, "fb-002.md", target_repo="github.com/example/bar")

        captured = _run_wi(capsys, tmp_path, 0, ["wi", "list"])
        assert captured.out.splitlines() == [
            "# awi",
            "fb-001.md: github.com/example/foo [inbox/normal/ready] テスト本文",
            "fb-002.md: github.com/example/bar [inbox/normal/ready] テスト本文",
        ]

    def test_type_groups_sort_by_filename_independently_of_state(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "z-awi.md", body="AWI")
        awi_processing = _write_awi_file(notes, "a-awi.md", body="処理中AWI")
        _write_uwi_file(notes, "z-uwi.md", question="未回答", answer="")
        uwi_processing = _write_uwi_file(notes, "a-uwi.md", question="回答済み", answer="回答")
        held = _wi_lease.acquire(datetime.datetime.now(datetime.UTC), {}).to_frontmatter()
        for path in (awi_processing, uwi_processing):
            parsed = _wi_frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
            assert parsed is not None
            data, body = parsed
            path.write_text(
                _wi_frontmatter.serialize_frontmatter({**data, "state": "processing", _wi_lease.KEY: held}, body),
                encoding="utf-8",
            )

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list", "--status=all"], home=tmp_path)

        assert exc_info.value.code == 0
        output = capsys.readouterr().out
        lines = output.splitlines()
        assert [line.split(":", 1)[0] for line in lines] == [
            "# awi",
            "a-awi.md",
            "z-awi.md",
            "# uwi",
            "a-uwi.md",
            "z-uwi.md",
        ]
        assert "[processing/" in lines[1]
        assert "[inbox/" in lines[2]
        assert "[processing/answered]" in lines[4]
        assert "[inbox/unanswered]" in lines[5]


def test_run_skill_report_followup_respects_processing_and_terminal_states(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    filename = "report.md"
    report = _write_uwi_file(notes, filename, target_repo="github.com/example/repo", answer="採用", source="run-skill")
    report.write_text(
        report.read_text(encoding="utf-8").replace("type: uwi\n", "type: uwi\nrun_skill_report: true\n"),
        encoding="utf-8",
    )

    def run(*args: str) -> str:
        with pytest.raises(SystemExit) as result:
            atk.main(["wi", *args], home=tmp_path)
        assert result.value.code == 0
        return capsys.readouterr().out

    show = (
        "show",
        "--all",
        "--type=uwi",
        "--state=active",
        "--source=run-skill",
        "--target-repo=github.com/example/repo",
        "--skip-pull",
    )
    assert f"### {filename} [inbox/answered]" in run(*show)
    run("start-processing", filename)
    assert f"### {filename} [processing/answered]" in run(*show)
    run("start-processing", filename)
    assert f"### {filename} [processing/answered]" in run(*show)
    run("adopt", filename)
    assert f"### {filename} " not in run(*show)


@pytest.mark.parametrize(
    ("holder", "lane", "kind", "status"),
    [
        pytest.param(
            ("elsewhere", _wi_lease.Kind.DELEGATE), True, "delegate", "other_host", id="other-host-lane-named-locally"
        ),
        pytest.param(("elsewhere", _wi_lease.Kind.DELEGATE), False, "delegate", "other_host", id="other-host-delegate"),
        pytest.param(("here", _wi_lease.Kind.DELEGATE), True, "lane", "alive", id="local-lane"),
        pytest.param(("here", _wi_lease.Kind.DELEGATE), False, "delegate", "alive", id="local-delegate"),
        pytest.param(("here", _wi_lease.Kind.CONVERSATION), False, "conversation", "ended", id="ended-conversation"),
    ],
)
def test_owner_view_names_the_kind_from_local_lanes_only_and_shows_ended_owners(
    monkeypatch: pytest.MonkeyPatch, holder: tuple[str, _wi_lease.Kind], lane: bool, kind: str, status: str
) -> None:
    """手元のレーンの所有登録で種類を見分けるのは手元のホストの委譲先だけで、別のホストは記録された種類を出す。

    書き換えない読取で終了を確かめた所有者は、既定の`alive`ではなく`ended`と出す。  pyfltr: allow-comment
    """
    now = datetime.datetime(2026, 12, 8, tzinfo=datetime.UTC)
    host, owner_kind = holder
    process = ProcessIdentity(4242, 1000.0, None) if owner_kind is _wi_lease.Kind.CONVERSATION else None
    owner = _wi_lease.Owner("a" * 32, host, owner_kind, "s-1", process, now - datetime.timedelta(hours=1))
    observer = _wi_lease.Observer("here", frozenset(), lambda _session: "running", alive=lambda _identity: False)
    monkeypatch.setattr(_wi_listing, "_lane_wis", lambda: frozenset({"owned.md"} if lane else ()))
    view = _wi_listing.OwnerView(now)
    monkeypatch.setattr(view, "observer", lambda: observer)

    described = view.describe("owned.md", {"state": "processing", _wi_lease.KEY: owner.to_frontmatter()})

    assert described is not None
    assert (described["kind"], described["status"]) == (kind, status)
