"""後続が利用する先行の公開済み部分と、観測だけに必要な依存を照合する。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
import re

import pydantic

from agent_toolkit._atk import lane_records, lane_report
from agent_toolkit._atk.wi import observation_record
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._plan import locations


class Change(pydantic.BaseModel, extra="forbid", strict=True, str_strip_whitespace=True):
    commit: lane_report.GitOid
    path: lane_report.Text
    line: lane_report.Text


class PublishedPart(pydantic.BaseModel, extra="forbid", strict=True, str_strip_whitespace=True):
    base: lane_report.GitOid
    candidate: lane_report.GitOid
    consumer: lane_report.Text
    prior: lane_report.Text
    consumer_source: lane_report.Text
    prior_source: lane_report.Text
    plan: lane_report.Text
    integrated: lane_report.GitOid
    uses: lane_report.Text
    provided: lane_report.Text
    remaining: lane_report.Text
    reason: lane_report.Text
    observation_only: list[lane_report.Text]
    changes: list[Change] = pydantic.Field(min_length=1)

    def check_history(self, work: pathlib.Path, recorded: str) -> None:
        git = lane_records.git
        parents = git(work, "show", "-s", "--format=%P", self.integrated).split()
        if (
            len(parents) < 2
            or not lane_records.is_ancestor(work, self.integrated, self.base)
            or not any(not item.path.endswith((".md", ".md.tmpl")) for item in self.changes)
            or recorded not in {item.commit for item in self.changes}
        ):
            raise ValueError(f"先行の統合・再開記録と公開済み部分が一致しない: {self.prior}")
        for item in self.changes:
            oid = item.commit
            if (
                self.prior not in git(work, "show", "-s", "--format=%(trailers:key=WI,valueonly)", oid).splitlines()
                or not lane_records.is_ancestor(work, oid, self.integrated)
                or lane_records.is_ancestor(work, oid, parents[0])
            ):
                raise ValueError(f"先行の実装を統合した履歴と一致しない: {self.prior} {oid}")
            patch = git(work, "diff", "--no-ext-diff", "-U0", f"{oid}^", oid, "--", f":(literal){item.path}")
            if not any(
                line.startswith("+") and line[1:].strip() == item.line
                for line in patch.splitlines()
                if not line.startswith("+++ ")
            ):
                raise ValueError(f"先行の変更行がない: {oid} {item.path}")
            for ref in (self.integrated, self.base, self.candidate):
                if not any(line.strip() == item.line for line in git(work, "show", f"{ref}:{item.path}").splitlines()):
                    raise ValueError(f"利用する実装が残っていない: {ref} {item.path}")

    def check_plan(self, notes: pathlib.Path, revision: str, source: str, lines: list[str]) -> str:
        path = pathlib.Path(self.plan.partition(":")[2])
        names = [line.removeprefix("- 計画: ").strip() for line in lines if line.startswith("- 計画: ")]
        metadata = parse_frontmatter(source)
        if (
            names != [path.name]
            or not path.resolve().is_relative_to(locations.new_plans_root(notes).resolve())
            or lane_records.git(notes, "show", f"{revision}:{path.relative_to(notes).as_posix()}") != source.strip()
            or not metadata
            or not isinstance(metadata[0].get("related_wis"), list)
            or self.prior not in metadata[0]["related_wis"]
        ):
            raise ValueError(f"再開記録と保存計画が一致しない: {self.prior}")
        if metadata[0].get("launch_route") == "process-wi のレーン":
            match = re.search(r"レーン([0-9]{8}-[0-9]{6}-[0-9]{3})", path.stem)
            if match:
                return f"lane-{match[1]}"
        route = re.fullmatch(r"process-wi (lane-[0-9]{8}-[0-9]{6}-[0-9]{3})", metadata[0].get("launch_route", ""))
        if not route:
            raise ValueError(f"保存計画から先行のレーンを特定できない: {path}")
        return route[1]

    def check_conditions(self, consumer: str, prior: str) -> list[str]:
        lines = observation_record.latest_lines(prior) or []
        if (
            self.uses not in consumer
            or self.provided not in prior
            or not any(self.remaining in line for line in lines if line.startswith("- 残る条件: "))
            or self.provided == self.remaining
            or len(set(self.observation_only)) != len(self.observation_only)
        ):
            raise ValueError(f"公開済み部分と残る観測の対応が不明: {self.consumer} → {self.prior}")
        return lines
