"""レーンの仕上がりを渡せるかの判定。直接取り込む時もブランチで渡す時も、同じ扱いと同じ問題の一覧を返す。

検査は`_TREATMENT_CHECKS`か`_CHECKS`へ足すと、両方の渡し方に当たる。
片方だけに当てる検査は、`Only`へその渡し方と理由を書く。
比べる基点は渡し方ごとに違い、`Subject`で受け取る。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import dataclasses
import enum
import pathlib
import sys
import typing
from collections.abc import Callable, Iterable, Mapping, Sequence

from agent_toolkit._atk import (
    lane_claims,
    lane_handoff_draft,
    lane_integration_input,
    lane_merge_preflight,
    lane_merge_queue,
    lane_publication,
    lane_records,
    lane_settlement,
    lane_treatments,
    outcome,
    worktree_usage,
)
from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._atk.wi.constants import WI_STATE_HOLD, WI_STATE_INBOX, WI_STATE_PROCESSING, WI_TYPE_UWI
from agent_toolkit._common.next_action import ActionableError, for_error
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
    decided: Judgment | None = None
    handed: frozenset[str] = frozenset()
    settled: frozenset[str] = frozenset()
    check_only: bool = False
    force: bool = False
    warnings: list[str] = dataclasses.field(default_factory=list)
    verified_before: str | None = None
    verification_configured: bool = True
    verification_missing: bool = False
    result: str | None = None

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


def require(problems: Sequence[ValueError]) -> None:
    """1つずつ断ると、直した後に次の誤りが分かり、レビューからやり直すことになる。 pyfltr: allow-comment(判断の理由)"""
    if len(problems) == 1:
        raise problems[0]
    if problems:
        raise ActionableError(
            "\n".join(map(str, problems)), next_action="。".join(dict.fromkeys(for_error(problem) for problem in problems))
        )


def require_lane(record: dict[str, typing.Any], path: pathlib.Path) -> pathlib.Path:
    if record["record_path"] != str(path):
        raise ValueError(Check.DATA.explain("レーンの登録の所在が記録と異なる"))
    lane_records.drop_selection_file(record)
    lane_records.require_worktree(record)
    if "lane_started_at" in record:
        lane_integration_input.check_lane_started_before_now(lane_integration_input.lane_started_at(record["lane_started_at"]))
    return lane_integration_input.assert_lane_tree(record)


def require_no_writers(
    tree: pathlib.Path, callers: frozenset[str], agreed: Iterable[str], *, force: bool, warnings: list[str]
) -> None:
    """確認の後に始まる担当がいるため、`judge`には入れず、本実行が変える直前に確かめる。 pyfltr: allow-comment(判断の理由)"""
    writers = worktree_usage.unowned_writers((tree,), frozenset([*callers, *agreed, *worktree_usage.caller_chain()]))
    if not writers:
        return
    message = f"レーンの作業ツリーで、ほかの担当が稼働中: {len(writers)}件。" + "; ".join(
        writer.describe() for writer in writers
    )
    if not force:
        raise ValueError(
            Check.MISTAKE.explain(
                message + "。各担当の担当範囲と取り込みへの合意を確かめ、合意した担当は--writer-sessionへ反復指定し、"
                "合意しない担当は終了を待ってから同じ`atk lane submit`を再実行する。"
                "読み取りだけの補助の担当は、作業ディレクトリをレーンの作業ツリーの外にして起動し直してもよい"
            )
        )
    warnings.append(f"{message}（--forceにより続行した）")


def _unlabeled(decided: _Decided) -> Iterable[str]:
    if (unlabeled := decided.decision.unlabeled) is None:
        return
    if decided.subject.force:
        decided.subject.warnings.append(f"{unlabeled}（--forceにより続行した）")
    else:
        yield unlabeled


def _idle_commits(decided: _Decided) -> Iterable[str]:
    subject = decided.subject
    if decided.landed:
        return
    planned = {row["name"]: lane_treatments.PLANNED.get(row["treatment"]) for row in decided.judgment.rows}
    idle = [
        wi
        for wi in lane_publication.trailer_wis(
            subject.tree, subject.range_base, subject.head, subject.published, planned=planned
        )
        if wi.settlement is None
        and wi.name not in subject.handed
        and (wi.state in {WI_STATE_INBOX, WI_STATE_HOLD} or (wi.name in subject.settled and wi.state == WI_STATE_PROCESSING))
    ]
    if not idle:
        return
    message = "処置を終えていないinbox・holdのWIか、このレーンが手放したWIのコミットが取り込み範囲にある:\n" + "\n".join(
        f"  - {wi.describe()}" for wi in idle
    )
    if subject.force:
        subject.warnings.append(f"{message}（--forceにより続行した）")
        return
    decided.reported.update(wi.name for wi in idle)
    yield (
        f"{message}\n  別のレーンが渡した変更を意図して含めたなら、それが統合先に入るまで待つ。"
        "このレーンで扱うWIは`atk wi start-processing`で着手し（holdのWIの着手にはユーザーの指示が要る）、"
        "レーンの割当（`atk lane create --wi`）へ加える"
        "（公開後の確認だけが残るなら、`atk wi check-after-release <AWI>`で分けてから採用する）。"
        "扱わないWIのコミットは取り込み範囲から外して再レビューする"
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
        elif treatment != "adopt":
            yield (
                f"{name}: 渡さないWIのコミットがブランチにある。そのコミットを除いて再レビューするか、`--adopt {name}`で渡す"
            )
        elif (frontmatter.parse_frontmatter(fact.text) or ({}, ""))[0].get("type") == WI_TYPE_UWI:
            yield (
                f"{name}: UWIのコミットはブランチで渡せない。コミットの`WI:`の行を、このUWIから一緒に渡す通常のAWIへ替え、"
                f"`--adopt {name}`を足して再実行する（UWIはブランチと別に閉じる）。"
                "割当にAWIがなければ、変更のAWIを起票し、割当の全件と並べて`atk lane create`の`--wi`へ渡して足す"
            )
    traced = lane_settlement.wi_commits(subject.tree, subject.range_base, subject.head, subject.published)
    if outside := sorted(traced.keys() - {*subject.names, *subject.handed, *decided.reported}):
        yield (
            f"割当で扱わないWIのコミットがブランチにある: {'、'.join(outside)}。"
            f"別のレーンが渡した変更を意図して含めたなら、そのコミットが統合先（{subject.base_name}）に入るまで待つ。"
            "誤って含めたなら、そのコミットを除いて再レビューする"
        )


def _released_silently(decided: _Decided) -> Iterable[str]:
    # 手放すと決めた場合と、足された割当を担当がまだ知らない場合を見分けられない。 pyfltr: allow-comment(判断の理由)
    for row in decided.judgment.rows:
        name = row["name"]
        if name in decided.judgment.returned and name not in decided.subject.chosen and not row.get("chosen"):
            yield (
                f"{name}: 割当にあるが、`WI:`の行を持つコミットも指定もない。このレーンで続けるなら`--continue {name}`、"
                f"手放して`inbox`へ戻すなら`--leave {name}`、コミットなしで終えたなら`--adopt {name}`を足す"
            )


def _without_recipient(decided: _Decided) -> Iterable[str]:
    subject, judgment = decided.subject, decided.judgment
    if judgment.finished or decided.landed:
        return
    excluded = (f"^{commit}" for commit in (subject.range_base, *subject.published))
    merges = ["--no-merges"] if subject.handed else []
    if lane_records.git(subject.tree, "rev-list", "-n1", *merges, subject.head, *excluded):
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
        f"レーンの変更が、最新の統合先（{base_name}の{target_head[:10]}）と競合する。ぶつかるファイル:\n"
        + "\n".join(f"- {name}" for name in names),
        next_action=f"レーンの作業ツリーで`git merge {target_head}`を実行し、競合を解いて{prepare}検証とコミットをする。"
        "解消が統合先の変更への追随だけなら、実行レビューを取り直さずに"
        "`atk lane submit --reviewed-head <解いた先端>`を実行する。"
        "レーン自身の変更の意味を変えたら、変えた箇所の実行レビューを受けてから`atk lane submit`を再実行する"
        + (f"。{VERIFICATION_SCOPE}" if scope else ""),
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


def _verification(subject: Subject, _judgment: Judgment) -> None:
    if subject.verification_missing:
        raise ValueError(Check.MISTAKE.explain(MISSING_VERIFICATION))


def _wi_trailers(tree: pathlib.Path, include: str, exclude: str) -> set[str]:
    listed = lane_records.git(tree, "log", "--format=%(trailers:key=WI,valueonly)", include, f"^{exclude}")
    return {line.strip() for line in listed.splitlines() if line.strip()}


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
    if lost := sorted((_wi_trailers(tree, previous, reviewed) & adopting) - _wi_trailers(tree, reviewed, previous)):
        raise ValueError(
            Check.MISTAKE.explain(
                f"再レビューしたHEADが、採用するWIの成果を前回検証したHEAD（{previous}）から外している: {lost}。"
                "外した成果を戻して再レビューするか、`--leave <WI>`を付けて同じ`atk lane submit`を再実行する"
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


def _precheck(subject: Subject, _judgment: Judgment) -> None:
    if lane_merge_queue.settings(subject.tree, subject.target_head) is None:
        return
    # コマンドはレーンの作業ツリーのものを動かすため、指定も同じ先端から読む。 pyfltr: allow-comment(判断の理由)
    config = lane_merge_queue.settings(subject.tree, subject.head)
    if config is not None and config.precheck:
        lane_merge_queue.verify(subject.tree, list(config.precheck), subject.head)


def require_continuable(record: dict[str, typing.Any], rows: Iterable[lane_treatments.Row], callers: frozenset[str]) -> None:
    require_claimed(lane_claims.preview(lane_treatments.of(rows, {"continue"}), callers, handed=lane_claims.handed_off(record)))


def require_claimed(claims: lane_claims.Claims) -> None:
    if blocked := [*(reason for _, reason in claims.taken), *(f"{name}（{reason}）" for name, reason in claims.not_started)]:
        raise ValueError(
            Check.OWNER.explain(
                f"`--continue`のWIをこのレーンで続けられない: {'、'.join(blocked)}。"
                "`--leave <WI>`へ替えて、同じ`atk lane submit`を再実行する"
            )
        )


def _continuable(subject: Subject, judgment: Judgment) -> None:
    require_continuable(subject.record, judgment.rows, subject.callers)


def _something_to_do(subject: Subject, judgment: Judgment) -> None:
    done = judgment.finished or lane_treatments.of(judgment.rows, {"adopt", "reject", "return"})
    if not subject.handed and not done:
        raise ValueError(Check.MISTAKE.explain(f"渡す変更も、終えるWIもない。{lane_treatments.CHOICES}"))


class _When(enum.Enum):
    ANY = "いつも"
    CHANGED = "統合先に入っていない変更がある時"
    DECIDED = "扱いが決まった時"
    OWNED = "割当の全件を持ち、扱いが決まった時"
    CARRYING = "変更を渡すか、扱いが決まらない時"


_CHECKS: tuple[tuple[Callable[[Subject, Judgment], None], _When, Only | None], ...] = (
    (_format, _When.CHANGED, None),
    (_something_to_do, _When.DECIDED, Only(Route.BRANCH, "直接の取り込みは、コミットだけを入れて全件を続けられる")),
    (_answers, _When.DECIDED, None),
    (_merge_groups, _When.CARRYING, Only(Route.DIRECT, "マージ用AWIを採用するのは、統合先へ入れる側だけである")),
    (_verification, _When.CHANGED, Only(Route.DIRECT, "統合先を取り込んだ後の検証は、統合先へ入れる側だけが動かす")),
    (_restart, _When.ANY, Only(Route.DIRECT, "検証した先端の記録は、統合先へ入れる側だけが持つ")),
    (_merge_awis, _When.DECIDED, Only(Route.BRANCH, "マージ用AWIへ変えられないWIは、渡した後に受け取られない")),
    (_conflicts, _When.CARRYING, None),
    (_precheck, _When.CARRYING, Only(Route.BRANCH, "マージキューの検証の前提は、マージキューへ渡す時だけに要る")),
    (_continuable, _When.OWNED, Only(Route.BRANCH, "`inbox`へ出ていた続きのWIに着手し直すのは、ブランチで渡す時だけである")),
)


def _decide(subject: Subject, landed: bool, judgment: Judgment) -> list[str]:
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
    names = [name for name in subject.names if name not in subject.settled or lane_treatments.is_finished(facts[name])]
    carried = lane_treatments.carried(
        row for row in subject.interrupted if row["name"] in names and lane_treatments.applies(row, facts[row["name"]])
    )
    chosen = lane_treatments.combined(carried, subject.chosen)
    # ブランチはまだ統合先に入らないため、採用の根拠に示せるのは公開済みのコミットだけである。
    # pyfltr: allow-comment(判断の理由)
    lane_treatments.resolve(chosen, tree, head, subject.target_head, no_merge=landed or subject.route is Route.BRANCH)
    names = [name for name in names if name not in subject.handed or name in chosen or facts[name].commits]
    decision = lane_treatments.decide(names, chosen, facts, orphans)
    judgment.rows = decision.rows
    judgment.described = [lane_treatments.describe(row, facts[row["name"]]) for row in decision.rows]
    if subject.check_only:
        for line in judgment.described:
            print(f"{outcome.INFO_PREFIX}{line}", file=sys.stderr)
    if not landed:
        judgment.finished = [row["name"] for row in decision.rows if row["treatment"] == "adopt" and facts[row["name"]].commits]
    judgment.returned = [
        row["name"]
        for row in decision.rows
        if row["treatment"] == "untouched"
        and facts[row["name"]].state == WI_STATE_PROCESSING
        and (landed or not facts[row["name"]].commits)
    ]
    decided = _Decided(subject, landed, judgment, facts, decision, set())
    problems = list(decision.problems)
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
    own = [wi for wi in subject.record.get("wis", []) if wi not in subject.handed]
    try:
        lane_records.require_integrable_leases({**subject.record, "wis": own}, subject.callers)
    except ValueError as error:
        judgment.problems.append(error)
    owned = not judgment.problems
    landed, decided = subject.landed, True
    try:
        lane_treatments.require(_decide(subject, landed, judgment))
    except ValueError as error:
        judgment.problems.append(error)
        decided = False
    carrying = not landed and (subject.route is Route.DIRECT or bool(judgment.finished) or not decided)
    applied = {
        _When.ANY: True,
        _When.CHANGED: not landed,
        _When.DECIDED: decided,
        _When.OWNED: owned and decided,
        _When.CARRYING: carrying,
    }
    for check, when, only in _CHECKS:
        if not applied[when] or (only is not None and only.route is not subject.route):
            continue
        try:
            check(subject, judgment)
        except ValueError as error:
            judgment.problems.append(error)
    return judgment
