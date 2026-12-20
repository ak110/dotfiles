import datetime
import pathlib
import subprocess
from typing import Any
from unittest import mock

import pytest

from agent_toolkit._atk import config as _config
from agent_toolkit._atk.serve import wi_operations
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import entry_text, frontmatter
from agent_toolkit._atk.wi import listing as _wi_listing
from agent_toolkit._atk.wi import readiness as _wi_readiness
from agent_toolkit._common import display_time
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_entry_files import write_awi, write_uwi


class TestReadiness:
    def test_ready_awi_is_actionable(self, tmp_path: pathlib.Path) -> None:
        write_awi(tmp_path, "awi.md")

        result = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert result.ready == ("awi.md",)
        assert result.actionable_count == 1

    def test_startable_together_requires_every_prerequisite_in_inbox(self, tmp_path: pathlib.Path) -> None:
        """先行が処理中なら、その先を待つWIも含めて、一緒に割り当ててもすぐには始められない。  pyfltr: allow-comment"""
        repo = "github.com/example/repo"
        write_awi(tmp_path, "first.md")
        write_awi(tmp_path, "second.md", depends_on=("first.md",))
        write_awi(tmp_path, "third.md", depends_on=("second.md",))
        write_awi(tmp_path, "processing.md", state="processing")
        write_awi(tmp_path, "behind.md", depends_on=("processing.md", "first.md"))
        write_awi(tmp_path, "behind-next.md", depends_on=("behind.md",))
        write_awi(tmp_path, "processing-waits.md", state="processing", depends_on=("first.md",))

        before = _wi_readiness.calculate_readiness(tmp_path, repo)
        assert before.startable_together == {"second.md", "third.md"}
        assert set(before.internal_dependency_waits) > {"second.md", "third.md", "behind.md", "behind-next.md"}

        write_awi(tmp_path, "first.md", state="processing")
        assert _wi_readiness.calculate_readiness(tmp_path, repo).startable_together == frozenset()

    def test_legacy_local_path_matches_canonical_readiness_target(self, tmp_path: pathlib.Path) -> None:
        local_repo = tmp_path / "repo"
        git_repository.init_repository(local_repo, origin="git@github.com:example/repo.git")
        write_awi(tmp_path, "legacy.md", target_repo=str(local_repo))
        write_awi(tmp_path, "current.md", target_repo="github.com/example/repo")
        write_awi(tmp_path, "missing.md", target_repo=str(tmp_path / "missing"))

        result = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert result.ready == ("current.md", "legacy.md")

    def test_cooldown_uses_utc_boundary_and_does_not_block_other_ready_entries(self, tmp_path: pathlib.Path) -> None:
        """期限前だけ対象項目を抑制し、同値境界では通常の着手可否へ戻す。"""
        now = datetime.datetime(2026, 8, 12, tzinfo=datetime.UTC)
        write_awi(tmp_path, "cooldown.md", cooldown_until="2026-08-12T09:00:00+09:00")
        write_awi(tmp_path, "ready.md")

        before = _wi_readiness.calculate_readiness(
            tmp_path,
            "github.com/example/repo",
            now=now - datetime.timedelta(microseconds=1),
        )
        boundary = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo", now=now)

        assert before.cooldown_pending == ("cooldown.md",)
        assert before.ready == ("ready.md",)
        assert before.actionable_count == 1
        assert boundary.ready == ("cooldown.md", "ready.md")

    @pytest.mark.parametrize("value", ["", "not-a-date", "2026-08-12T00:00:00", 123])
    def test_invalid_cooldown_is_one_actionable_repair(
        self,
        tmp_path: pathlib.Path,
        value: object,
    ) -> None:
        """不正期限をblockedの単一修復対象として数える。"""
        write_awi(tmp_path, "awi.md", cooldown_until=value)

        result = _wi_readiness.calculate_readiness(
            tmp_path,
            "github.com/example/repo",
            now=datetime.datetime(2026, 8, 12, tzinfo=datetime.UTC),
        )

        assert result.invalid_cooldowns == ("awi.md",)
        assert result.blocked == ("awi.md",)
        assert result.actionable_count == 1

    def test_uwi_cooldown_is_invalid_instead_of_suppressing_user_decision(self, tmp_path: pathlib.Path) -> None:
        """外部編集でUWIへ設定された期限はユーザー判断待ちへ適用しない。"""
        write_uwi(tmp_path, "uwi.md")
        path = tmp_path / "2026/10/uwi.md"
        path.write_text(
            path.read_text(encoding="utf-8").replace(
                "type: uwi\n",
                "type: uwi\ncooldown_until: '2999-01-01T00:00:00+00:00'\n",
            ),
            encoding="utf-8",
        )

        result = _wi_readiness.calculate_readiness(
            tmp_path,
            "github.com/example/repo",
            now=datetime.datetime(2026, 8, 12, tzinfo=datetime.UTC),
        )

        assert result.invalid_cooldowns == ("uwi.md",)
        assert not result.cooldown_pending
        assert result.actionable_count == 1

    def test_readiness_and_serve_api_share_cooldown_applicability(self, tmp_path: pathlib.Path) -> None:
        """同じ未来期限を持つAWIとUWIで、着手可否と画面用APIが同じ種別条件を使う。

        画面用APIが日時の解析だけで期限を返すと、着手可否が不正期限とするUWIを画面が冷却中と示す。
        """
        deadline = "2099-01-02T00:00:10+00:00"
        write_awi(tmp_path, "awi.md", cooldown_until=deadline)
        write_uwi(tmp_path, "uwi.md")
        uwi_path = tmp_path / "2026/10/uwi.md"
        uwi_path.write_text(
            uwi_path.read_text(encoding="utf-8").replace("type: uwi\n", f"type: uwi\ncooldown_until: '{deadline}'\n"),
            encoding="utf-8",
        )

        result = _wi_readiness.calculate_readiness(
            tmp_path,
            "github.com/example/repo",
            now=datetime.datetime(2099, 1, 2, tzinfo=datetime.UTC),
        )
        entries, warnings = wi_operations.Operations(tmp_path).entries_with_warnings({"status": "inbox"})

        assert result.cooldown_pending == ("awi.md",)
        assert result.invalid_cooldowns == ("uwi.md",)
        assert not warnings
        assert {entry["filename"]: entry["cooldown_until"] for entry in entries} == {
            "awi.md": display_time.local_iso(deadline),
            "uwi.md": None,
        }

    def test_pending_cooldown_suppresses_existing_repairs_until_deadline(self, tmp_path: pathlib.Path) -> None:
        """期限前は既存修復診断を抑制し、期限到達後に再び有効化する。"""
        now = datetime.datetime(2026, 8, 12, tzinfo=datetime.UTC)
        write_awi(
            tmp_path,
            "missing.md",
            cooldown_until="2026-08-15T00:00:00+00:00",
            depends_on=("absent.md",),
        )
        invalid = write_awi(
            tmp_path,
            "invalid.md",
            cooldown_until="2026-08-15T00:00:00+00:00",
        )
        invalid.write_text(
            invalid.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ndepends_on: malformed\n"),
            encoding="utf-8",
        )
        write_awi(
            tmp_path,
            "self.md",
            cooldown_until="2026-08-15T00:00:00+00:00",
            depends_on=("self.md",),
        )
        write_awi(
            tmp_path,
            "cycle.md",
            cooldown_until="2026-08-15T00:00:00+00:00",
            depends_on=("cycle-peer.md",),
        )
        write_awi(
            tmp_path,
            "cycle-peer.md",
            target_repo="github.com/example/other",
            depends_on=("cycle.md",),
        )

        pending = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo", now=now)
        expired = _wi_readiness.calculate_readiness(
            tmp_path,
            "github.com/example/repo",
            now=now + datetime.timedelta(days=3),
        )

        assert pending.actionable_count == 0
        assert not pending.invalid_dependencies
        assert not pending.missing_dependencies
        assert not pending.self_dependencies
        assert not pending.cyclic_dependencies
        assert expired.invalid_dependencies == ("invalid.md",)
        assert expired.missing_dependencies == ("missing.md",)
        assert expired.self_dependencies == ("self.md",)
        assert expired.cyclic_dependencies == ("cycle.md", "self.md")
        assert expired.actionable_count == 4

    def test_legacy_confirmation_preserves_cooldown_and_dependency_checks(self, tmp_path: pathlib.Path) -> None:
        now = datetime.datetime(2026, 8, 12, tzinfo=datetime.UTC)
        _with_frontmatter(write_awi(tmp_path, "required.md"), "confirmation: required")
        _with_frontmatter(write_awi(tmp_path, "typo.md"), "confirmation: yes")
        _with_frontmatter(write_awi(tmp_path, "confirmed.md"), "confirmation: confirmed")
        # 旧確認キーがあっても不正な期限と欠落した依存先を検出する。
        _with_frontmatter(
            write_awi(tmp_path, "required-broken.md", cooldown_until="not-a-date", depends_on=("absent.md",)),
            "confirmation: required",
        )
        # 未到来の期限は維持し、期限を過ぎれば着手可能になる。
        _with_frontmatter(
            write_awi(tmp_path, "confirmed-cooldown.md", cooldown_until="2026-08-13T00:00:00+00:00"),
            "confirmation: confirmed",
        )
        write_uwi(tmp_path, "uwi.md")
        _with_frontmatter(tmp_path / "2026/10/uwi.md", "confirmation: required", marker="type: uwi\n")

        result = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo", now=now)
        later = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo", now=now + datetime.timedelta(days=365))
        entries, warnings = wi_operations.Operations(tmp_path).entries_with_warnings({"status": "inbox"})

        assert result.ready == ("confirmed.md", "required.md", "typo.md")
        assert result.cooldown_pending == ("confirmed-cooldown.md",)
        assert result.invalid_cooldowns == ("required-broken.md",)
        assert result.missing_dependencies == ("required-broken.md",)
        assert result.actionable_count == 4
        assert later.ready == ("confirmed-cooldown.md", "confirmed.md", "required.md", "typo.md")
        assert not warnings
        assert all("confirmation" not in entry for entry in entries)

    def test_broken_frontmatter_remains_actionable_with_target_repo_filter(self, tmp_path: pathlib.Path) -> None:
        inbox = tmp_path / "inbox"
        inbox.mkdir()
        (inbox / "broken.md").write_text("---\ntarget_repo: [broken\n", encoding="utf-8")
        write_awi(tmp_path, "other.md", target_repo="github.com/example/other")

        result = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert result.frontmatter_broken == ("broken.md",)
        assert result.frontmatter_broken_needs_uwi == ("broken.md",)
        assert result.actionable_count == 1
        assert "other.md" not in (*result.ready, *result.blocked)

    def test_unanswered_uwi_blocks_explicit_dependency(self, tmp_path: pathlib.Path) -> None:
        write_uwi(tmp_path, "answer.md")
        write_awi(tmp_path, "awi.md", depends_on=("answer.md",))

        result = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert result.blocked == ("answer.md", "awi.md")
        assert result.actionable_count == 0

    @pytest.mark.parametrize("multiple", [False, True])
    def test_uwi_answer_releases_candidates_in_same_snapshot(self, tmp_path: pathlib.Path, multiple: bool) -> None:
        write_uwi(tmp_path, "answer.md")
        dependencies = ("answer.md", "ordinary.md") if multiple else ("answer.md",)
        write_awi(tmp_path, "awi.md", depends_on=dependencies)
        write_awi(tmp_path, "held.md", state="hold", depends_on=("answer.md",))
        if multiple:
            write_awi(tmp_path, "ordinary.md")
        repositories = (_config.ConfiguredRepository("github.com/example/repo", tmp_path, tmp_path / ".git"),)

        before = _wi_listing.configured_repo_snapshot(tmp_path, repositories)[0]
        assert "awi.md" not in before.readiness.internal_dependency_waits
        assert {entry[0].name for entry in before.candidates} == ({"ordinary.md"} if multiple else set())

        assert "held.md" not in {entry[0].name for entry in before.candidates}

        write_uwi(tmp_path, "answer.md", answer="回答済み")
        after = _wi_listing.configured_repo_snapshot(tmp_path, repositories)[0]
        assert after.readiness.internal_dependency_waits == ("awi.md",)
        assert {entry[0].name for entry in after.candidates} == {
            "answer.md",
            "awi.md",
            *({"ordinary.md"} if multiple else set()),
        }

    def test_transitive_dependency_on_unanswered_uwi_stays_out_of_candidates(self, tmp_path: pathlib.Path) -> None:
        write_uwi(tmp_path, "u.md")
        write_awi(tmp_path, "b.md", depends_on=("u.md",))
        write_awi(tmp_path, "a.md", depends_on=("b.md",))
        write_awi(tmp_path, "d.md")
        write_awi(tmp_path, "c.md", depends_on=("d.md",))
        repositories = (_config.ConfiguredRepository("github.com/example/repo", tmp_path, tmp_path / ".git"),)

        before = _wi_listing.configured_repo_snapshot(tmp_path, repositories)[0]
        assert before.readiness.internal_dependency_waits == ("c.md",)
        assert {entry[0].name for entry in before.candidates} == {"c.md", "d.md"}

        write_uwi(tmp_path, "u.md", answer="回答済み")
        after = _wi_listing.configured_repo_snapshot(tmp_path, repositories)[0]
        assert after.readiness.internal_dependency_waits == ("a.md", "b.md", "c.md")
        assert {entry[0].name for entry in after.candidates} == {"a.md", "b.md", "c.md", "d.md", "u.md"}

    @pytest.mark.parametrize("source", ["run-skill", "session-review", "process-wi", None])
    def test_answered_approval_is_ready_regardless_of_source(self, tmp_path: pathlib.Path, source: str | None) -> None:
        for name, answer in (("approval.md", "はい"), ("report.md", "確認済み"), ("unanswered.md", "")):
            write_uwi(tmp_path, name, answer=answer, source=source)
        _with_frontmatter(tmp_path / "2026/10/report.md", "run_skill_report: true", marker="type: uwi\n")
        write_uwi(tmp_path, "held.md", answer="はい", source=source, state="hold")
        write_awi(tmp_path, "approval-dependent.md", depends_on=("approval.md",))
        write_awi(tmp_path, "report-dependent.md", depends_on=("report.md",))
        write_awi(tmp_path, "transitive-report.md", depends_on=("report-dependent.md",))

        result = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert result.ready == ("approval.md", "report.md")
        assert result.internal_dependency_waits == ("approval-dependent.md", "report-dependent.md", "transitive-report.md")
        assert result.actionable_count == 2
        assert _wi_readiness.count_pending_entries(tmp_path, target_repo="github.com/example/repo") == 2

    def test_answered_uwi_does_not_satisfy_explicit_dependency_while_active(self, tmp_path: pathlib.Path) -> None:
        write_uwi(tmp_path, "answer.md", answer="回答済み")
        write_awi(tmp_path, "awi.md", depends_on=("answer.md",))

        result = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert result.ready == ("answer.md",)
        assert result.blocked == ("awi.md",)
        assert result.actionable_count == 1

    @pytest.mark.parametrize("relation", ["missing", "self", "cycle"])
    def test_invalid_dependency_relationship_is_actionable_for_repair(
        self,
        tmp_path: pathlib.Path,
        relation: str,
    ) -> None:
        if relation == "missing":
            write_awi(tmp_path, "first.md", depends_on=("absent.md",))
        elif relation == "self":
            write_awi(tmp_path, "first.md", depends_on=("first.md",))
        else:
            write_awi(tmp_path, "first.md", depends_on=("second.md",))
            write_awi(tmp_path, "second.md", depends_on=("first.md",))

        result = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert result.actionable_count >= 1
        assert not result.ready

    def test_legacy_entry_dependency_remains_readable(self, tmp_path: pathlib.Path) -> None:
        write_awi(tmp_path, "dependency.md")
        write_awi(
            tmp_path,
            "awi.md",
            legacy_dependency="    kind: entries\n    filenames:\n      - dependency.md",
        )

        result = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert result.ready == ("dependency.md",)
        assert result.blocked == ("awi.md",)

    def test_legacy_external_repo_dependencies_share_readiness_resolver_cache(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        external_repo = tmp_path / "external-repo"
        git_repository.init_repository(external_repo, origin="git@github.com:example/external.git")
        legacy_dependency = f"    kind: external-repo-entry\n    filenames:\n      - done.md\n    target_repo: {external_repo}"
        write_awi(tmp_path, "first.md", legacy_dependency=legacy_dependency)
        write_awi(tmp_path, "second.md", legacy_dependency=legacy_dependency)
        write_awi(
            tmp_path,
            "done.md",
            state="adopted",
            target_repo="github.com/example/external",
        )
        original_run = subprocess.run
        git_resolutions = 0

        def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            nonlocal git_resolutions
            if args == ["git", "-C", str(external_repo), "remote", "get-url", "origin"]:
                git_resolutions += 1
            return original_run(args, **kwargs)

        monkeypatch.setattr(subprocess, "run", run)

        result = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert result.ready == ("first.md", "second.md")
        assert git_resolutions == 1

    @pytest.mark.parametrize(
        ("legacy_dependency", "other_active"),
        [
            (
                "    kind: external-upstream\n"
                "    condition: upstream待ち\n"
                "    recheck_after: '2999-01-01T00:00:00+00:00'\n"
                "    hold_reason: 未到来",
                False,
            ),
            ("    kind: inbox-empty", True),
        ],
    )
    def test_legacy_condition_remains_blocked_until_satisfied(
        self,
        tmp_path: pathlib.Path,
        legacy_dependency: str,
        other_active: bool,
    ) -> None:
        write_awi(tmp_path, "awi.md", legacy_dependency=legacy_dependency)
        if other_active:
            write_awi(tmp_path, "other.md")

        result = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert "awi.md" in result.blocked
        assert "awi.md" not in result.ready

    def test_legacy_external_upstream_becomes_ready_after_recheck_time(self, tmp_path: pathlib.Path) -> None:
        write_awi(
            tmp_path,
            "awi.md",
            legacy_dependency=(
                "    kind: external-upstream\n"
                "    condition: upstream待ち\n"
                "    recheck_after: '2000-01-01T00:00:00+00:00'\n"
                "    hold_reason: 再評価"
            ),
        )

        result = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert result.ready == ("awi.md",)

    @pytest.mark.parametrize(("answer", "expected_ready"), [("", False), ("回答済み", True)])
    def test_legacy_external_user_requires_answered_uwi(
        self,
        tmp_path: pathlib.Path,
        answer: str,
        expected_ready: bool,
    ) -> None:
        write_uwi(tmp_path, "answer.md", answer=answer)
        write_awi(
            tmp_path,
            "awi.md",
            legacy_dependency=("    kind: external-user\n    condition: 回答後\n    uwi_filename: answer.md"),
        )

        result = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert ("awi.md" in result.ready) is expected_ready
        assert ("awi.md" in result.blocked) is not expected_ready

    @pytest.mark.parametrize("state", ["inbox", "adopted"])
    def test_legacy_external_user_rejects_non_uwi_target(self, tmp_path: pathlib.Path, state: str) -> None:
        write_awi(tmp_path, "answer.md", state=state)
        write_awi(
            tmp_path,
            "awi.md",
            legacy_dependency=("    kind: external-user\n    condition: 回答後\n    uwi_filename: answer.md"),
        )

        result = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert result.invalid_dependencies == ("awi.md",)
        assert "awi.md" not in result.ready

    @pytest.mark.parametrize("terminal_state", ["adopted", "rejected"])
    def test_explicit_dependency_waits_for_answered_uwi_to_reach_terminal_state(
        self,
        tmp_path: pathlib.Path,
        terminal_state: str,
    ) -> None:
        write_uwi(tmp_path, "answer.md", answer="回答済み")
        write_awi(tmp_path, "awi.md", depends_on=("answer.md",))

        active = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert active.ready == ("answer.md",)
        assert active.blocked == ("awi.md",)

        answer = tmp_path / "2026/10/answer.md"
        answer.write_text(
            answer.read_text(encoding="utf-8").replace("state: inbox", f"state: {terminal_state}"), encoding="utf-8"
        )

        terminal = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert terminal.ready == ("awi.md",)
        assert not terminal.blocked

    def test_explicit_dependency_blocks_again_when_terminal_target_is_retried(self, tmp_path: pathlib.Path) -> None:
        """終了依存先をprocessingへ戻した再試行では依存元を再びblockedにする。"""
        write_uwi(tmp_path, "answer.md", answer="回答済み")
        write_awi(tmp_path, "awi.md", depends_on=("answer.md",))
        answer = tmp_path / "2026/10/answer.md"
        answer.write_text(answer.read_text(encoding="utf-8").replace("state: inbox", "state: adopted"), encoding="utf-8")
        assert "awi.md" in _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo").ready

        answer.write_text(answer.read_text(encoding="utf-8").replace("state: adopted", "state: processing"), encoding="utf-8")

        retried = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert retried.ready == ("answer.md",)
        assert retried.blocked == ("awi.md",)

    def test_explicit_dependency_ignores_legacy_external_user_target(self, tmp_path: pathlib.Path) -> None:
        write_awi(tmp_path, "done.md", state="adopted")
        write_awi(tmp_path, "not-uwi.md")
        write_awi(
            tmp_path,
            "awi.md",
            depends_on=("done.md",),
            legacy_dependency=("    kind: external-user\n    condition: 回答後\n    uwi_filename: not-uwi.md"),
        )

        result = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert not result.invalid_dependencies
        assert "awi.md" in result.ready

    def test_malformed_explicit_dependency_is_invalid_even_with_valid_legacy_value(self, tmp_path: pathlib.Path) -> None:
        path = write_awi(
            tmp_path,
            "awi.md",
            legacy_dependency=("    kind: external-user\n    condition: 回答後\n    uwi_filename: answer.md"),
        )
        path.write_text(
            path.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ndepends_on: answer.md\n"),
            encoding="utf-8",
        )

        result = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert result.invalid_dependencies == ("awi.md",)
        assert not result.ready

    @pytest.mark.parametrize(
        "legacy_dependency",
        [
            "    kind: entries\n    filenames: []",
            "    kind: external-user\n    uwi_filename: answer.md",
            "    kind: external-repo-entry\n    filenames: []\n    target_repo: github.com/example/other",
            "    kind: external-repo-entry\n    filenames: [other.md]\n    target_repo: invalid",
        ],
    )
    def test_invalid_legacy_schema_is_actionable_for_repair(
        self,
        tmp_path: pathlib.Path,
        legacy_dependency: str,
    ) -> None:
        """旧schemaの必須値欠落を依存なしや恒久待機へ変換しない。"""
        write_awi(tmp_path, "awi.md", legacy_dependency=legacy_dependency)

        result = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert result.invalid_dependencies == ("awi.md",)
        assert result.actionable_count == 1
        assert not result.ready

    def test_cross_repo_cycle_is_actionable_for_each_target_repo(self, tmp_path: pathlib.Path) -> None:
        """対象repoをまたぐ明示依存の循環も修復対象として検出する。"""
        write_awi(tmp_path, "first.md", depends_on=("second.md",), target_repo="github.com/example/first")
        write_awi(tmp_path, "second.md", depends_on=("first.md",), target_repo="github.com/example/second")

        first = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/first")
        second = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/second")

        assert first.cyclic_dependencies == ("first.md",)
        assert second.cyclic_dependencies == ("second.md",)
        assert first.actionable_count == second.actionable_count == 1

    def test_readiness_reads_each_fixed_entry_once(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        active_path = write_awi(tmp_path, "awi.md", depends_on=("done.md",))
        referenced = write_awi(tmp_path, "done.md", state="adopted")
        unreferenced = write_awi(tmp_path, "unused.md", state="rejected")
        original_read_text = pathlib.Path.read_text
        reads: list[pathlib.Path] = []

        def read_text(path: pathlib.Path, *args: Any, **kwargs: Any) -> str:
            reads.append(path)
            return original_read_text(path, *args, **kwargs)

        monkeypatch.setattr(pathlib.Path, "read_text", read_text)

        result = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/repo")

        assert result.ready == ("awi.md",)
        assert reads.count(active_path) == 1
        assert reads.count(referenced) == 1
        assert reads.count(unreferenced) == 1


@pytest.fixture(name="readiness_with_dependencies")
def _readiness_with_dependencies(tmp_path: pathlib.Path) -> pathlib.Path:
    write_awi(tmp_path, "awi.md", depends_on=("done.md",), cooldown_until="2999-01-01T00:00:00+00:00")
    write_awi(tmp_path, "done.md", state="adopted")
    write_awi(tmp_path, "legacy.md", legacy_dependency="    kind: entries\n    filenames: [done.md]")
    write_uwi(tmp_path, "skill.md", source="run-skill", answer="回答済み")
    return tmp_path


@pytest.mark.parametrize("snapshot", [False, True])
def test_readiness_reuses_parsed_dependencies_and_terminal_metadata(
    readiness_with_dependencies: pathlib.Path, snapshot: bool
) -> None:
    """依存・冷却期限・sourceの判定まで各本文を1回だけ解析する。"""
    notes = readiness_with_dependencies
    with mock.patch.object(frontmatter, "parse_frontmatter", wraps=frontmatter.parse_frontmatter) as parser:
        acquired = tuple(_wi_entries.iter_entries(notes, ("inbox", "adopted"), None)) if snapshot else None
        _wi_readiness.calculate_readiness(
            notes, "github.com/example/repo", now=datetime.datetime(2026, 10, 18, tzinfo=datetime.UTC), snapshot=acquired
        )
        assert parser.call_count == 4


@pytest.mark.parametrize("snapshot", [False, True])
def test_readiness_preserves_dependencies_and_cooldown_with_or_without_snapshot(
    readiness_with_dependencies: pathlib.Path, snapshot: bool
) -> None:
    notes = readiness_with_dependencies
    acquired = tuple(_wi_entries.iter_entries(notes, ("inbox", "adopted"), None)) if snapshot else None
    result = _wi_readiness.calculate_readiness(
        notes, "github.com/example/repo", now=datetime.datetime(2026, 10, 18, tzinfo=datetime.UTC), snapshot=acquired
    )
    assert result.ready == ("legacy.md", "skill.md")
    assert result.cooldown_pending == ("awi.md",)
    assert result.blocked == ("awi.md",)


def test_readiness_refreshes_changed_body_within_operation(tmp_path: pathlib.Path) -> None:
    path = write_awi(tmp_path, "awi.md")
    original = path.read_text(encoding="utf-8")
    texts = entry_text.EntryTexts()
    assert _wi_readiness.calculate_readiness(tmp_path, None, texts=texts).ready == ("awi.md",)
    path.write_text(original.replace("type: awi\n", "type: awi\ndepends_on: [absent.md]\n"), encoding="utf-8")
    changed = _wi_readiness.calculate_readiness(tmp_path, None, texts=texts)
    assert changed.missing_dependencies == ("awi.md",)
    assert not changed.ready


@pytest.mark.parametrize(
    "text", ["\ufeff---\nstate: inbox\ntype: unexpected\n---\n本文\n", "---\nstate: inbox\ntype: [awi, uwi]\n---\n本文\n"]
)
def test_readiness_preserves_invalid_type_diagnostic(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    path = tmp_path / "2026" / "10" / "invalid.md"
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    with pytest.raises(SystemExit) as failure:
        _wi_readiness.calculate_readiness(tmp_path, None)
    assert failure.value.code == 2
    diagnostic = capsys.readouterr().err
    assert "frontmatterのtypeが不正または欠落" in diagnostic
    assert str(path) in diagnostic


class TestUpstreamCrossRepoDependency:
    def test_cross_repo_dependency_blocks_until_terminal(self, tmp_path: pathlib.Path) -> None:
        write_awi(tmp_path, "downstream.md", depends_on=("upstream.md",), target_repo="github.com/example/downstream")
        write_awi(tmp_path, "upstream.md", target_repo="github.com/example/upstream")
        readiness = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/downstream")
        assert not readiness.ready
        assert readiness.blocked == ("downstream.md",)
        assert not readiness.missing_dependencies

        upstream = tmp_path / "2026/10/upstream.md"
        upstream.write_text(upstream.read_text(encoding="utf-8").replace("state: inbox", "state: adopted"), encoding="utf-8")
        readiness = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/downstream")
        assert readiness.ready == ("downstream.md",)
        assert not readiness.blocked

    def test_unreferenced_terminal_entry_in_other_repo_does_not_release_wait(self, tmp_path: pathlib.Path) -> None:
        """別リポジトリの未参照項目の終了は、指定した依存先の待機へ作用しない。"""
        write_awi(tmp_path, "downstream.md", depends_on=("upstream.md",), target_repo="github.com/example/downstream")
        write_awi(tmp_path, "upstream.md", target_repo="github.com/example/downstream")
        write_awi(tmp_path, "other.md", state="adopted", target_repo="github.com/example/other")

        readiness = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/downstream")

        assert readiness.ready == ("upstream.md",)
        assert readiness.blocked == ("downstream.md",)
        assert not readiness.missing_dependencies

    def test_unreferenced_active_entry_in_other_repo_does_not_block_resolved_dependency(self, tmp_path: pathlib.Path) -> None:
        write_awi(tmp_path, "downstream.md", depends_on=("upstream.md",), target_repo="github.com/example/downstream")
        write_awi(tmp_path, "upstream.md", state="adopted", target_repo="github.com/example/downstream")
        write_awi(tmp_path, "other.md", target_repo="github.com/example/other")

        readiness = _wi_readiness.calculate_readiness(tmp_path, "github.com/example/downstream")

        assert readiness.ready == ("downstream.md",)
        assert not readiness.blocked


def _with_frontmatter(path: pathlib.Path, line: str, *, marker: str = "type: awi\n") -> None:
    path.write_text(path.read_text(encoding="utf-8").replace(marker, f"{marker}{line}\n", 1), encoding="utf-8")
