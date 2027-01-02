"""レーンの仕上がりを渡せるかの判定。直接取り込む時もブランチで渡す時も、同じ扱いと同じ問題の一覧を返す。

検査は`_TREATMENT_CHECKS`か`_CHECKS`へ足すと、両方の渡し方に当たる。
片方だけに当てる検査は、`Only`へその渡し方と理由を書く。
比べる基点は渡し方ごとに違い、`Subject`で受け取る。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import dataclasses
import enum
import functools
import pathlib
import shlex
import sys
import typing
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence

from agent_toolkit._atk import (
    lane_batch,
    lane_claims,
    lane_handoff_draft,
    lane_integration_input,
    lane_merge_preflight,
    lane_merge_queue,
    lane_publication,
    lane_records,
    lane_settlement,
    lane_stage,
    lane_treatments,
    outcome,
    worktree_usage,
)
from agent_toolkit._atk.wi import defect_origin, entries, frontmatter, partial_record
from agent_toolkit._atk.wi.constants import (
    WI_STATE_ADOPTED,
    WI_STATE_HOLD,
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_STATE_REJECTED,
    WI_TYPE_UWI,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import commit_format
from agent_toolkit._plan import locations
lazy from agent_toolkit._atk import lane_integration_steps, lane_merge_groups

VERIFICATION_SCOPE = (
    "検証では、レーンが変えた全ファイルを、文書とスキルも含めて調べる。"
    "チェックの設定がレーンか統合先で変わっていれば、もう一方が変えたファイルも、取り込んだ後の設定で調べる"
    "（取り込みの前の合格は代わりにならない）"
)
MISSING_VERIFICATION = (
    "統合先の取り込みの後に動かす検証がない。プロジェクトの設定（[tool.agent-toolkit.lane-integration]のverification）に書くか、"
    f"`--run-verification '<コマンド>'`で渡す。{VERIFICATION_SCOPE}"
)


class Route(enum.Enum):
    DIRECT = "直接取り込む"
    BRANCH = "ブランチで渡す"


@dataclasses.dataclass(frozen=True)
class Subject:
    """渡し方ごとに違ってよいのは、比べる基点（`target_head`・`range_base`・`published`）だけである。
    pyfltr: allow-comment(判断の理由)
    """

    route: Route
    record: dict[str, typing.Any]
    tree: pathlib.Path
    head: str
    callers: frozenset[str]
    names: Sequence[str]
    chosen: Mapping[str, lane_treatments.Row]
    answers: Mapping[str, object]
    target_head: str
    range_base: str
    published: tuple[str, ...] = ()
    interrupted: Sequence[lane_treatments.Row] = ()
    closing: Mapping[str, lane_treatments.Row] = dataclasses.field(default_factory=dict)
    decided: Judgment | None = None
    previous_waits: bool = False
    check_only: bool = False
    force: bool = False
    warnings: list[str] = dataclasses.field(default_factory=list)
    verified_before: str | None = None
    verification_configured: bool = True
    verification_missing: bool = False
    result: str | None = None
    together: str | None = None

    @functools.cached_property
    def waiting(self) -> dict[str, str]:
        return lane_claims.waiting(self.record)

    @functools.cached_property
    def active(self) -> set[str]:
        return lane_claims.active(self.record)

    @property
    def landed(self) -> bool:
        return lane_records.is_ancestor(self.tree, self.head, self.target_head)

    @property
    def base_name(self) -> str:
        prefix = "origin/" if self.route is Route.BRANCH else ""
        return f"{prefix}{self.record['base_branch']}"


@dataclasses.dataclass
class Judgment:
    rows: list[lane_treatments.Row] = dataclasses.field(default_factory=list)
    described: list[str] = dataclasses.field(default_factory=list)
    finished: list[str] = dataclasses.field(default_factory=list)
    returned: list[str] = dataclasses.field(default_factory=list)
    problems: list[ValueError] = dataclasses.field(default_factory=list)
    publication: dict[str, typing.Any] = dataclasses.field(
        default_factory=lambda: {"status": "not_applicable", "reason": "取り込む変更なし"}
    )
    draft: lane_handoff_draft.Draft | None = None


class ConflictError(ActionableError):
    """直接の取り込みの本実行は、競合をレーンの作業ツリーに残して止まるため、ほかの問題と見分ける。
    pyfltr: allow-comment(判断の理由)
    """


class Only(typing.NamedTuple):
    route: Route
    reason: str


@dataclasses.dataclass(frozen=True)
class _Decided:
    subject: Subject
    landed: bool
    judgment: Judgment
    facts: Mapping[str, lane_treatments.Facts]
    decision: lane_treatments.Decision
    reported: set[str]


def _item(problem: ValueError) -> tuple[str, list[Check]]:
    text = str(problem)
    checks = [check for check in Check if check.value in text]
    for check in checks:
        text = text.replace(check.value, "")
    fix = f"\n対処: {problem.next_action}" if isinstance(problem, ActionableError) else ""
    return text.strip() + fix, checks


def require(problems: Sequence[ValueError]) -> None:
    """1つずつ断ると、直した後に次の誤りが分かり、レビューからやり直すことになる。
    再実行を項目ごとに書くと、残りを直す前に再実行して、もう一度断られる。 pyfltr: allow-comment(判断の理由)
    """
    if not problems:
        return
    items = [_item(problem) for problem in problems]
    single = len(items) == 1
    lines = [] if single else [f"渡せない理由が{len(items)}件ある:"]
    lines += (
        [items[0][0]] if single else [f"{number}. " + text.replace("\n", "\n   ") for number, (text, _) in enumerate(items, 1)]
    )
    for check in Check:
        if numbers := [str(number) for number, (_, checks) in enumerate(items, 1) if check in checks]:
            lines.append(("" if single else f"（{'・'.join(numbers)}）") + check.value)
    raise ActionableError(
        "\n".join(lines),
        next_action=f"{'上の対処' if single else '全件の対処'}を終えてから、同じ`atk lane submit`を再実行する",
    )


def _kept(record: dict[str, typing.Any], callers: frozenset[str]) -> list[str]:
    """割り当て直す時に並べるWI。このレーンが手放したWIは、別のレーンか会話が処理していることがある。
    pyfltr: allow-comment(判断の理由)
    """
    names = lane_records.allocation(record)["lane_wis"]
    path = pathlib.Path(record["record_path"])
    away = _foreign(record, callers).keys() | lane_records.held_elsewhere(
        record["common_dir"], record["base_branch"], path, names
    )
    treatments = record.get("treatments", {})
    return [name for name in names if name not in away and treatments.get(name) != "return"]


def _create_command(record: Mapping[str, typing.Any], names: Iterable[str]) -> str:
    wis = [argument for name in dict.fromkeys(names) for argument in ("--wi", name)]
    placed = ["--repo", record["repo"], "--base-branch", record["base_branch"], "--lane", record["lane"]]
    return shlex.join(["atk", "lane", "create", *map(str, placed), *wis])


def _reassign_steps(record: dict[str, typing.Any], tree: pathlib.Path, names: Sequence[str]) -> list[str]:
    """一度取り込んだレーンの割当は、統合先に無いコミットがあると変えられないため、先端を外してから戻す。
    pyfltr: allow-comment(判断の理由)
    """
    create = _create_command(record, names)
    current = lane_records.allocation(record)
    pending = {*current["remaining_wis"], *(set(names) - set(current["lane_wis"]))} & set(names)
    if lane_stage.finalized(record) is None or not pending:
        return [create]
    head, base = (lane_records.git(tree, "rev-parse", name) for name in ("HEAD", f"refs/heads/{record['base_branch']}"))
    if lane_records.is_ancestor(tree, head, base):
        return [create]
    return [f"git reset --keep {lane_records.git(tree, 'merge-base', head, base)}", create, f"git merge {head}"]


def _foreign(record: dict[str, typing.Any], callers: frozenset[str]) -> dict[str, str]:
    return lane_records.foreign_holders(lane_claims.active(record), callers)


def _not_owned(
    record: dict[str, typing.Any], callers: frozenset[str], foreign: Mapping[str, str], commits: Iterable[str] = ()
) -> ValueError:
    kept = _kept(record, callers)
    command = _create_command(record, kept)
    if lane_records.foreign_leases_for_wis(foreign, callers):
        command += " " + shlex.join(["--force", "--reason", "別の会話が処理中のWIを割当から外す"])
    fix = (
        f"`{command}`で割当から外す" if kept else "割当に残るWIがないため、その会話が終わるのを待つか、このレーンの提出をやめる"
    )
    if held := sorted(set(commits) & foreign.keys()):
        fix += f"。{'、'.join(held)}のコミットは、除いて再レビューする"
    return ActionableError(
        Check.OWNER.explain(f"別の会話が所有して処理中のWIが割当にある: {'、'.join(foreign.values())}"), next_action=fix
    )


def require_owned(record: dict[str, typing.Any], callers: frozenset[str]) -> None:
    if foreign := _foreign(record, callers):
        require([_not_owned(record, callers, foreign)])


def require_lane(record: dict[str, typing.Any], path: pathlib.Path) -> pathlib.Path:
    if record["record_path"] != str(path):
        raise ValueError(Check.DATA.explain("レーンの登録の所在が記録と異なる"))
    lane_records.drop_selection_file(record)
    lane_records.require_worktree(record)
    if "lane_started_at" in record:
        lane_integration_input.check_lane_started_before_now(lane_integration_input.lane_started_at(record["lane_started_at"]))
    return lane_integration_input.assert_lane_tree(record)


def _writer_line(writer: worktree_usage.RunningSession, tree: pathlib.Path) -> str:
    details = [writer.label] if writer.label else []
    if writer.task_document is not None:
        details.append(writer.task_document.name)
    if pathlib.Path(writer.cwd).resolve() != tree.resolve():
        details.append(f"cwd={writer.cwd}")
    return f"- {writer.session_id}" + (f"（{'、'.join(details)}）" if details else "")


def require_no_writers(
    tree: pathlib.Path, callers: frozenset[str], agreed: Iterable[str], *, force: bool, warnings: list[str]
) -> None:
    """確認の後に始まる担当がいるため、`judge`には入れず、本実行が変える直前に確かめる。 pyfltr: allow-comment(判断の理由)"""
    writers = worktree_usage.unowned_writers((tree,), frozenset([*callers, *agreed, *worktree_usage.caller_chain()]))
    if not writers:
        return
    message = f"レーンの作業ツリー（{tree}）で、ほかの担当が{len(writers)}件稼働中:\n" + "\n".join(
        _writer_line(writer, tree) for writer in writers
    )
    if not force:
        raise ActionableError(
            Check.MISTAKE.explain(message),
            next_action="担当ごとに担当範囲と、渡すことへの合意を確かめる。合意した担当は`--writer-session <ID>`で足し（反復できる）、"
            "合意しない担当は終了を待ってから、同じ`atk lane submit`を再実行する。"
            "読み取りだけの担当は、作業ディレクトリをレーンの作業ツリーの外にして起動し直してもよい",
        )
    warnings.append(f"{message}\n（--forceにより続行した）")


def _unlabeled(decided: _Decided) -> Iterable[str]:
    if (unlabeled := decided.decision.unlabeled) is None:
        return
    if decided.subject.force:
        decided.subject.warnings.append(f"{unlabeled}（--forceにより続行した）")
    else:
        yield unlabeled


def _relabel(subject: Subject, name: str) -> str:
    """採否を終えるWIには、待っても続きのコミットを載せられない。 pyfltr: allow-comment(判断の理由)"""
    command = f"{_create_command(subject.record, _kept(subject.record, subject.callers))} --wi <AWI>"
    # 直接取り込んだ後のレーンは、コミットがあると割当を変えられない。 pyfltr: allow-comment(判断の理由)
    assign = "割り当てる" if lane_stage.finalized(subject.record) is not None else f"`{command}`で割り当てる"
    return (
        f"このWIでは渡せないため、続きのAWIを起票し、{assign}。コミットの`WI:`の行は、そのAWIへ替える"
        "（ほかのAWIのコミットと一緒に渡すなら、行を外すだけでもよい。ツリーが同じなら再レビューは要らない）"
        + (f"。{name}への扱いの指定は外す" if name in subject.chosen else "")
    )


def _awaiting_commits(decided: _Decided, taken: Collection[str]) -> Iterable[str]:
    """取り込みを待つ変更は、直接取り込んでも渡し直しても、取り込み担当の検証と採否を飛ばすため、`--force`でも断る。
    pyfltr: allow-comment(判断の理由)
    """
    subject = decided.subject
    for name in sorted(taken):
        handed = f"{name}: 取り込みを待つ変更（{subject.waiting[name]}）"
        if decided.facts[name].commits and not decided.landed:
            handed_head = subject.waiting[name].rpartition("-")[2]
            if lane_records.is_ancestor(subject.tree, handed_head, subject.target_head):
                yield f"{name}: 渡した変更が統合先に入った後のコミットがある。{_relabel(subject, name)}"
            else:
                yield (
                    f"{handed}のコミットが取り込み範囲にある。採否は取り込み担当が終えるため、扱いを指定せずに、それまで待つ。"
                    "誤って含めたなら、除いて再レビューする"
                )
        elif name in subject.chosen:
            yield f"{handed}の採否は取り込み担当が終える。扱いの指定を外す"


def _idle_commits(decided: _Decided) -> Iterable[str]:
    subject = decided.subject
    if decided.landed:
        return
    rows = [*subject.closing.values(), *decided.judgment.rows]
    planned = {row["name"]: lane_treatments.PLANNED.get(row["treatment"]) for row in rows}
    judged = {row["name"] for row in rows}
    idle = [
        wi
        for wi in lane_publication.trailer_wis(
            subject.tree, subject.range_base, subject.head, subject.published, planned=planned
        )
        if wi.settlement is None
        and wi.name not in decided.reported
        and (wi.state in {WI_STATE_INBOX, WI_STATE_HOLD} or wi.name not in judged)
    ]
    if not idle:
        return
    if subject.force:
        listed = "、".join(wi.describe() for wi in idle)
        subject.warnings.append(f"処置を終えていないWIのコミットが取り込み範囲にある: {listed}（--forceにより続行した）")
        return
    decided.reported.update(wi.name for wi in idle)
    yield from _outside(decided, idle)


def _outside(decided: _Decided, wis: Sequence[lane_publication.TrailerWi]) -> Iterable[str]:
    """このレーンが扱わないWIのコミットの断り。記録の追記は、それで渡せる時だけ案内する。 pyfltr: allow-comment(判断の理由)"""
    subject = decided.subject
    # `--force`で通せるのは、直接取り込む時だけである。 pyfltr: allow-comment(判断の理由)
    forced = "（ブランチで渡す時は、`--force`でも通せない）" if subject.force else ""
    if missing := [wi for wi in wis if wi.state is None]:
        yield (
            f"ファイルのないWIのコミットが取り込み範囲にある{forced}:\n"
            + "\n".join(f"- {wi.describe()}" for wi in missing)
            + f"\n対処: {lane_settlement.FIND_MISSING}"
            f"別のレーンが渡した変更を意図して含めたなら、そのコミットが統合先（{subject.base_name}）に入るまで待つ。"
            "誤って含めたなら、除いて再レビューする"
        )
    if rejected := [wi for wi in wis if wi.state == WI_STATE_REJECTED]:
        yield (
            f"不採用で終わったWIのコミットが取り込み範囲にある{forced}:\n"
            + "\n".join(f"- {wi.describe()}" for wi in rejected)
            + "\n対処: そのコミットを除いて再レビューする"
        )
    if not (known := [wi for wi in wis if wi.state not in {None, WI_STATE_REJECTED}]):
        return
    others = _others(subject, known)
    startable = [wi for wi in known if wi.name not in others]
    if not _carries(decided):
        yield _undeliverable(decided, known, others, startable)
        return
    found = [
        f"{wi.name}: {others[wi.name]}のコミットが取り込み範囲にある{forced}: {', '.join(oid[:12] for oid in sorted(wi.commits))}\n"
        "対処: 意図して含めたなら、それが統合先に入るまで待つ。誤って含めたなら、除いて再レビューする"
        for wi in known
        if wi.name in others
    ]
    if startable:
        found.append(_start_again(decided, startable, forced))
    # 終わったWIには追記できない。 pyfltr: allow-comment(判断の理由)
    if all(wi.state == WI_STATE_ADOPTED for wi in known):
        yield from found
        return
    yield from found[:-1]
    yield f"{found[-1]}\n{_record_partial(subject)}"


def _others(subject: Subject, wis: Sequence[lane_publication.TrailerWi]) -> dict[str, str]:
    """このレーンへ割り当てられないWIと、その理由。 pyfltr: allow-comment(判断の理由)"""
    record, names = subject.record, [wi.name for wi in wis]
    holders = lane_records.foreign_holders(names, subject.callers)
    lanes = lane_records.held_elsewhere(record["common_dir"], record["base_branch"], pathlib.Path(record["record_path"]), names)
    others = {}
    for wi in wis:
        text = lane_integration_steps.local_wi_text(wi.name) or ""
        handed = (frontmatter.parse_frontmatter(text) or ({}, ""))[0].get("merge_branch")
        if wi.name in holders:
            others[wi.name] = f"別の会話{holders[wi.name].removeprefix(wi.name)}が処理中"
        elif (lane := lanes.get(wi.name)) is not None:
            others[wi.name] = f"別のレーン（{lane}）が処理中"
        elif wi.state == WI_STATE_ADOPTED:
            others[wi.name] = f"終了済み（{wi.state}）のWI"
        elif handed:
            others[wi.name] = f"取り込みを待つ変更（{handed}）"
    return others


def _carries(decided: _Decided) -> bool:
    """割当のWIのコミットと一緒なら、記録のあるWIのコミットも渡せる。 pyfltr: allow-comment(判断の理由)"""
    return (
        decided.subject.route is Route.DIRECT
        or decided.decision.unlabeled is not None
        or any(row["treatment"] != "done" and decided.facts[row["name"]].commits for row in decided.judgment.rows)
    )


def _undeliverable(
    decided: _Decided,
    wis: Sequence[lane_publication.TrailerWi],
    others: Mapping[str, str],
    startable: Sequence[lane_publication.TrailerWi],
) -> str:
    listed = "\n".join(f"- {wi.describe()}" + (f"。{others[wi.name]}" if wi.name in others else "") for wi in wis)
    text = (
        "割当のWIのコミットがなく、次のコミットだけでは、ブランチを受け取る担当に届かない"
        f"（途中成果の記録や`--force`を足しても渡せない）:\n{listed}\n"
        "対処: 割当のWIのコミットと一緒に渡すまで待つ。誤って含めたなら、除いて再レビューする"
    )
    if not startable:
        return text
    adopts = " ".join(f"--adopt {wi.name}" for wi in startable)
    return f"{text}。このレーンで終えるなら、{_assign(decided, startable)}\n  渡す時は`{adopts}`を付ける"


def _record_partial(subject: Subject) -> str:
    return f"{lane_settlement.RECORD_PARTIAL}\n\n{partial_record.body(subject.head)}"


def _unassigned(decided: _Decided) -> list[lane_publication.TrailerWi]:
    subject = decided.subject
    judged = {row["name"] for row in decided.judgment.rows}
    found = lane_publication.trailer_wis(subject.tree, subject.range_base, subject.head, subject.published)
    return [wi for wi in found if wi.name not in judged]


def _unrecorded(decided: _Decided) -> list[lane_publication.TrailerWi]:
    """このレーンが扱わないWIのうち、途中成果の記録がなく、マージキューも受け取らないもの。 pyfltr: allow-comment(判断の理由)"""
    wis = _unassigned(decided)
    names = lane_merge_queue.unrecorded(decided.subject.tree, {wi.name: wi.commits for wi in wis})
    return [wi for wi in wis if wi.name in names]


def _assign(decided: _Decided, wis: Sequence[lane_publication.TrailerWi]) -> str:
    subject, names = decided.subject, {row["name"] for row in decided.judgment.rows}
    steps = []
    if stopped := [wi.name for wi in wis if wi.state != WI_STATE_PROCESSING]:
        steps.append(shlex.join(["atk", "wi", "start-processing", *stopped]))
    if any(wi.name not in names for wi in wis):
        kept = _kept(subject.record, subject.callers)
        steps += _reassign_steps(subject.record, subject.tree, [*kept, *(wi.name for wi in wis)])
    held = "（holdのWIの着手にはユーザーの指示が要る）" if any(wi.state == WI_STATE_HOLD for wi in wis) else ""
    return f"レーンの作業ツリーで次を実行する{held}\n" + "\n".join(f"  {step}" for step in steps)


def _start_again(decided: _Decided, wis: Sequence[lane_publication.TrailerWi], forced: str) -> str:
    return (
        f"着手していないか、このレーンの割当から外れたWIのコミットが取り込み範囲にある{forced}:\n"
        + "\n".join(f"- {wi.describe()}" for wi in wis)
        + f"\n対処: 扱わないなら、コミットを除いて再レビューする。このレーンで扱うなら、{_assign(decided, wis)}"
    )


def _not_carried(decided: _Decided) -> Iterable[str]:
    subject = decided.subject
    for row in decided.judgment.rows:
        name, treatment, fact = row["name"], row["treatment"], decided.facts[row["name"]]
        if decided.landed or not fact.commits or name in decided.reported:
            continue
        if treatment == "continue":
            # `inbox`へ戻してから着手し直すと、その間に別の場所が着手できる。 pyfltr: allow-comment(判断の理由)
            yield (
                f"{name}: ブランチで渡す時は、コミットのあるWIを途中のまま続けられない。"
                f"残りを終えて`--adopt {name}`で渡すか、そのコミットを除いて再レビューする"
            )
        elif fact.state == WI_STATE_REJECTED:
            yield f"{name}: 不採用で終わったWIのコミットがブランチにある。そのコミットを除いて再レビューする"
        elif treatment == "done":
            yield f"{name}: 終了済みのWIのコミットがブランチにある。{_relabel(subject, name)}"
        elif treatment != "adopt":
            yield (
                f"{name}: 渡さないWIのコミットがブランチにある。そのコミットを除いて再レビューするか、`--adopt {name}`で渡す"
            )
        elif (frontmatter.parse_frontmatter(fact.text) or ({}, ""))[0].get("type") == WI_TYPE_UWI:
            yield (
                f"{name}: UWIのコミットはブランチで渡せない。コミットの`WI:`の行を、このUWIから一緒に渡す通常のAWIへ替え、"
                f"`--adopt {name}`を足す（UWIはブランチと別に閉じる）。"
                f"割当にAWIがなければ、変更のAWIを起票し、`{_create_command(subject.record, _kept(subject.record, subject.callers))} --wi <AWI>`で足す"
            )
    yield from _outside(decided, [wi for wi in _unrecorded(decided) if wi.name not in decided.reported])


def _released_silently(decided: _Decided) -> Iterable[str]:
    if decided.decision.unlabeled is not None and not decided.subject.force:
        return
    # 手放すと決めた場合と、足された割当を担当がまだ知らない場合を見分けられない。 pyfltr: allow-comment(判断の理由)
    for row in decided.judgment.rows:
        name = row["name"]
        if (
            name in decided.judgment.returned
            and name not in decided.reported
            and name not in decided.subject.chosen
            and not row.get("chosen")
        ):
            yield (
                f"{name}: 割当にあるが、`WI:`の行を持つコミットも指定もない。このレーンで続けるなら`--continue {name}`、"
                f"手放して`inbox`へ戻すなら`--leave {name}`、コミットなしで終えたなら`--adopt {name}`を足す"
            )


def _without_recipient(decided: _Decided) -> Iterable[str]:
    subject, judgment = decided.subject, decided.judgment
    if judgment.finished or decided.landed or decided.decision.unlabeled is not None:
        return
    # 割当のWIと記録のないWIのコミットは、ほかの項目が扱いを示す。 pyfltr: allow-comment(判断の理由)
    if any(decided.facts[row["name"]].commits for row in judgment.rows) or _unrecorded(decided):
        return
    excluded = (f"^{commit}" for commit in (subject.range_base, *subject.published))
    merges = ["--no-merges"] if subject.previous_waits else []
    if lane_records.git(subject.tree, "rev-list", "-n1", *merges, subject.head, *excluded):
        if recorded := _unassigned(decided):
            yield from _outside(decided, recorded)
        else:
            yield "未公開のコミットがあるのに、渡すWIがない。コミットに`WI: <ファイル名>`の行を付けるか、コミットを除く"


_TREATMENT_CHECKS: tuple[tuple[Callable[[_Decided], Iterable[str]], Only | None], ...] = (
    (_unlabeled, None),
    (_idle_commits, None),
    (
        _not_carried,
        Only(Route.BRANCH, "WIはブランチと一緒に`inbox`へ出てマージ用AWIになるため、渡すAWI以外のコミットを載せられない"),
    ),
    (_released_silently, Only(Route.BRANCH, "扱わないWIを`inbox`へ戻す。直接の取り込みでは処理中のまま残る")),
    (_without_recipient, Only(Route.BRANCH, "ブランチを受け取る担当は、渡したWIからだけブランチを知る")),
)


def _format(subject: Subject, judgment: Judgment) -> None:
    if subject.route is Route.DIRECT:
        judgment.publication = commit_format.verify_publication_candidate(
            subject.tree, subject.head, subject.record["base_branch"]
        )
        return
    commit_format.require_candidate_format(
        subject.tree,
        subject.head,
        f"{subject.base_name}の{subject.target_head[:10]}",
        subject.range_base,
        *subject.published,
    )


def _answers(subject: Subject, judgment: Judgment) -> None:
    lane_treatments.check_answers(judgment.rows, subject.answers)


def conflict(
    record: Mapping[str, typing.Any], tree: pathlib.Path, base_name: str, target_head: str, head: str, *, scope: bool = False
) -> ConflictError | None:
    names = lane_merge_preflight.conflicting_files(tree, target_head, head)
    if not names:
        return None
    prepare = "準備コマンドの実行と" if "prepare" in record.get("commands", {}) else ""
    return ConflictError(
        f"レーンの変更が、最新の統合先（{base_name}の{target_head[:10]}）と競合する:\n"
        + "\n".join(f"- {name}" for name in names),
        next_action=f"レーンの作業ツリーで`git merge {target_head}`を実行し、競合を解いて{prepare}検証とコミットをする。"
        "解消が統合先の変更への追随だけなら、実行レビューを取り直さずに、再実行に`--reviewed-head <解いた先端>`を足す。"
        "レーン自身の変更の意味を変えたら、変えた箇所の実行レビューを受ける" + (f"。{VERIFICATION_SCOPE}" if scope else ""),
    )


def _conflicts(subject: Subject, _judgment: Judgment) -> None:
    found = conflict(
        subject.record,
        subject.tree,
        subject.base_name,
        subject.target_head,
        subject.head,
        scope=not subject.verification_configured,
    )
    if found is not None:
        raise found


def require_merge_groups(rows: Iterable[lane_treatments.Row]) -> None:
    finalized = lane_treatments.of(rows, lane_records.FINALIZED_TREATMENTS)
    lane_merge_groups.require_complete(
        locations.private_notes_root(), {wi: lane_integration_steps.local_wi_text(wi) for wi in finalized}
    )


def _merge_groups(_subject: Subject, judgment: Judgment) -> None:
    require_merge_groups(judgment.rows)


def _defect_origins(_subject: Subject, judgment: Judgment) -> None:
    """原因を知っている担当が会話を終える前の、最後の機会に知らせる。 pyfltr: allow-comment(判断の理由)"""
    for wi in lane_treatments.of(judgment.rows, {"adopt"}):
        parsed = frontmatter.parse_frontmatter(lane_integration_steps.local_wi_text(wi))
        if parsed is not None:
            defect_origin.warn(wi, *parsed, settling=True)


def _verification(subject: Subject, _judgment: Judgment) -> None:
    if subject.verification_missing:
        raise ValueError(Check.MISTAKE.explain(MISSING_VERIFICATION))


def _restart(subject: Subject, judgment: Judgment) -> None:
    if subject.verified_before is not None:
        accept_restart_from(subject.tree, subject.verified_before, subject.head, judgment.rows)


def accept_restart_from(tree: pathlib.Path, previous: str, reviewed: str, rows: Iterable[lane_treatments.Row]) -> None:
    """一部の成果を外す再レビューは正しい手順で、前回の記録は`previous_integration`へ移して 検証からやり直す。
    止めるのは、外したコミットの`WI:`が採用を指定したWIを指し、再レビューしたHEADの側に 同じWIのコミットがない場合で、統
    合先に成果のないWIを採用する誤りを防ぐ。 pyfltr: allow-comment(判断の理由)
    """
    if lane_records.is_ancestor(tree, previous, reviewed):
        return
    adopting = {row["name"] for row in rows if row["treatment"] == "adopt" and "commit" not in row}
    if lost := sorted(
        (lane_settlement.wi_commits(tree, reviewed, previous).keys() & adopting)
        - lane_settlement.wi_commits(tree, previous, reviewed).keys()
    ):
        raise ValueError(
            Check.MISTAKE.explain(
                f"再レビューしたHEADが、採用するWIの成果を前回検証したHEAD（{previous}）から外している: {lost}。"
                "外した成果を戻して再レビューするか、`--leave <WI>`を付ける"
            )
        )


def _merge_awis(subject: Subject, judgment: Judgment) -> None:
    judgment.draft = lane_handoff_draft.prepare(
        judgment.finished,
        judgment.returned,
        subject.record,
        subject.tree,
        subject.range_base,
        subject.head,
        subject.result,
        locations.private_notes_root(),
    )


def _small_batch(subject: Subject, judgment: Judgment) -> None:
    if (
        subject.together is not None
        or len(judgment.finished) <= lane_batch.LIMIT
        or lane_merge_queue.settings(subject.tree, subject.target_head) is None
    ):
        return
    texts = {name: lane_integration_steps.local_wi_text(name) for name in judgment.finished}
    lane_batch.require_small(lane_batch.groups(subject.tree, subject.range_base, subject.head, subject.published, texts))


def _precheck(subject: Subject, _judgment: Judgment) -> None:
    if lane_merge_queue.settings(subject.tree, subject.target_head) is None:
        return
    # コマンドはレーンの作業ツリーのものを動かすため、指定も同じ先端から読む。 pyfltr: allow-comment(判断の理由)
    config = lane_merge_queue.settings(subject.tree, subject.head)
    if config is not None and config.precheck:
        lane_merge_queue.verify(subject.tree, list(config.precheck), subject.head)


def dropped_continued(
    record: dict[str, typing.Any],
    rows: Iterable[lane_treatments.Row],
    chosen: Mapping[str, lane_treatments.Row],
    callers: frozenset[str],
) -> set[str]:
    """前回の履歴に残る`continue`のうち、今回の明示指定がなく、今は別の状態へ移ったWIを返す。
    pyfltr: allow-comment(判断の理由)
    """
    explicit = set(lane_treatments.of(chosen.values(), {"continue"}))
    candidates = set(lane_treatments.of(rows, {"continue"})) - explicit
    if not candidates:
        return set()
    remaining = set(lane_records.allocation(dict(record))["remaining_wis"])
    dropped = candidates - remaining
    active_candidates = candidates - dropped
    if not active_candidates:
        return dropped
    notes = locations.private_notes_root()
    if not notes.is_dir():
        return dropped | (active_candidates & lane_records.returned_at(record).keys())
    found, _ = entries.read_named_entries(notes, [(name, name) for name in sorted(active_candidates)], target_repo=None)
    states = {path.name: state for path, _, _, state, _ in found}
    dropped |= {name for name in active_candidates if states.get(name) != WI_STATE_PROCESSING}
    still_processing = active_candidates - dropped
    if still_processing:
        dropped |= lane_records.held_elsewhere(
            record["common_dir"], record["base_branch"], pathlib.Path(record["record_path"]), still_processing
        ).keys()
        dropped |= lane_records.foreign_holders(still_processing, callers).keys()
        dropped |= lane_records.taken_elsewhere(record) & still_processing
        dropped |= lane_claims.waiting(record).keys() & still_processing
    return dropped


def require_continuable(record: dict[str, typing.Any], rows: Iterable[lane_treatments.Row], callers: frozenset[str]) -> None:
    names = lane_treatments.of(rows, {"continue"})
    returned = lane_records.returned_at(record).keys()
    if set(names) & returned:
        lane_records.require_unshared_wis(
            record["common_dir"], record["base_branch"], pathlib.Path(record["record_path"]), names
        )
    require_claimed(lane_claims.preview(names, callers, handed=lane_claims.handed_off(record)), returned=returned)


def require_claimed(claims: lane_claims.Claims, *, returned: Collection[str] = ()) -> None:
    if blocked := [*(reason for _, reason in claims.taken), *(f"{name}（{reason}）" for name, reason in claims.not_started)]:
        blocked_names = list(dict.fromkeys(name for name, _ in (*claims.taken, *claims.not_started)))
        returned_names = [name for name in blocked_names if name in returned]
        unreturned_names = [name for name in blocked_names if name not in returned]
        if returned_names and unreturned_names:
            fix = (
                f"{'、'.join(returned_names)}は既に`inbox`へ戻してあるので`--continue`の指定を外し、"
                f"{'、'.join(unreturned_names)}は`--leave <WI>`へ替える"
            )
        elif returned_names:
            fix = "既に`inbox`へ戻してあるので`--continue`の指定を外す"
        else:
            fix = "`--leave <WI>`へ替える"
        raise ValueError(Check.OWNER.explain(f"`--continue`のWIをこのレーンで続けられない: {'、'.join(blocked)}。{fix}"))


def _continuable(subject: Subject, judgment: Judgment) -> None:
    require_continuable(subject.record, judgment.rows, subject.callers)


def _something_to_do(subject: Subject, judgment: Judgment) -> None:
    done = judgment.finished or lane_treatments.of(judgment.rows, {"adopt", "reject", "return"})
    if not subject.previous_waits and not done:
        raise ValueError(Check.MISTAKE.explain(f"渡す変更も、終えるWIもない。{lane_treatments.CHOICES}"))


class _When(enum.Enum):
    ANY = "いつも"
    CHANGED = "統合先に入っていない変更がある時"
    DECIDED = "扱いが決まった時"
    OWNED = "割当の全件を持ち、扱いが決まった時"
    CARRYING = "変更を渡すか、扱いが決まらない時"


_CHECKS: tuple[tuple[Callable[[Subject, Judgment], None], _When, Only | None], ...] = (
    (_format, _When.CHANGED, None),
    (_something_to_do, _When.OWNED, Only(Route.BRANCH, "直接の取り込みは、コミットだけを入れて全件を続けられる")),
    (_answers, _When.DECIDED, None),
    (_merge_groups, _When.CARRYING, Only(Route.DIRECT, "マージ用AWIを採用するのは、統合先へ入れる側だけである")),
    (_defect_origins, _When.DECIDED, None),
    (_verification, _When.CHANGED, Only(Route.DIRECT, "統合先を取り込んだ後の検証は、統合先へ入れる側だけが動かす")),
    (_restart, _When.ANY, Only(Route.DIRECT, "検証した先端の記録は、統合先へ入れる側だけが持つ")),
    (_merge_awis, _When.DECIDED, Only(Route.BRANCH, "マージ用AWIへ変えられないWIは、渡した後に受け取られない")),
    (_conflicts, _When.CARRYING, None),
    (_small_batch, _When.DECIDED, Only(Route.BRANCH, "直接の取り込みは、1件の不備でほかのWIを戻さない")),
    (_precheck, _When.CARRYING, Only(Route.BRANCH, "マージキューの検証の前提は、マージキューへ渡す時だけに要る")),
    (_continuable, _When.OWNED, Only(Route.BRANCH, "`inbox`へ出ていた続きのWIに着手し直すのは、ブランチで渡す時だけである")),
)


def _decide(subject: Subject, landed: bool, judgment: Judgment, foreign: Collection[str]) -> list[str]:
    if subject.decided is not None:
        judgment.rows, judgment.described = subject.decided.rows, subject.decided.described
        judgment.finished, judgment.returned = subject.decided.finished, subject.decided.returned
        return []
    record, tree, head = subject.record, subject.tree, subject.head
    facts, orphans = lane_treatments.read_facts(
        subject.names,
        tree,
        _finished_base(record, tree, head) if landed else record["initial_head"],
        subject.range_base,
        head,
        subject.published,
        no_merge=landed,
    )
    # 手放したWIは、割り当て直すまで、別のレーンが処理していることがある。 pyfltr: allow-comment(判断の理由)
    returning = set(lane_treatments.of(subject.interrupted, {"return"}))
    if subject.route is Route.BRANCH:
        continued = set(lane_treatments.of(subject.chosen.values(), {"continue"}))
        returning.update(continued.intersection(lane_records.allocation(record)["remaining_wis"]) - subject.waiting.keys())
    names = [
        name
        for name in subject.names
        if name in subject.active
        or lane_treatments.is_finished(facts[name])
        or (name in returning and facts[name].state == WI_STATE_INBOX)
    ]
    # 渡したWIの採否は取り込み担当が終える。 pyfltr: allow-comment(判断の理由)
    taken = {name for name in subject.waiting if name in facts and name not in names}
    carried = lane_treatments.carried(
        row for row in subject.interrupted if row["name"] in names and lane_treatments.applies(row, facts[row["name"]])
    )
    returned_set = lane_records.returned_at(record).keys()
    already_returned = {
        name
        for name, row in subject.chosen.items()
        if name not in taken
        and name not in names
        and name in returned_set
        and name in facts
        and facts[name].state == WI_STATE_INBOX
        and row["treatment"] in {"untouched", "return"}
    }
    given = {name: row for name, row in subject.chosen.items() if name not in taken and name not in already_returned}
    chosen = lane_treatments.combined(carried, given)
    # ブランチはまだ統合先に入らないため、採用の根拠に示せるのは公開済みのコミットだけである。
    # pyfltr: allow-comment(判断の理由)
    lane_treatments.resolve(chosen, tree, head, subject.target_head, no_merge=landed or subject.route is Route.BRANCH)
    decision = lane_treatments.decide(names, chosen, facts, orphans, foreign)
    judgment.rows = decision.rows
    judgment.described = lane_treatments.describe(decision.rows, facts)
    if not landed:
        judgment.finished = [row["name"] for row in decision.rows if row["treatment"] == "adopt" and facts[row["name"]].commits]
    judgment.returned = [
        row["name"]
        for row in decision.rows
        if row["treatment"] == "untouched"
        and facts[row["name"]].state == WI_STATE_PROCESSING
        and (landed or not facts[row["name"]].commits)
    ]
    # 割当から外すWIへ扱いの指定も案内すると、外した後にその指定で断られる。 pyfltr: allow-comment(判断の理由)
    decided = _Decided(subject, landed, judgment, facts, decision, {*foreign, *taken})
    problems = list(_awaiting_commits(decided, taken))
    problems += [f"{name}: 既に`inbox`へ戻してあるので指定を外して再実行する" for name in sorted(already_returned)]
    problems += [problem for problem in decision.problems if problem.partition(": ")[0] not in foreign]
    for check, only in _TREATMENT_CHECKS:
        if only is None or only.route is subject.route:
            problems.extend(check(decided))
    return problems


def _finished_base(record: dict[str, typing.Any], tree: pathlib.Path, head: str) -> str:
    """前に渡し終えた変更を、今回の成果に含めない。 pyfltr: allow-comment(判断の理由)"""
    integration = record.get("integration") or record.get("previous_integration") or {}
    candidates = [integration.get("new_head") or integration.get("old_head")] if integration.get("phase") == "finalized" else []
    candidates.append((record.get("handoff") or {}).get("head"))
    finished = [oid for oid in candidates if oid is not None and lane_records.is_ancestor(tree, oid, head)]
    return finished[0] if finished else record["initial_head"]


def judge(subject: Subject) -> Judgment:
    judgment = Judgment()
    try:
        lane_records.require_head(subject.tree, subject.head)
    except ValueError as error:
        judgment.problems.append(error)
        return judgment
    foreign = _foreign(subject.record, subject.callers)
    if foreign:
        traced = lane_settlement.wi_commits(subject.tree, subject.range_base, subject.head, subject.published)
        judgment.problems.append(_not_owned(subject.record, subject.callers, foreign, traced))
    landed = subject.landed
    undecided: list[ValueError]
    try:
        undecided = [ValueError(Check.MISTAKE.explain(text)) for text in _decide(subject, landed, judgment, foreign)]
    except ValueError as error:
        undecided = [error]
    judgment.problems.extend(undecided)
    decided = not undecided
    carrying = not landed and (subject.route is Route.DIRECT or bool(judgment.finished) or not decided)
    applied = {
        _When.ANY: True,
        _When.CHANGED: not landed,
        _When.DECIDED: decided,
        _When.OWNED: decided and not foreign,
        _When.CARRYING: carrying,
    }
    for check, when, only in _CHECKS:
        if not applied[when] or (only is not None and only.route is not subject.route):
            continue
        try:
            check(subject, judgment)
        except ValueError as error:
            judgment.problems.append(error)
    if subject.check_only and judgment.problems:
        for line in judgment.described:
            print(f"{outcome.INFO_PREFIX}{line}", file=sys.stderr)
    return judgment
