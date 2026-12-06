"""レーン担当が相の区切りの報告を保存する`atk lane report`と、統括が報告を読み直す関数。  pyfltr: allow-comment

報告は所有登録（`atk lane create`の`record_path`）と同じディレクトリの`reports/`へ1件1ファイルで置く。
CLIは形とGitの事実（`head`がレーンのbranchの先端であること、`integrated_head`を統合先branchが含むこと）を確かめてから保存し、
読み直す側は同じ事実を`facts`で確かめ直す。完了の根拠は、この報告とGitの事実だけである。
統合先が進んでいると`atk lane integrate`は承認HEADへ統合先を自動mergeし、その組を所有登録の`follow_merges`へ書く。
`facts`は承認HEADからその記録だけをたどって`head`と一致するかを`merged_from`で確かめる。
"""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
import time
from typing import Annotated, Any, Literal

import pydantic

from agent_toolkit._atk import outcome
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._git import command as git_command

REPORTS = "reports"
_REQUIRED = {
    "integration_ready": ("review", "verification"),
    "integrated": ("integrated_head",),
    "blocked": ("blocker",),
}


GitOid = Annotated[str, pydantic.Field(pattern=r"^[0-9a-f]{40}([0-9a-f]{24})?$")]
Summary = Annotated[str, pydantic.Field(min_length=1, max_length=800)]
Text = Annotated[str, pydantic.Field(min_length=1, max_length=2000)]


class _Strict(pydantic.BaseModel):
    # 型の変換を許すと`true`が`1`、`"1"`が`1`になり、誤った報告を別の意味で保存する。  # pyfltr: allow-comment
    model_config = pydantic.ConfigDict(extra="forbid", frozen=True, strict=True)


class ReviewEvidence(_Strict):
    verdict: Literal["pass", "fail"]
    record: str
    head: GitOid


class VerificationEvidence(_Strict):
    commands: list[list[str]]
    passed: bool
    record: str


class Blocker(_Strict):
    kind: Literal["conflict", "environment", "question", "other"]
    detail: Text


class LaneReport(_Strict):
    lane_id: str
    phase: Literal["plan_ready", "integration_ready", "integrated", "blocked"]
    head: GitOid
    summary: Summary
    plan_files: tuple[str, ...] = ()
    review: ReviewEvidence | None = None
    verification: VerificationEvidence | None = None
    integrated_head: GitOid | None = None
    blocker: Blocker | None = None


class ReportFacts(_Strict):
    head_is_tip: bool
    integrated_contained: bool = False
    merged_from: GitOid | None = pydantic.Field(
        default=None,
        description="headが、承認HEADから`atk lane integrate`の自動merge（所有登録のfollow_merges）だけで届いた時の承認HEAD",
    )


def validation_problems(error: pydantic.ValidationError) -> tuple[str, ...]:
    lines = []
    for item in error.errors(include_url=False):
        location = ".".join(str(part) for part in item["loc"]) or "(全体)"
        message = item["msg"].removeprefix("Value error, ")
        received = json.dumps(item.get("input"), ensure_ascii=False, default=str)
        if len(received) > 120:
            received = received[:120] + "…"
        lines.append(f"{location}: {message}（受け取った値: {received}）")
    return tuple(lines)


def reports_directory(record_path: pathlib.Path) -> pathlib.Path:
    return record_path.parent / REPORTS


def read_record(record_path: pathlib.Path) -> dict[str, Any]:
    record = json.loads(record_path.read_text(encoding="utf-8"))
    missing = [key for key in ("lane", "repo", "branch", "base_branch") if not isinstance(record.get(key), str)]
    if missing:
        raise ValueError(f"所有登録に{'、'.join(missing)}が無い: {record_path}")
    return record


def _git(repo: str, *argv: str) -> subprocess.CompletedProcess[str]:
    return git_command.run(list(argv), repo, capture_output=True, text=True)


def facts(record: dict[str, Any], report: LaneReport, approved_head: str | None = None) -> ReportFacts:
    tip = _git(record["repo"], "rev-parse", "--verify", "--quiet", f"refs/heads/{record['branch']}^{{commit}}")
    contained = report.integrated_head is not None and (
        _git(
            record["repo"], "merge-base", "--is-ancestor", report.integrated_head, f"refs/heads/{record['base_branch']}"
        ).returncode
        == 0
    )
    return ReportFacts(
        head_is_tip=tip.returncode == 0 and tip.stdout.strip() == report.head,
        integrated_contained=contained,
        merged_from=_merged_from(record, approved_head, report.head),
    )


def _merged_from(record: dict[str, Any], approved_head: str | None, head: str) -> str | None:
    """承認HEADから`atk lane integrate`の自動mergeの記録だけで`head`へ届けば承認HEADを返す。  pyfltr: allow-comment"""
    current = approved_head
    for merge in record.get("follow_merges", ()):
        if current is not None and merge.get("head") == current:
            current = merge.get("merge")
    return approved_head if current == head and current != approved_head else None


def problems(record: dict[str, Any], report: LaneReport, observed: ReportFacts) -> list[str]:
    found = [
        f"{name}が無い（phaseが{report.phase}の時は必須）"
        for name in _REQUIRED.get(report.phase, ())
        if getattr(report, name) is None
    ]
    if report.lane_id != record["lane"]:
        found.append(f"lane_idが所有登録のレーン（{record['lane']}）と異なる: {report.lane_id}")
    if not observed.head_is_tip:
        found.append(f"headがレーンのbranch（{record['branch']}）の先端と異なる: {report.head}")
    if report.phase == "integrated" and report.integrated_head is not None and not observed.integrated_contained:
        found.append(f"統合先branch（{record['base_branch']}）がintegrated_headを含まない: {report.integrated_head}")
    integration = record.get("integration")
    if report.phase == "integrated" and not (isinstance(integration, dict) and integration.get("phase") == "finalized"):
        # WIの採否と選定の統合状態は`atk lane integrate`が書く。Gitの統合だけではレーンを回収できない。  # pyfltr: allow-comment
        found.append("所有登録の統合が完了していない（`atk lane integrate`で統合とWIの採否を済ませてから報告する）")
    return found


def save(record_path: pathlib.Path, report: LaneReport) -> pathlib.Path:
    directory = reports_directory(record_path)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{report.lane_id}-{time.time_ns()}-{report.phase}.json"
    atomic_write(path, report.model_dump_json(indent=2))
    return path


def prune(directory: pathlib.Path, now: float, *, keep_seconds: float = 30 * 86400) -> None:
    """読み終えた報告を保持期間（処置・報告と同じ30日）の後に消す。  pyfltr: allow-comment"""
    for path in directory.glob("*.json") if directory.is_dir() else ():
        try:
            if now - path.stat().st_mtime > keep_seconds:
                path.unlink()
        except OSError:
            continue


def build_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--record", type=pathlib.Path, required=True, help="atk lane createが返した所有登録の絶対パス。")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", metavar="PATH", help="報告のJSONを書いたUTF-8のファイル。`-`は標準入力から読む。")
    source.add_argument("--schema", action="store_true", help="報告のJSON Schemaを表示する。")


def dispatch(args: argparse.Namespace) -> int:
    if args.schema:
        print(json.dumps(LaneReport.model_json_schema(), ensure_ascii=False))
        return 0
    resubmit = "誤りを直した報告を同じコマンドで出し直す。形は`atk lane report --record <所有登録> --schema`で確かめる"
    try:
        record = read_record(args.record)
        text = sys.stdin.read() if args.file == "-" else pathlib.Path(args.file).read_text(encoding="utf-8")
    except (OSError, ValueError) as error:
        outcome.report_failure(
            f"所有登録か報告のファイルを読めない: {error}", next_action="--recordと--fileへ実在する絶対パスを指定する"
        )
        return 2
    try:
        report = LaneReport.model_validate_json(text)
    except pydantic.ValidationError as error:
        outcome.report_failure(
            "\n".join(("報告の形が誤り", *(f"- {line}" for line in validation_problems(error)))), next_action=resubmit
        )
        return 1
    found = problems(record, report, facts(record, report))
    if found:
        outcome.report_failure(
            "\n".join(("報告をGitの事実と照合できない", *(f"- {line}" for line in found))), next_action=resubmit
        )
        return 1
    path = save(args.record, report)
    print(json.dumps({"lane_id": report.lane_id, "phase": report.phase, "report": str(path)}, ensure_ascii=False))
    return 0
