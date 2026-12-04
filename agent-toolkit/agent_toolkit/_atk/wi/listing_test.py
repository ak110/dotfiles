# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

import datetime
import json
import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config as _config
from agent_toolkit._atk.wi import frontmatter as _wi_frontmatter
from agent_toolkit._atk.wi import lease as _wi_lease
from agent_toolkit._atk.wi import listing as _wi_listing
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._atk.wi.layout import entry_path
from agent_toolkit._testing.wi_entry_files import write_awi, write_uwi
from agent_toolkit._testing.wi_listing_support import _clear_agent_environment as _clear_agent_environment
from agent_toolkit.atk_test import _make_subprocess_fake, _setup_notes, _write_awi_file, _write_uwi_file


@pytest.mark.parametrize("source", ["run-skill", "session-review", "process-wi", None])
@pytest.mark.parametrize("state", ["inbox", "processing"])
def test_candidates_include_answered_uwi_regardless_of_source(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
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
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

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
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _setup_notes(tmp_path)
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list"], home=tmp_path)

        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert captured.out == ""


class TestListSingle:
    def test_single_entry(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo", body="本文1")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list"], home=tmp_path)

        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert captured.out == "# awi\nfb-001.md: github.com/example/foo [inbox/normal/ready] 本文1\n"

    def test_cooldown_and_invalid_cooldown_display_stable_reasons(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """期限待ちと不正期限を安定した理由で表示する。"""
        notes = _setup_notes(tmp_path)
        pending = _write_awi_file(notes, "pending.md")
        invalid = _write_awi_file(notes, "invalid.md")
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
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list", "--skip-pull"], home=tmp_path, now=datetime.datetime.now(datetime.UTC))

        assert exc_info.value.code == 0
        output = capsys.readouterr().out
        assert "blocked_reason=cooldown-until cooldown_until=2999-01-01T00:00:00+00:00" in output
        assert "blocked_reason=invalid-cooldown" in output

    def test_legacy_confirmation_keeps_cooldown_reason(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """旧確認キーがあっても期限による待機理由を表示する。"""
        notes = _setup_notes(tmp_path)
        pending = _write_awi_file(notes, "pending.md")
        pending.write_text(
            pending.read_text(encoding="utf-8").replace(
                "type: awi\n",
                "type: awi\nconfirmation: required\ncooldown_until: '2999-01-01T00:00:00+00:00'\n",
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list", "--skip-pull"], home=tmp_path, now=datetime.datetime.now(datetime.UTC))

        assert exc_info.value.code == 0
        output = capsys.readouterr().out
        assert "pending.md" in output
        assert "blocked_reason=cooldown-until" in output
        assert "cooldown_until=" in output

    def test_unfinished_item_with_missing_plan_file_is_listed_as_normal_awi(
        self,
        monkeypatch: pytest.MonkeyPatch,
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
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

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
        monkeypatch: pytest.MonkeyPatch,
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
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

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
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
        content: str,
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = entry_path(notes, "malformed.md", fallback_date=datetime.date(2026, 10, 1))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list", "--jsonl"], home=tmp_path)

        assert exc_info.value.code == 0
        record = json.loads(capsys.readouterr().out)
        assert record["type"] is None
        assert record["blocked_reason"] == "frontmatter-broken"


class TestListMultipleRepos:
    def test_multiple_repos_grouped(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        _write_awi_file(notes, "fb-001.md", target_repo="github.com/example/foo")
        _write_awi_file(notes, "fb-002.md", target_repo="github.com/example/bar")
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list"], home=tmp_path)

        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert captured.out.splitlines() == [
            "# awi",
            "fb-001.md: github.com/example/foo [inbox/normal/ready] テスト本文",
            "fb-002.md: github.com/example/bar [inbox/normal/ready] テスト本文",
        ]

    def test_type_groups_sort_by_filename_independently_of_state(
        self,
        monkeypatch: pytest.MonkeyPatch,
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
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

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
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    filename = "report.md"
    report = _write_uwi_file(notes, filename, target_repo="github.com/example/repo", answer="採用", source="run-skill")
    report.write_text(
        report.read_text(encoding="utf-8").replace("type: uwi\n", "type: uwi\nrun_skill_report: true\n"),
        encoding="utf-8",
    )
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))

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
    with pytest.raises(SystemExit) as competing_start:
        atk.main(["wi", "start-processing", filename], home=tmp_path)
    assert competing_start.value.code != 0
    capsys.readouterr()
    run("adopt", filename)
    assert f"### {filename} " not in run(*show)
