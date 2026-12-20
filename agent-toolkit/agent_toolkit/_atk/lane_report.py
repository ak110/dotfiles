"""レーン担当が相の区切りの報告を保存する`atk lane report`と、オーケストレーターが報告を読み直す関数。  pyfltr: allow-comment

報告は所有登録（`atk lane create`の`record_path`）と同じディレクトリの`reports/`へ1件1ファイルで置く。
CLIは形とGitの事実（`head`がレーンのbranchの先端であること、`integrated_head`を統合先branchが含むこと）を確かめてから保存する。
完了の根拠は、この報告とGitの事実だけである。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import subprocess
import sys
import time
import types
import typing
from collections.abc import Callable, Mapping
from typing import Annotated, Any, Literal

import pydantic

from agent_toolkit._atk import outcome
from agent_toolkit._atk.wi import layout
from agent_toolkit._common import private_notes
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command

REPORTS = "reports"
_PHASES = Literal["plan_ready", "integration_ready", "integrated", "blocked"]
_PHASE_REQUIRED: dict[str, tuple[str, ...]] = {
    "plan_ready": ("merge",),
    "integration_ready": ("verification", "merge"),
    "integrated": ("integrated_head", "outcome"),
    "blocked": ("blocker",),
}
"""phaseごとの必須欄。報告の検査と`--schema`の条件付きの必須の両方がこの表を使う。  pyfltr: allow-comment"""
_PHASE_REQUIRED_WHEN_MERGE: dict[str, tuple[str, ...]] = {"integration_ready": ("review",)}
"""キーは常に必須で、値は`merge: true`の時だけ必須とする欄。  pyfltr: allow-comment

マージなしで実行レビューが無ければ`null`を明示し、省略と区別する。
自己照合や直接観測の根拠は`verification`の記録に置き、`review.verdict: pass`で代用させない。
報告の検査と`--schema`の両方がこの表を使う。
pyfltr: allow-comment
"""
_PHASE_NON_EMPTY: dict[str, tuple[str, ...]] = {"plan_ready": ("wis",)}
"""phaseごとに空の配列を受け付けない欄。  pyfltr: allow-comment"""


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
    record: Annotated[
        str,
        pydantic.Field(
            description="検証の記録の絶対パス。マージなしで実行レビューが無い時の自己照合や直接観測の根拠もここへ置く。"
        ),
    ]


class Blocker(_Strict):
    kind: Literal["conflict", "environment", "question", "other", "context_handoff", "external_wait"]
    detail: Text


class UwiDraft(_Strict):
    draft: str
    uwi: str | None


class DeferredAdopt(_Strict):
    awi: str
    commit: str


class IntegrationOutcome(_Strict):
    plans: tuple[str, ...]
    adopted: tuple[str, ...]
    rejected: tuple[str, ...]
    deferred: tuple[DeferredAdopt, ...]
    agent_docs: tuple[str, ...]
    agent_docs_total: Annotated[
        tuple[str, ...],
        pydantic.Field(
            description=(
                "今回分（agent_docs）と前回までの累積の重複の無い和集合。"
                "省略時は同じレーンの既存のintegrated報告からCLIが自動補完して保存する。"
                "明示時にagent_docsの全ての要素を含まなければ拒否する。"
            ),
        ),
    ] = ()


def _phase_schema(schema: dict[str, Any]) -> None:
    schema["allOf"] = [
        {
            "if": {"properties": {"phase": {"const": phase}}, "required": ["phase"]},
            "then": {
                "required": [
                    *_PHASE_REQUIRED.get(phase, ()),
                    *_PHASE_REQUIRED_WHEN_MERGE.get(phase, ()),
                    *_PHASE_NON_EMPTY.get(phase, ()),
                ],
                "properties": {name: {"minItems": 1} for name in _PHASE_NON_EMPTY.get(phase, ())},
            },
        }
        for phase in typing.get_args(_PHASES)
    ] + [
        {
            "if": {
                "properties": {"phase": {"const": phase}, "merge": {"const": True}},
                "required": ["phase", "merge"],
            },
            "then": {"properties": {name: {"not": {"type": "null"}} for name in names}},
        }
        for phase, names in _PHASE_REQUIRED_WHEN_MERGE.items()
    ]


class LaneReport(_Strict):
    model_config = pydantic.ConfigDict(extra="forbid", frozen=True, strict=True, json_schema_extra=_phase_schema)

    lane_id: str
    phase: _PHASES
    head: Annotated[
        GitOid,
        pydantic.Field(
            description=(
                "報告時点のレーンのbranchの先端の完全OID。integratedでも`atk lane integrate --reviewed-head`に渡した"
                "承認HEADではなく、統合後のレーンのbranchの先端を入れる"
                "（`git rev-parse HEAD`をレーンの作業ツリーで実行した値）。"
            )
        ),
    ]
    review_digest: str | None = pydantic.Field(default=None, description="保存時にCLIが設定する。入力値は使用しない。")
    summary: Summary
    plan_files: tuple[str, ...] = ()
    review: Annotated[
        ReviewEvidence | None,
        pydantic.Field(
            description=(
                "実行レビューの証拠。integration_readyでmergeがtrueの時は必須。"
                "マージなしで実行レビューが無い時はキーを省かずにnullを入れ、自己照合をverdict: passで代用しない。"
            )
        ),
    ] = None
    verification: VerificationEvidence | None = None
    integrated_head: GitOid | None = None
    blocker: Blocker | None = None
    merge: bool | None = None
    wis: tuple[str, ...] = ()
    uwi_drafts: tuple[UwiDraft, ...] = ()
    outcome: IntegrationOutcome | None = None


class ReportFacts(_Strict):
    head_is_tip: bool
    integrated_contained: bool = False
    detached_head: str | None = None
    """レーンの作業ツリーがbranchを外れている（detached HEAD）時の、その作業ツリーのHEAD。  pyfltr: allow-comment"""


def _unwrap(annotation: Any, metadata: tuple[Any, ...]) -> tuple[Any, tuple[Any, ...]]:
    while True:
        if typing.get_origin(annotation) is Annotated:
            annotation, *extra = typing.get_args(annotation)
            metadata = (*metadata, *extra)
            continue
        if typing.get_origin(annotation) in {typing.Union, types.UnionType}:
            options = [option for option in typing.get_args(annotation) if option is not type(None)]
            if len(options) == 1:
                annotation = options[0]
                continue
        return annotation, metadata


def _constraints(metadata: tuple[Any, ...]) -> list[Any]:
    found = []
    for item in metadata:
        found.append(item)
        found.extend(getattr(item, "metadata", ()))
    return found


def _shape(annotation: Any, metadata: tuple[Any, ...] = (), depth: int = 0) -> str:
    """型注釈から欄が求める形の説明を作る。モデルの変更に追随するよう、欄ごとの説明を手書きしない。  pyfltr: allow-comment"""
    annotation, metadata = _unwrap(annotation, metadata)
    constraints = _constraints(metadata)
    if any(getattr(item, "pattern", None) for item in constraints):
        return "完全なcommit OID（40桁の16進の文字列）"
    origin = typing.get_origin(annotation)
    if origin is Literal:
        return "次のいずれかの文字列: " + "・".join(map(str, typing.get_args(annotation)))
    if origin in {tuple, list}:
        return f"{_shape(typing.get_args(annotation)[0], (), depth + 1)}の配列（例: []）"
    if isinstance(annotation, type) and issubclass(annotation, pydantic.BaseModel):
        if depth > 2:
            return "オブジェクト"
        fields = "、".join(
            f"{name}: {_shape(field.annotation, tuple(field.metadata), depth + 1)}"
            for name, field in annotation.model_fields.items()
        )
        return f"オブジェクト（{fields}）"
    limit = next((item.max_length for item in constraints if getattr(item, "max_length", None)), None)
    names = {str: "文字列", bool: "真偽値（trueかfalse）", int: "整数"}
    text = names.get(annotation, getattr(annotation, "__name__", str(annotation)))
    return text + (f"（{limit}文字以内）" if limit else "")


def expected_shape(location: tuple[str | int, ...]) -> str | None:
    """報告の中の位置（pydanticの誤りの位置）の欄が求める形を返す。モデルにない位置は`None`を返す。  pyfltr: allow-comment"""
    if not location:
        return None
    annotation: Any = LaneReport
    metadata: tuple[Any, ...] = ()
    for part in location:
        annotation, metadata = _unwrap(annotation, metadata)
        if isinstance(part, int) and typing.get_origin(annotation) in {tuple, list}:
            annotation, metadata = typing.get_args(annotation)[0], ()
        elif (
            isinstance(part, str)
            and isinstance(annotation, type)
            and issubclass(annotation, pydantic.BaseModel)
            and part in annotation.model_fields
        ):
            field = annotation.model_fields[part]
            annotation, metadata = field.annotation, tuple(field.metadata)
        else:
            return None
    return _shape(annotation, metadata)


def validation_problems(error: pydantic.ValidationError) -> tuple[str, ...]:
    lines = []
    for item in error.errors(include_url=False):
        location = ".".join(str(part) for part in item["loc"]) or "(全体)"
        message = item["msg"].removeprefix("Value error, ")
        received = json.dumps(item.get("input"), ensure_ascii=False, default=str)
        if len(received) > 120:
            received = received[:120] + "…"
        shape = expected_shape(tuple(item["loc"]))
        lines.append(f"{location}: {message}（受け取った値: {received}）" + (f"。求める形: {shape}" if shape else ""))
    return tuple(lines)


def reports_directory(record_path: pathlib.Path) -> pathlib.Path:
    return record_path.parent / REPORTS


def parse_report_name(path: pathlib.Path) -> tuple[str, int, str] | None:
    parts = path.stem.rsplit("-", 2)
    if path.suffix != ".json" or len(parts) != 3 or not parts[1].isdigit():
        return None
    return parts[0], int(parts[1]), parts[2]


class ReportRecord(typing.TypedDict):
    lane: str
    repo: str
    branch: str
    base_branch: str
    integration: typing.NotRequired[object]
    worktree: typing.NotRequired[object]
    wis: typing.NotRequired[list[str]]


def integration_groups(
    *directories: pathlib.Path, include: Callable[[ReportRecord, pathlib.Path], bool] | None = None
) -> list[tuple[str, str, list[str]]]:
    """最新の有効な報告がマージありの統合準備であるレーンを、取り込み先と準備順でまとめる。pyfltr: allow-comment"""
    latest: dict[str, tuple[int, str, pathlib.Path]] = {}
    for directory in directories:
        for path in (directory / REPORTS).glob("*.json"):
            if (parsed := parse_report_name(path)) is None:
                continue
            lane, stamp, phase = parsed
            if lane not in latest or stamp > latest[lane][0]:
                latest[lane] = (stamp, phase, path)
    groups: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for lane, (stamp, phase, path) in latest.items():
        if phase != "integration_ready":
            continue
        try:
            record = read_record(path.parent.parent / f"{lane}.json")
            report = read_report(path)
            if record["lane"] != lane or report.lane_id != lane or report.phase != phase or report.merge is not True:
                continue
            if not _waiting_after_integration(record, report) or include is not None and not include(record, path):
                continue
        except OSError, ValueError:
            continue
        groups.setdefault((record["repo"], record["base_branch"]), []).append((stamp, lane))
    return [
        (repo, branch, [lane for _, lane in sorted(members)])
        for (repo, branch), members in sorted(groups.items())
        if len(members) >= 2
    ]


def _waiting_after_integration(record: ReportRecord, report: LaneReport) -> bool:
    state = record.get("integration")
    if not isinstance(state, dict) or state.get("phase") != "finalized":
        return True
    previous = state.get("integrated_head")
    if not isinstance(previous, str) or re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", previous) is None:
        return False
    if report.head in {previous, state.get("new_head"), state.get("old_head")}:
        return False
    return (
        _git(record["repo"], "merge-base", "--is-ancestor", report.head, previous).returncode == 1
        and _git(record["repo"], "merge-base", "--is-ancestor", report.head, f"refs/heads/{record['base_branch']}").returncode
        == 1
        and facts(record, report).head_is_tip
    )


def read_record(record_path: pathlib.Path) -> ReportRecord:
    record: ReportRecord = json.loads(record_path.read_text(encoding="utf-8"))
    if not isinstance(record, dict):
        raise ValueError(Check.MISTAKE.explain(f"所有登録がJSONオブジェクトではない: {record_path}"))
    missing = [key for key in ("lane", "repo", "branch", "base_branch") if not isinstance(record.get(key), str)]
    if missing:
        raise ValueError(Check.MISTAKE.explain(f"所有登録に{'、'.join(missing)}が無い: {record_path}"))
    return record


def _git(repo: str, *argv: str) -> subprocess.CompletedProcess[str]:
    return git_command.run(list(argv), repo, capture_output=True, text=True)


def facts(record: ReportRecord, report: LaneReport) -> ReportFacts:
    tip = _git(record["repo"], "rev-parse", "--verify", "--quiet", f"refs/heads/{record['branch']}^{{commit}}")
    contained = report.integrated_head is not None and (
        _git(
            record["repo"], "merge-base", "--is-ancestor", report.integrated_head, f"refs/heads/{record['base_branch']}"
        ).returncode
        == 0
    )
    detached = None
    if isinstance(worktree := record.get("worktree"), str) and _git(worktree, "symbolic-ref", "-q", "HEAD").returncode == 1:
        current = _git(worktree, "rev-parse", "--verify", "--quiet", "HEAD")
        detached = current.stdout.strip() if current.returncode == 0 else None
    return ReportFacts(
        head_is_tip=tip.returncode == 0 and tip.stdout.strip() == report.head,
        integrated_contained=contained,
        detached_head=detached,
    )


def problems(
    record: ReportRecord, report: LaneReport, observed: ReportFacts, *, force: bool = False
) -> tuple[list[str], list[str]]:
    found: list[str] = []
    warnings: list[str] = []
    if report.lane_id != record["lane"]:
        found.append(f"lane_idが所有登録のレーン（{record['lane']}）と異なる: {report.lane_id}")
    if not observed.head_is_tip:
        if force and report.phase == "integrated" and observed.integrated_contained:
            warnings.append(f"headがレーンのbranch（{record['branch']}）の先端と異なるが--forceにより受理した: {report.head}")
        else:
            found.append(f"headがレーンのbranch（{record['branch']}）の先端と異なる: {report.head}")
            if observed.detached_head == report.head:
                worktree = record["worktree"]
                found.append(
                    f"レーンの作業ツリー（{worktree}）がbranchを外れたdetached HEADで、headのcommitがbranchに載っていない。"
                    f"`git -C {worktree} checkout {record['branch']}`と"
                    f"`git -C {worktree} merge --ff-only {report.head}`でbranchへ戻してから報告し直す"
                    "（fast-forwardできなければ、外れた後のcommitをbranchへ取り込む）"
                )
    if report.phase == "integrated" and report.integrated_head is not None and not observed.integrated_contained:
        found.append(f"統合先branch（{record['base_branch']}）がintegrated_headを含まない: {report.integrated_head}")
    integration = record.get("integration")
    if report.phase == "integrated" and not (isinstance(integration, dict) and integration.get("phase") == "finalized"):
        if force and observed.integrated_contained:
            warnings.append(
                "所有登録の統合がfinalizedではないが、"
                "統合先branchがintegrated_headを含むため--forceにより受理し所有登録をfinalizedへ整合させた"
            )
        else:
            # WIの採否と選定の統合状態は`atk lane integrate`が書く。  # pyfltr: allow-comment
            found.append(
                "所有登録の統合が完了していない（`atk lane integrate`で統合とWIの採否を済ませてから報告する。"
                "コマンドの不具合で手動統合した場合は`--force`を付ける）"
            )
    return found, warnings


_REVIEW_NEXT_ACTION = (
    "。根拠: agent-toolkit:process-wi/SKILL.md「統合の許可（オーケストレーター）」（マージありは実行レビューの合格を要し、"
    "自己照合では代えない）。次の操作: agent-toolkit:exec-reviewで実行レビューを起動し、合格の証拠をreviewへ入れて"
    "同じコマンドで報告し直す。マージせずに最終化する報告ならmergeをfalseにする"
)
"""マージありの統合準備で実行レビューの証拠が欠けた時に、拒否の行へ足す根拠と次の操作。  pyfltr: allow-comment"""


def required_problems(phase: str, values: Mapping[str, Any]) -> list[str]:
    """phaseごとの必須欄の欠落を、欄が求める形とともに返す。形の検査に失敗した報告の生のJSONにも使う。  pyfltr: allow-comment"""
    found = []
    for name in _PHASE_REQUIRED.get(phase, ()):
        if values.get(name) is None:
            line = f"{name}が無い（phaseが{phase}の時は必須）。求める形: {expected_shape((name,))}"
            if name == "outcome":
                empty = {field: [] for field in IntegrationOutcome.model_fields}
                line += f"。WIを処理しない統合（CI修正など）では全ての欄を空の配列にする: {json.dumps(empty)}"
            found.append(line)
    for name in _PHASE_REQUIRED_WHEN_MERGE.get(phase, ()):
        if name not in values:
            line = (
                f"{name}が無い（phaseが{phase}の時は必須。マージなしで実行レビューが無い時は"
                f"nullを明示する）。求める形: {expected_shape((name,))}"
            )
            found.append(line + _REVIEW_NEXT_ACTION if values.get("merge") is True else line)
        elif values.get("merge") is True and values[name] is None:
            found.append(
                f"{name}がnull（phaseが{phase}でmergeがtrueの時は実行レビューの証拠が必須。"
                f"nullはマージなしで実行レビューが無い時だけ使う）。求める形: {expected_shape((name,))}" + _REVIEW_NEXT_ACTION
            )
    for name in _PHASE_NON_EMPTY.get(phase, ()):
        if not values.get(name):
            found.append(f"{name}が空（phaseが{phase}の時は計画が覆うAWIのファイル名を並べる）")
    return found


def field_problems(report: LaneReport) -> list[str]:
    # 省略と明示したnullを分けるため、報告が指定した欄だけを渡す。  pyfltr: allow-comment
    found = required_problems(report.phase, {name: getattr(report, name) for name in report.model_fields_set})
    if report.outcome is not None and not set(report.outcome.agent_docs) <= set(report.outcome.agent_docs_total):
        found.append("outcome.agent_docs_totalがoutcome.agent_docsを含まない（累積は今回分と前回までの和集合）")
    return found


def read_report(path: pathlib.Path) -> LaneReport:
    return LaneReport.model_validate_json(path.read_text(encoding="utf-8"))


RETURN_LINE = "報告: "


def returned_report(lines: list[str], phase: str) -> LaneReport | None:
    paths = [line.removeprefix(RETURN_LINE).strip() for line in lines if line.startswith(RETURN_LINE)]
    if len(paths) != 1:
        return None
    path = pathlib.Path(paths[0])
    if not path.is_absolute() or path.parent.name != REPORTS:
        return None
    try:
        report = read_report(path)
    except OSError, ValueError:
        return None
    return report if report.phase == phase else None


def _previous_agent_docs_total(record_path: pathlib.Path, lane_id: str) -> set[str]:
    found: set[str] = set()
    directory = reports_directory(record_path)
    if not directory.is_dir():
        return found
    for path in directory.glob(f"{lane_id}-*-integrated.json"):
        parsed = parse_report_name(path)
        if parsed is None or parsed[0] != lane_id or parsed[2] != "integrated":
            continue
        try:
            previous = read_report(path)
        except OSError, ValueError:
            continue
        if previous.lane_id == lane_id and previous.outcome is not None:
            found.update(previous.outcome.agent_docs_total)
            found.update(previous.outcome.agent_docs)
    return found


def fill_agent_docs_total(record_path: pathlib.Path, report: LaneReport) -> LaneReport:
    if report.phase != "integrated" or report.outcome is None or "agent_docs_total" in report.outcome.model_fields_set:
        return report
    total = tuple(sorted(_previous_agent_docs_total(record_path, report.lane_id) | set(report.outcome.agent_docs)))
    return report.model_copy(update={"outcome": report.outcome.model_copy(update={"agent_docs_total": total})})


def review_digest(report: LaneReport) -> str | None:
    """再開で実行レビューをやり直さないため、依頼と成果を報告の時点で同定する。  pyfltr: allow-comment"""
    review = report.review
    verification = report.verification
    if (
        report.phase != "integration_ready"
        or not report.merge
        or not report.wis
        or not review
        or review.verdict != "pass"
        or review.head != report.head
        or not verification
        or not verification.passed
    ):
        return None
    digest = hashlib.sha256(report.model_dump_json(exclude={"review_digest"}).encode())
    try:
        lines = pathlib.Path(review.record).read_text(encoding="utf-8").splitlines()
        if lines[:3] != ["状態: completed", f"レビューHEAD: {report.head}", "未解決の指摘数: 0"]:
            return None
        notes = private_notes.default_private_notes()
        paths = [pathlib.Path(name) for name in (*report.plan_files, review.record, verification.record)]
        for name in report.wis:
            entry = layout.unique_dated_entry_path(notes, name)
            if entry is None:
                return None
            paths.append(entry)
        for path in paths:
            if not path.is_absolute() or not path.is_file() or not path.stat().st_size:
                return None
            with path.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
    except OSError, ValueError:
        return None
    return digest.hexdigest()


def reusable_review(path: pathlib.Path, record: Mapping[str, Any]) -> bool:
    """作業ツリーに差分があれば、同じcommitでもレビューを省かない。  pyfltr: allow-comment"""
    try:
        report = read_report(path)
        worktree = record.get("worktree")
        if (
            not isinstance(worktree, str)
            or report.lane_id != record["lane"]
            or not report.review_digest
            or report.review_digest != review_digest(report)
            or not set(report.wis) <= set(record.get("wis", []))
        ):
            return False
        status = _git(worktree, "status", "--porcelain=v2", "--branch", "--no-ahead-behind", "--untracked-files=normal")
        lines = status.stdout.splitlines()
        return (
            status.returncode == 0
            and f"# branch.oid {report.head}" in lines
            and f"# branch.head {record.get('branch')}" in lines
            and all(line.startswith("# ") for line in lines)
        )
    except OSError, ValueError:
        return False


def save(record_path: pathlib.Path, report: LaneReport) -> pathlib.Path:
    directory = reports_directory(record_path)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{report.lane_id}-{time.time_ns()}-{report.phase}.json"
    report = report.model_copy(update={"review_digest": review_digest(report)})
    atomic_write(path, report.model_dump_json(indent=2))
    return path


def report_notice_body(report: LaneReport, path: pathlib.Path) -> str:
    return (
        f"レーンの報告: {report.lane_id} {report.phase}\n報告: {path.resolve()}\n"
        "担当のturn終了で同じ報告ファイルのパスを受けたら、既に受けた報告として二度処理しない。"
    )


def _manual_verified_base(current: dict[str, Any], target: pathlib.Path, base_branch: str, integrated_head: str) -> str:
    """手動統合の--force整合で記録する統合の基点（verified_base）を返す。  pyfltr: allow-comment"""
    from agent_toolkit._atk import lane_publication as _lane_publication
    from agent_toolkit._atk import lane_records as _lane_records

    integration = current.get("integration")
    candidates: list[object] = [
        integration.get("verified_base") if isinstance(integration, dict) else None,
        _lane_publication.published_head(target, base_branch),
        current.get("initial_head"),
    ]
    for candidate in candidates:
        if isinstance(candidate, str) and candidate and _lane_records.is_ancestor(target, candidate, integrated_head):
            return candidate
    try:
        return _lane_records.git(target, "rev-parse", "--verify", f"{integrated_head}^1")
    except ValueError:
        return integrated_head


def _matches_manual_input(
    integration: dict[str, Any], identity: dict[str, Any], record: dict[str, Any], report: LaneReport
) -> bool:
    """手動で作った、変換前と保存時の内容が同じ統合入力だけを補完対象にする。  pyfltr: allow-comment"""
    manifest = identity.get("manifest")
    if (
        set(identity) != {"reviewed_head", "target", "branch", "no_merge", "manifest"}
        or not isinstance(manifest, dict)
        or set(manifest) != {"plans", "wis", "processed_wis", "verification"}
        or manifest["verification"] != []
        or not all(isinstance(manifest[key], list) for key in ("plans", "wis", "processed_wis"))
    ):
        return False
    manual_fields = {"phase", "integrated_head", "new_head", "verified_base", "input"}
    reason = integration.get("manual_bypass_reason")
    if not (manual_fields == set(integration) or isinstance(reason, str) and reason.strip()):
        return False
    verified_base = integration.get("verified_base")
    return (
        isinstance(verified_base, str)
        and bool(verified_base)
        and integration.get("integrated_head") == report.integrated_head
        and integration.get("new_head") == identity["reviewed_head"] == report.head
        and identity["target"] == str(pathlib.Path(record["repo"]))
        and identity["branch"] == record["base_branch"]
        and identity["no_merge"] is (verified_base == report.integrated_head)
    )


def _reconcile_manual_integration(record_path: pathlib.Path, report: LaneReport, reason: str | None) -> None:
    """手動統合後の--force報告に合わせて、所有登録の統合状態とprocessed_wisを整合させる。

    integrationのphase・input・input_digest・verified_baseを補完する。  pyfltr: allow-comment
    """
    from agent_toolkit._atk import lane_integration_input
    from agent_toolkit._atk import lane_records as _lane_records

    with _lane_records.lane_locked(record_path):
        current = json.loads(record_path.read_text(encoding="utf-8"))
        integration = current.get("integration")
        if not isinstance(integration, dict):
            integration = {}
            current["integration"] = integration
        needs_phase = integration.get("phase") != "finalized"
        saved_input = integration.get("input")
        needs_digest = "input_digest" not in integration
        if not needs_phase and isinstance(saved_input, dict):
            if needs_digest and _matches_manual_input(integration, saved_input, current, report):
                integration["input_digest"] = lane_integration_input.integration_input_digest(saved_input)
                _lane_records.save(record_path, current)
            return
        if needs_phase:
            integration["phase"] = "finalized"
            integration["integrated_head"] = report.integrated_head
            integration["new_head"] = report.head
            if reason is not None:
                integration["manual_bypass_reason"] = reason
        integrated_head = str(integration.get("integrated_head") or report.integrated_head or report.head)
        target = pathlib.Path(current["repo"])
        base_branch = str(current["base_branch"])
        verified_base = _manual_verified_base(current, target, base_branch, integrated_head)
        if not isinstance(integration.get("verified_base"), str) or not integration.get("verified_base"):
            integration["verified_base"] = verified_base
        lane_wis = list(_lane_records.allocation(current)["lane_wis"])
        all_wis = sorted({*lane_wis, *report.wis})
        if report.outcome is not None:
            adopted = set(report.outcome.adopted)
            rejected = set(report.outcome.rejected)
            deferred = {item.awi for item in report.outcome.deferred}
            plans = [{"name": name, "commands": []} for name in report.outcome.plans]
        else:
            adopted = set(all_wis)
            rejected = set()
            deferred = set()
            plans = []
        processed_now = sorted(adopted | rejected | deferred)
        if not isinstance(saved_input, dict):
            manifest_wis = [
                {
                    "name": wi,
                    "commands": (
                        [["atk", "wi", "adopt", wi]]
                        if wi in adopted
                        else [["atk", "wi", "reject", wi]]
                        if wi in rejected
                        else []
                    ),
                }
                for wi in all_wis
            ]
            identity: dict[str, Any] = {
                "reviewed_head": report.head,
                "target": str(target),
                "branch": base_branch,
                "manifest": {
                    "plans": plans,
                    "wis": manifest_wis,
                    "processed_wis": processed_now,
                    "verification": [],
                },
                "no_merge": verified_base == integrated_head,
            }
            integration["input"] = identity
            if needs_digest:
                integration["input_digest"] = lane_integration_input.integration_input_digest(identity)
        processed = set(current.get("processed_wis", []))
        processed.update(processed_now)
        current["processed_wis"] = sorted(processed)
        _lane_records.save(record_path, current)


def build_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--record", type=pathlib.Path, required=True, help="atk lane createが返した所有登録の絶対パス。")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--file",
        metavar="PATH",
        help=(
            "報告のJSONを書いたUTF-8ファイル。標準入力は `-`。"
            "会話の容量の区切りで後任へ引き継ぐ場合は、blockedのblocker.kindにcontext_handoffを指定する。"
            "外部の状態や時間経過を待つ場合は、blockedのblocker.kindにexternal_waitを指定する。"
        ),
    )
    source.add_argument("--schema", action="store_true", help="報告のJSON Schemaを表示する。")
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "コマンドの不具合や手動統合時に、うっかり対策のチェック（所有登録のfinalized要件など）を警告へ降格して報告を受理する。"
            "統合先branchがintegrated_headを含むGitの事実は維持し、受理時に所有登録をfinalizedへ整合させる。"
        ),
    )
    parser.add_argument(
        "--reason",
        metavar="TEXT",
        default=None,
        help="--forceを指定する任意の理由（コマンドの誤動作や手動統合の経緯など）。",
    )


def dispatch(args: argparse.Namespace, *, notify_owner: Callable[[str], bool] | None = None) -> int:
    """`notify_owner`は委譲先の中で委譲元への通知を保存する部品で、層をまたぐため起動層が渡す。  pyfltr: allow-comment"""
    if args.schema:
        print(json.dumps(LaneReport.model_json_schema(), ensure_ascii=False))
        return 0
    force = bool(getattr(args, "force", False))
    reason = (getattr(args, "reason", None) or "").strip() or None
    if not force and getattr(args, "reason", None) is not None:
        outcome.report_failure(
            "--reasonは--forceと併せて指定する",
            next_action="バイパスする場合は--forceを付け、通常報告なら--reasonを外して再実行する",
            check=Check.MISTAKE,
        )
        return 2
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
        lines = list(validation_problems(error))
        # 形の誤りと必須欄の欠落を1回の拒否で返し、直しては出し直す往復を減らす。  pyfltr: allow-comment
        try:
            raw = json.loads(text)
        except ValueError:
            raw = None
        if isinstance(raw, dict) and raw.get("phase") in _PHASE_REQUIRED:
            lines.extend(required_problems(raw["phase"], raw))
        outcome.report_failure(
            "\n".join(("報告の形が誤り", *(f"- {line}" for line in lines))), next_action=resubmit, check=Check.MISTAKE
        )
        return 1
    report = fill_agent_docs_total(args.record, report)
    found_problems, bypass_warnings = problems(record, report, facts(record, report), force=force)
    found = field_problems(report) + found_problems
    if found:
        outcome.report_failure(
            "\n".join(("報告をGitの事実と照合できない", *(f"- {line}" for line in found))),
            next_action=resubmit,
            check=Check.MISTAKE,
        )
        return 1
    # 延期WIの照合は手動統合と関係なく担当が直せるため、`--force`でも降格しない。  pyfltr: allow-comment
    from agent_toolkit._atk import lane_deferred as _lane_deferred

    if deferred := _lane_deferred.reported_deferred_problems(record, report):
        outcome.report_failure(
            "\n".join((_lane_deferred.DEFERRED_PROBLEMS_REASON, *(f"- {line}" for line in deferred))),
            next_action=_lane_deferred.DEFERRED_PROBLEMS_NEXT_ACTION,
            check=Check.MISTAKE,
        )
        return 1
    if force and report.phase == "integrated":
        _reconcile_manual_integration(args.record.resolve(), report, reason)
    reason_suffix = f"（理由: {reason}）" if reason else ""
    for warning in bypass_warnings:
        outcome.report_warning(
            f"{warning}{reason_suffix}",
            next_action="バイパスした理由とコマンドの不具合を報告に残し、必要なら再発防止のAWIを起票してください",
        )
    path = save(args.record, report)
    try:
        if notify_owner is not None:
            notify_owner(report_notice_body(report, path))
    except OSError as error:
        outcome.report_warning(
            f"報告は保存したが、委譲元への通知を保存できない: {error}",
            next_action="報告は有効である。turnを終える時に相の見出しと報告のパスを最終応答で返す",
        )
    payload: dict[str, Any] = {"lane_id": report.lane_id, "phase": report.phase, "report": str(path)}
    if bypass_warnings:
        if reason is not None:
            payload["bypass_reason"] = reason
        payload["bypass_warnings"] = bypass_warnings
    print(json.dumps(payload, ensure_ascii=False))
    return 0
